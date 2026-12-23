"""공공데이터 API 호출 예산과 429 차단 상태를 관리한다.

카운터는 ``data/collected`` 아래 파일에 저장한다. 이 디렉터리는 scheduler와
web 컨테이너가 공유하는 볼륨이라 프로세스/컨테이너가 다시 떠도 같은 날의
호출 수가 유지된다.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from zoneinfo import ZoneInfo


KST = ZoneInfo("Asia/Seoul")
DEFAULT_DAILY_LIMIT = 900
DEFAULT_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 300

DEFAULT_SERVICE_LIMITS = {
    "bid_public": 900,
    "award": 900,
    "generic": 900,
}

# operation별 한도도 따로 둔다. 서비스 전체 900회 한도가 먼저 적용되지만,
# 환경변수로 특정 operation만 더 낮춰야 할 때 독립적으로 조절할 수 있다.
DEFAULT_OPERATION_LIMITS = {
    "getBidPblancListInfoCnstwkPPSSrch": 900,
    "getBidPblancListInfoCnstwk": 900,
    "getBidPblancListInfoLicenseLimit": 900,
    "getBidPblancListBidPrceCalclAInfo": 900,
    "getBidPblancListInfoCnstwkBsisAmount": 900,
    "getScsbidListSttusCnstwkPPSSrch": 900,
    "getOpengResultListInfoCnstwkPreparPcDetail": 900,
    "getDataSetOpnStdCntrctInfo": 900,
}

_SERVICE_KEY_PATTERN = re.compile(
    r"(?i)(servicekey|api[_-]?key)(\s*[=:]\s*)([^&\s,;]+)"
)


class ApiControlError(RuntimeError):
    """호출을 즉시 멈춰야 하는 예산/한도 제어 오류."""


class ApiBudgetExceeded(ApiControlError):
    """영속 일일 예산을 모두 사용한 경우."""


class ApiRateLimitError(ApiControlError):
    """HTTP 429 또는 응답 본문의 한도 초과를 확인한 경우."""


class ApiBudgetStateError(ApiControlError):
    """예산 파일을 안전하게 읽거나 저장할 수 없는 경우."""


class ApiRequestError(RuntimeError):
    """429 이외의 안전하게 가공된 API 요청 오류."""


@dataclass(frozen=True)
class ApiReservation:
    service: str
    operation: str


def default_budget_path() -> Path:
    configured = os.getenv("G2B_API_BUDGET_FILE", "").strip()
    if configured:
        return Path(configured)
    return (
        Path(__file__).resolve().parents[2]
        / "data"
        / "collected"
        / "api_control"
        / "daily_calls.json"
    )


def service_name(base_url: str) -> str:
    if "BidPublicInfoService" in base_url:
        return "bid_public"
    if "ScsbidInfoService" in base_url:
        return "award"
    if "PubDataOpnStdService" in base_url:
        return "generic"
    return "other"


def mask_sensitive_text(value: Any) -> str:
    """URL이나 예외 문자열 안의 ServiceKey/API_KEY 값을 가린다."""
    text = str(value)
    return _SERVICE_KEY_PATTERN.sub(r"\1\2[REDACTED]", text)


def _env_limit(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ApiBudgetStateError(f"{name} 값은 양의 정수여야 해요.") from exc
    if value <= 0:
        raise ApiBudgetStateError(f"{name} 값은 양의 정수여야 해요.")
    return value


def _operation_env_name(operation: str) -> str:
    suffix = re.sub(r"[^A-Za-z0-9]+", "_", operation).upper()
    return f"G2B_API_DAILY_LIMIT_OPERATION_{suffix}"


class DailyApiCallBudget:
    """파일 잠금으로 여러 프로세스가 공유하는 KST 일일 호출 예산."""

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        service_limits: Mapping[str, int] | None = None,
        operation_limits: Mapping[str, int] | None = None,
        now: Callable[[], datetime] | None = None,
    ):
        self.state_path = Path(state_path) if state_path else default_budget_path()
        self.lock_path = self.state_path.with_suffix(self.state_path.suffix + ".lock")
        self._now = now or (lambda: datetime.now(KST))

        if service_limits is None:
            self.service_limits = {
                name: _env_limit(
                    f"G2B_API_DAILY_LIMIT_{name.upper()}", default,
                )
                for name, default in DEFAULT_SERVICE_LIMITS.items()
            }
        else:
            self.service_limits = dict(service_limits)

        if operation_limits is None:
            self.operation_limits = {
                operation: _env_limit(_operation_env_name(operation), default)
                for operation, default in DEFAULT_OPERATION_LIMITS.items()
            }
        else:
            self.operation_limits = dict(operation_limits)

    def reserve(self, *, base_url: str, operation: str) -> ApiReservation:
        """HTTP 요청 직전에 호출 1회를 원자적으로 예약한다."""
        service = service_name(base_url)
        today = self._today()
        operation_key = f"{service}:{operation}"

        with self._locked_state() as state:
            state = self._state_for_today(state, today)
            blocked = state["blocked"].get(service)
            if blocked:
                reason = mask_sensitive_text(blocked.get("reason", "한도 초과"))
                raise ApiRateLimitError(
                    f"{service} API는 오늘 429로 차단됐어요: {reason}"
                )

            service_limit = self._service_limit(service)
            service_count = state["services"].get(service, 0)
            if service_count >= service_limit:
                raise ApiBudgetExceeded(
                    f"{service} API 일일 호출 예산 {service_limit}회를 모두 썼어요."
                )

            operation_limit = self._operation_limit(operation, operation_key)
            operation_count = state["operations"].get(operation_key, 0)
            if operation_count >= operation_limit:
                raise ApiBudgetExceeded(
                    f"{operation} 일일 호출 예산 {operation_limit}회를 모두 썼어요."
                )

            state["services"][service] = service_count + 1
            state["operations"][operation_key] = operation_count + 1
            self._write_state(state)

        return ApiReservation(service=service, operation=operation)

    def mark_rate_limited(self, reservation: ApiReservation, reason: str) -> None:
        """해당 서비스를 KST 오늘 끝까지 차단한다."""
        today = self._today()
        with self._locked_state() as state:
            state = self._state_for_today(state, today)
            state["blocked"][reservation.service] = {
                "operation": reservation.operation,
                "reason": mask_sensitive_text(reason)[:300],
                "at": self._now().astimezone(KST).isoformat(),
            }
            self._write_state(state)

    def snapshot(self) -> dict[str, Any]:
        """테스트/운영 점검용 읽기 전용 현재 상태."""
        with self._locked_state() as state:
            current = self._state_for_today(state, self._today())
            return json.loads(json.dumps(current))

    def _today(self) -> str:
        current = self._now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=KST)
        return current.astimezone(KST).date().isoformat()

    def _service_limit(self, service: str) -> int:
        limit = self.service_limits.get(service, DEFAULT_DAILY_LIMIT)
        if not isinstance(limit, int) or limit <= 0:
            raise ApiBudgetStateError(f"{service} API 일일 예산이 올바르지 않아요.")
        return limit

    def _operation_limit(self, operation: str, operation_key: str) -> int:
        limit = self.operation_limits.get(
            operation_key,
            self.operation_limits.get(operation, DEFAULT_DAILY_LIMIT),
        )
        if not isinstance(limit, int) or limit <= 0:
            raise ApiBudgetStateError(f"{operation} 일일 예산이 올바르지 않아요.")
        return limit

    @contextmanager
    def _locked_state(self) -> Iterator[dict[str, Any]]:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with self.lock_path.open("a+", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield self._read_state()
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except ApiControlError:
            raise
        except OSError as exc:
            raise ApiBudgetStateError(
                "API 일일 예산 파일을 읽거나 잠글 수 없어요. 호출을 중단해요."
            ) from exc

    def _read_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._new_state(self._today())
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ApiBudgetStateError(
                "API 일일 예산 파일이 손상됐어요. 안전을 위해 호출을 중단해요."
            ) from exc
        self._validate_state(data)
        return data

    def _state_for_today(self, state: dict[str, Any], today: str) -> dict[str, Any]:
        if state["date"] != today:
            return self._new_state(today)
        return state

    @staticmethod
    def _new_state(today: str) -> dict[str, Any]:
        return {
            "date": today,
            "services": {},
            "operations": {},
            "blocked": {},
        }

    @staticmethod
    def _validate_state(state: Any) -> None:
        if not isinstance(state, dict) or not isinstance(state.get("date"), str):
            raise ApiBudgetStateError("API 일일 예산 파일 형식이 올바르지 않아요.")
        for field in ("services", "operations", "blocked"):
            if not isinstance(state.get(field), dict):
                raise ApiBudgetStateError("API 일일 예산 파일 형식이 올바르지 않아요.")
        for field in ("services", "operations"):
            if any(not isinstance(value, int) or value < 0 for value in state[field].values()):
                raise ApiBudgetStateError("API 일일 예산 카운터가 올바르지 않아요.")

    def _write_state(self, state: dict[str, Any]) -> None:
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.state_path.parent,
                prefix=f".{self.state_path.name}.",
                delete=False,
            ) as temp_file:
                json.dump(state, temp_file, ensure_ascii=False, sort_keys=True)
                temp_file.flush()
                os.fsync(temp_file.fileno())
                temp_path = Path(temp_file.name)
            os.replace(temp_path, self.state_path)
        except OSError as exc:
            try:
                temp_path.unlink(missing_ok=True)
            except (OSError, UnboundLocalError):
                pass
            raise ApiBudgetStateError(
                "API 일일 예산 파일을 저장할 수 없어요. 호출을 중단해요."
            ) from exc


_default_budget: DailyApiCallBudget | None = None


def get_api_budget() -> DailyApiCallBudget:
    global _default_budget
    if _default_budget is None:
        _default_budget = DailyApiCallBudget()
    return _default_budget


def retry_after_seconds(value: str | None, *, now: datetime | None = None) -> int:
    if value:
        try:
            return max(0, int(float(value)))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
                current = now or datetime.now(retry_at.tzinfo or KST)
                if current.tzinfo is None:
                    current = current.replace(tzinfo=retry_at.tzinfo or KST)
                return max(0, int((retry_at - current).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass
    return DEFAULT_BACKOFF_SECONDS


def backoff_after_rate_limit(retry_after: str | None) -> int:
    configured_max = _env_limit(
        "G2B_API_MAX_BACKOFF_SECONDS", MAX_BACKOFF_SECONDS,
    )
    seconds = min(retry_after_seconds(retry_after), configured_max)
    if seconds > 0:
        time.sleep(seconds)
    return seconds


def response_has_rate_limit(data: Any) -> tuple[bool, str]:
    if not isinstance(data, dict):
        return False, ""
    response = data.get("response")
    header = response.get("header", {}) if isinstance(response, dict) else {}
    if not isinstance(header, dict):
        return False, ""
    code = str(header.get("resultCode", "") or "").strip()
    message = str(header.get("resultMsg", "") or "")
    normalized = message.casefold()
    limited = any(
        marker in normalized
        for marker in ("한도", "초과", "limit", "too many", "traffic", "rate")
    )
    return code not in {"0", "00"} and limited, mask_sensitive_text(message)


def response_error_details(data: Any) -> tuple[str, str]:
    """공공데이터 응답 header의 결과 코드와 안전한 메시지를 돌려준다."""
    if not isinstance(data, dict):
        return "", ""
    response = data.get("response")
    header = response.get("header", {}) if isinstance(response, dict) else {}
    if not isinstance(header, dict):
        return "", ""
    code = str(header.get("resultCode", "") or "").strip()
    message = mask_sensitive_text(header.get("resultMsg", "") or "")
    return code, message
