"""건설공사 계약정보 수집 (Pipeline 2b).

범용 계약 API(getDataSetOpnStdCntrctInfo)에서 계약 데이터를 가져오고,
BidAnnouncement에 존재하는 건설공사 공고만 필터링하여 BidContract에 적재합니다.

사용:
    python manage.py fetch_contracts --days 7
    python manage.py fetch_contracts --days 3 --dry-run
"""

from __future__ import annotations

from g2b.services.sync_window import sync_dates

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from g2b.models import BidAnnouncement, BidContract, BidResult
from g2b.services.api_control import (
    ApiControlError,
    ApiRateLimitError,
    mask_sensitive_text,
)
from g2b.services.raw_storage import write_json_atomic
from g2b.services.g2b_construction_client import (
    DEFAULT_PAGE_SIZE,
    REQUEST_DELAY,
    fetch_construction_contracts,
    fetch_construction_notices_by_no,
    fetch_notice_license_limits,
)
from g2b.services.g2b_construction_sync import (
    PLACEHOLDER_CONTRACT_NO,
    SUPPORTED_PRESUME_PRICE_LIMIT,
    bulk_upsert,
    classify_license_limit_scope,
    industry_text_matches_service,
    license_limit_text_for_notice,
    map_contract_item_to_bid_contract,
    map_notice_to_announcement,
    map_notice_to_contract,
    ntce_key,
)


RAW_CONTRACTS_DIR = Path(__file__).resolve().parents[3] / "data" / "collected" / "api_raw" / "contracts"
BACKFILL_MISSING_RETRY_DAYS = 7
BACKFILL_MAX_MISSING_ATTEMPTS = 3
BACKFILL_MAX_ERROR_BACKOFF_DAYS = 7
CONTRACT_FETCH_JOURNAL_VERSION = 2

NOTICE_CONTEXT_FIELDS = (
    'ntce_date',
    'presume_price',
    'procurement_method',
    'bid_method',
    'win_method',
    'std_contract_method',
    'license_limit_list',
)

CONTRACT_KEY_FIELDS = frozenset({
    'bid_ntce_no',
    'bid_ntce_ord',
    'contract_no',
    'contract_ord',
})
ANNOUNCEMENT_KEY_FIELDS = frozenset({
    'bid_ntce_no',
    'bid_ntce_ord',
})


def sparse_contract_row(row: dict) -> dict:
    """범용 API의 빈 값으로 이미 저장된 실제 계약값을 지우지 않는다."""
    return {
        field_name: value
        for field_name, value in row.items()
        if value not in (None, '') or field_name in CONTRACT_KEY_FIELDS
    }


def sparse_announcement_row(row: dict) -> dict:
    """정확 조회의 빈 값으로 기존 공고값을 지우지 않는다."""
    return {
        field_name: value
        for field_name, value in row.items()
        if value not in (None, '') or field_name in ANNOUNCEMENT_KEY_FIELDS
    }


def contract_backfill_state_path() -> Path:
    return RAW_CONTRACTS_DIR / '_notice_backfill_state.json'


def notice_backfill_checkpoint_path(key: tuple[str, str]) -> Path:
    safe_key = ''.join(
        character
        if character.isalnum() or character in {'-', '_', '.'}
        else '_'
        for character in f'{key[0]}_{key[1] or "blank"}'
    )
    return (
        RAW_CONTRACTS_DIR
        / 'notice_backfill_checkpoints'
        / f'checkpoint_{safe_key}.json'
    )


def load_notice_backfill_checkpoint(key: tuple[str, str]) -> dict | None:
    path = notice_backfill_checkpoint_path(key)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CommandError('계약 보조조회 checkpoint를 읽을 수 없어요.') from exc
    if not isinstance(payload, dict) or (
        str(payload.get('bidNtceNo') or ''),
        str(payload.get('bidNtceOrd') or ''),
    ) != key:
        raise CommandError('계약 보조조회 checkpoint 형식이 올바르지 않아요.')
    for field_name in ('noticeItems', 'licenseLimitItems'):
        value = payload.get(field_name)
        if value is not None and not isinstance(value, list):
            raise CommandError('계약 보조조회 checkpoint 형식이 올바르지 않아요.')
    return payload


def contract_fetch_marker_path(start_date: str, end_date: str) -> Path:
    return RAW_CONTRACTS_DIR / (
        f'_fetch_incomplete_{start_date}_{end_date}.json'
    )


def contract_fetch_page_root(start_date: str, end_date: str) -> Path:
    return (
        RAW_CONTRACTS_DIR
        / '_pages'
        / f'contracts_{start_date}_{end_date}'
    )


def oldest_incomplete_contract_fetch() -> dict | None:
    """날짜가 넘어가도 가장 오래된 미완료 조회 구간부터 이어간다."""
    markers: list[dict] = []
    for path in RAW_CONTRACTS_DIR.glob('_fetch_incomplete_*.json'):
        try:
            marker = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError('계약 페이지 재개 상태를 읽을 수 없어요.') from exc
        if not isinstance(marker, dict):
            raise CommandError('계약 페이지 재개 상태 형식이 올바르지 않아요.')
        start_date = str(marker.get('start_date') or '')
        end_date = str(marker.get('end_date') or '')
        try:
            parsed_start = datetime.strptime(start_date, '%Y%m%d')
            parsed_end = datetime.strptime(end_date, '%Y%m%d')
            marker_limit = int(marker.get('limit', 0))
            marker_page_size = int(marker.get('page_size', 0))
        except (TypeError, ValueError) as exc:
            raise CommandError('계약 페이지 재개 상태 값이 올바르지 않아요.') from exc
        if (
            marker.get('version') != CONTRACT_FETCH_JOURNAL_VERSION
            or parsed_start > parsed_end
            or marker_limit < 0
            or marker_page_size <= 0
            or path != contract_fetch_marker_path(start_date, end_date)
        ):
            raise CommandError('계약 페이지 재개 상태 값이 올바르지 않아요.')
        markers.append({**marker, '_path': path})

    if not markers:
        return None
    return min(
        markers,
        key=lambda marker: (
            str(marker.get('started_at') or ''),
            str(marker['_path']),
        ),
    )


def load_contract_fetch_journal(
    *,
    start_date: str,
    end_date: str,
    limit: int | None,
    page_size: int,
) -> tuple[Path, Path, dict, list[dict], int]:
    """미완료 페이지 원본을 검증하고 다음 API page를 계산한다."""
    marker_path = contract_fetch_marker_path(start_date, end_date)
    expected_limit = limit or 0
    if marker_path.exists():
        try:
            marker = json.loads(marker_path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError('계약 페이지 재개 상태를 읽을 수 없어요.') from exc
        if not isinstance(marker, dict):
            raise CommandError('계약 페이지 재개 상태 형식이 올바르지 않아요.')
        expected = {
            'version': CONTRACT_FETCH_JOURNAL_VERSION,
            'start_date': start_date,
            'end_date': end_date,
            'limit': expected_limit,
            'page_size': page_size,
        }
        if any(marker.get(key) != value for key, value in expected.items()):
            raise CommandError(
                '미완료 계약 수집과 현재 조회 조건이 달라요. '
                '같은 옵션으로 먼저 재개해 주세요.'
            )
        run_id = str(marker.get('run_id') or '')
        if len(run_id) != 32 or any(
            character not in '0123456789abcdef'
            for character in run_id
        ):
            raise CommandError('계약 페이지 재개 상태의 run_id가 올바르지 않아요.')
    else:
        run_id = uuid4().hex
        marker = {
            'version': CONTRACT_FETCH_JOURNAL_VERSION,
            'start_date': start_date,
            'end_date': end_date,
            'limit': expected_limit,
            'page_size': page_size,
            'run_id': run_id,
            'next_page': 1,
            'saved_items': 0,
            'started_at': timezone.localtime().isoformat(),
        }

    page_dir = contract_fetch_page_root(start_date, end_date) / run_id
    page_paths = sorted(page_dir.glob('page_*.json'))
    page_numbers: list[int] = []
    resume_items: list[dict] = []
    page_total_counts: list[int] = []
    for path in page_paths:
        page_text = path.stem.removeprefix('page_')
        if not page_text.isdigit():
            raise CommandError(f'계약 페이지 원본 파일명이 올바르지 않아요: {path.name}')
        page_number = int(page_text)
        try:
            page_payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError(
                f'계약 페이지 원본을 읽을 수 없어요: {path.name}'
            ) from exc
        if not isinstance(page_payload, dict):
            raise CommandError(
                f'계약 페이지 원본 형식이 올바르지 않아요: {path.name}'
            )
        page_items = page_payload.get('items')
        try:
            page_total_count = int(page_payload.get('total_count', -1))
        except (TypeError, ValueError) as exc:
            raise CommandError(
                f'계약 페이지 전체 건수가 올바르지 않아요: {path.name}'
            ) from exc
        if (
            page_payload.get('version') != CONTRACT_FETCH_JOURNAL_VERSION
            or page_payload.get('page_no') != page_number
            or not isinstance(page_items, list)
            or not all(isinstance(item, dict) for item in page_items)
            or page_total_count < 0
            or (page_items and page_total_count <= 0)
        ):
            raise CommandError(
                f'계약 페이지 원본 형식이 올바르지 않아요: {path.name}'
            )
        page_numbers.append(page_number)
        resume_items.extend(page_items)
        if page_total_count < len(resume_items):
            raise CommandError(
                f'계약 페이지 전체 건수가 저장 건수보다 작아요: {path.name}'
            )
        page_total_counts.append(page_total_count)

    if page_numbers and page_numbers != list(range(1, page_numbers[-1] + 1)):
        raise CommandError('계약 페이지 원본이 중간에 비어 있어 재개할 수 없어요.')

    next_page = page_numbers[-1] + 1 if page_numbers else 1
    try:
        marker_total_count = int(marker.get('total_count', 0))
    except (TypeError, ValueError) as exc:
        raise CommandError('계약 페이지 전체 건수가 올바르지 않아요.') from exc
    total_count = max([marker_total_count, *page_total_counts])
    if total_count < 0 or (total_count and total_count < len(resume_items)):
        raise CommandError('계약 페이지 전체 건수가 저장 건수보다 작아요.')
    marker.update(
        next_page=next_page,
        saved_items=len(resume_items),
        total_count=total_count,
        updated_at=timezone.localtime().isoformat(),
    )
    write_json_atomic(marker_path, marker)
    return marker_path, page_dir, marker, resume_items, next_page


def cleanup_contract_fetch_journal(page_dir: Path) -> None:
    """완성된 aggregate가 저장된 뒤 작은 페이지 조각만 정리한다."""
    try:
        for path in page_dir.glob('page_*.json'):
            path.unlink(missing_ok=True)
        page_dir.rmdir()
        page_dir.parent.rmdir()
        page_dir.parent.parent.rmdir()
    except OSError:
        # 다른 실행의 journal이 있거나 파일시스템 정리가 안 돼도 aggregate는
        # 이미 안전하게 저장됐다. 빈 디렉터리는 다음 운영 정리 때 치운다.
        pass


def load_completed_contract_fetch(raw_path: Path, marker: dict) -> list[dict]:
    """API 완료 뒤 DB 반영을 기다리는 aggregate를 검증해 다시 읽는다."""
    try:
        fetched_items = json.loads(raw_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CommandError('완료된 계약 API 원본을 다시 읽을 수 없어요.') from exc
    if not isinstance(fetched_items, list) or not all(
        isinstance(item, dict) for item in fetched_items
    ):
        raise CommandError('완료된 계약 API 원본 형식이 올바르지 않아요.')
    if len(fetched_items) != int(marker.get('aggregate_items', -1)):
        raise CommandError('완료된 계약 API 원본 건수가 marker와 달라요.')
    return fetched_items


def load_contract_backfill_state() -> dict[str, dict]:
    path = contract_backfill_state_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise CommandError('계약 보조조회 상태 파일을 읽을 수 없어요.') from exc
    if not isinstance(payload, dict) or not all(
        isinstance(key, str) and isinstance(value, dict)
        for key, value in payload.items()
    ):
        raise CommandError('계약 보조조회 상태 파일 형식이 올바르지 않아요.')
    return payload


def save_contract_backfill_state(state: dict[str, dict]) -> None:
    write_json_atomic(contract_backfill_state_path(), state)


def backfill_state_key(key: tuple[str, str]) -> str:
    return f'{key[0]}\t{key[1]}'


def should_attempt_backfill(entry: dict | None, now: datetime) -> bool:
    if not entry:
        return True
    status = entry.get('status')
    if status in {'ineligible', 'unavailable'}:
        return False
    try:
        checked_at = datetime.fromisoformat(str(entry.get('checked_at') or ''))
        if timezone.is_naive(checked_at):
            checked_at = timezone.make_aware(checked_at)
    except (TypeError, ValueError):
        return True
    if status == 'missing':
        return checked_at <= now - timedelta(days=BACKFILL_MISSING_RETRY_DAYS)
    if status == 'error':
        error_attempts = max(int(entry.get('error_attempts', 1)), 1)
        backoff_days = min(
            2 ** (error_attempts - 1),
            BACKFILL_MAX_ERROR_BACKOFF_DAYS,
        )
        return checked_at <= now - timedelta(days=backoff_days)
    return True


def classify_notice_scope(
    item: dict,
    industry_keyword: str = '',
    license_scope: str = 'not_checked',
) -> str:
    """정확 조회 공고를 eligible / ineligible / unknown으로 나눈다."""
    mapped = map_notice_to_announcement(item)
    price = mapped.get('presume_price')
    win_method = str(
        item.get('sucsfbidMthdNm')
        or item.get('bidwinrDcsnMthdNm')
        or ''
    ).strip()
    license_text = str(mapped.get('license_limit_list') or '').strip()

    if price is not None and (
        price <= 0 or price >= SUPPORTED_PRESUME_PRICE_LIMIT
    ):
        return 'ineligible'
    if win_method and '적격' not in win_method:
        return 'ineligible'
    if industry_keyword:
        if license_scope == 'matched':
            pass
        elif license_scope == 'rejected':
            return 'ineligible'
        elif license_scope == 'unknown':
            return 'unknown'
        elif license_text:
            if not industry_text_matches_service(
                license_text,
                industry_keyword,
            ):
                return 'ineligible'
        else:
            return 'unknown'
    if price is None or not win_method:
        return 'unknown'
    return 'eligible'


def matching_notice_items(
    notice_items: list[dict],
    expected_no: str,
    expected_ord: str,
) -> list[dict]:
    """보조조회 응답에서 요청한 공고번호와 차수가 모두 같은 행만 남긴다."""
    expected_key = (str(expected_no or ''), str(expected_ord or ''))
    return [
        item
        for item in notice_items
        if (
            str(item.get('bidNtceNo', '') or ''),
            str(item.get('bidNtceOrd', '') or ''),
        ) == expected_key
    ]


def merge_notice_context(
    context_index: dict[tuple[str, str], dict],
    key: tuple[str, str],
    source: dict,
) -> None:
    """비어 있지 않은 공고 문맥만 기존 값에 합친다."""
    context = context_index.setdefault(key, {})
    for field_name in NOTICE_CONTEXT_FIELDS:
        value = source.get(field_name)
        if value not in (None, ''):
            context[field_name] = value


def merge_contract_items(
    existing_items: list[dict] | None,
    current_items: list[dict] | None,
) -> list[dict]:
    """대기열의 계약 차수 이력을 유지하면서 최신 응답을 합친다."""
    merged: dict[tuple[str, str, str, str], dict] = {}
    for item in [*(existing_items or []), *(current_items or [])]:
        if not isinstance(item, dict):
            continue
        identity = (
            str(item.get('bidNtceNo') or ''),
            str(item.get('bidNtceOrd') or ''),
            str(item.get('cntrctNo') or ''),
            str(item.get('cntrctOrd') or ''),
        )
        existing = merged.get(identity, {})
        merged[identity] = {
            **existing,
            **{
                field_name: value
                for field_name, value in item.items()
                if value not in (None, '')
                or field_name not in existing
            },
        }
    return list(merged.values())


class Command(BaseCommand):
    help = '건설공사 계약정보를 범용 API에서 수집하여 BidContract에 적재합니다.'

    def add_arguments(self, parser):
        parser.add_argument('--start-date', help='복구 시작일 YYYY-MM-DD (포함)')
        parser.add_argument('--end-date', help='복구 종료일 YYYY-MM-DD (포함)')
        parser.add_argument('--days', type=int, default=7, help='최근 N일 조회 (기본 7)')
        parser.add_argument('--limit', type=int, default=0, help='최대 수집 건수')
        parser.add_argument('--dry-run', action='store_true', help='DB 적재 없이 검증만')
        parser.add_argument('--max-backfill', type=int, default=50, help='보조 조회 최대 건수 (기본 50)')
        parser.add_argument('--no-server-filter', action='store_true', help='정확 조회 업종 필터 비활성화')

    def handle(self, *args, **options):
        self._requested_window_deferred = False
        result = self._handle_window(*args, **options)
        if self._requested_window_deferred:
            raise CommandError('이전 checkpoint 범위는 완료했지만 요청 범위는 아직 수집하지 않았어요. 재실행이 필요해요.')
        return result

    def _handle_window(self, *args, **options):
        days = max(options['days'], 1)
        limit = options['limit'] or None
        dry_run = options['dry_run']
        max_backfill = max(options['max_backfill'], 0)
        no_server_filter = options['no_server_filter']
        backfill_errors = 0

        server_filters = (
            {}
            if no_server_filter
            else settings.G2B_SERVER_FILTERS['notice']
        )
        industry_keyword = str(server_filters.get('indstrytyNm') or '').strip()

        now = timezone.localtime()
        start_key, end_key = sync_dates(now, days, options.get('start_date'), options.get('end_date'))
        start_date = start_key
        end_date = end_key
        page_size = DEFAULT_PAGE_SIZE

        # dry-run은 운영 복구 marker를 읽거나 갱신하지 않는 별도 조회다.
        incomplete_fetch = None if dry_run else oldest_incomplete_contract_fetch()
        if incomplete_fetch:
            requested_dates = (start_date, end_date)
            start_date = str(incomplete_fetch['start_date'])
            end_date = str(incomplete_fetch['end_date'])
            stored_limit = int(incomplete_fetch.get('limit', 0))
            limit = stored_limit or None
            page_size = int(incomplete_fetch['page_size'])
            if requested_dates != (start_date, end_date):
                self._requested_window_deferred = True
                self.stdout.write(
                    '이전 날짜의 미완료 계약 수집을 먼저 이어서 처리해요: '
                    f'{start_date} ~ {end_date}'
                )

        self.stdout.write(f'계약정보 수집: {start_date} ~ {end_date}')

        RAW_CONTRACTS_DIR.mkdir(parents=True, exist_ok=True)
        raw_path = RAW_CONTRACTS_DIR / f"contracts_{start_date}_{end_date}.json"
        fetch_marker_path: Path | None = None
        fetch_page_dir: Path | None = None
        fetch_marker: dict = {}
        partial_items: list[dict] = []
        start_page = 1
        if not dry_run:
            (
                fetch_marker_path,
                fetch_page_dir,
                fetch_marker,
                partial_items,
                start_page,
            ) = load_contract_fetch_journal(
                start_date=start_date,
                end_date=end_date,
                limit=limit,
                page_size=page_size,
            )
        if fetch_marker.get('fetched_complete'):
            self.stdout.write(
                f'  API 완료 원본 {fetch_marker.get("aggregate_items", 0):,}건 DB 반영 재개'
            )
        elif start_page > 1:
            self.stdout.write(
                f'  저장된 {len(partial_items):,}건 다음 page {start_page}부터 재개'
            )

        def journal_contract_page(
            page_no: int,
            page_items: list[dict],
            fetched_count: int,
            total_count: int,
        ) -> None:
            if fetch_page_dir is None or fetch_marker_path is None:
                return
            page_path = fetch_page_dir / f'page_{page_no:06d}.json'
            # page 파일이 먼저다. 그 직후 프로세스가 죽어도 다음 실행이
            # 디렉터리를 훑어 marker보다 한 page 앞선 원본을 찾아낸다.
            write_json_atomic(
                page_path,
                {
                    'version': CONTRACT_FETCH_JOURNAL_VERSION,
                    'page_no': page_no,
                    'total_count': total_count,
                    'items': page_items,
                },
            )
            partial_items.extend(page_items)
            fetch_marker.update(
                next_page=page_no + 1,
                saved_items=fetched_count,
                total_count=total_count,
                updated_at=timezone.localtime().isoformat(),
            )
            write_json_atomic(fetch_marker_path, fetch_marker)

        fetch_error: Exception | None = None
        if fetch_marker.get('fetched_complete'):
            fetched_items = load_completed_contract_fetch(raw_path, fetch_marker)
        else:
            try:
                fetched_items = fetch_construction_contracts(
                    start_date=start_date,
                    end_date=end_date,
                    limit=limit,
                    callback=lambda page_no, fetched, total: self.stdout.write(
                        f'  page {page_no}: {fetched}/{total}'
                    ),
                    page_callback=None if dry_run else journal_contract_page,
                    page_size=page_size,
                    start_page=start_page,
                    initial_items=partial_items,
                    initial_total_count=int(
                        fetch_marker.get('total_count', 0)
                    ),
                )
            except Exception as exc:
                fetch_error = exc
                fetched_items = list(partial_items)
                if not dry_run and fetch_marker_path is not None:
                    fetch_marker.update(
                        next_page=(
                            start_page
                            if not fetched_items
                            else fetch_marker['next_page']
                        ),
                        saved_items=len(fetched_items),
                        failed_at=timezone.localtime().isoformat(),
                        error_type=type(exc).__name__,
                    )
                    try:
                        write_json_atomic(fetch_marker_path, fetch_marker)
                    except Exception:
                        # API에서 난 원래 오류를 저장 오류로 바꾸지 않는다. 성공한
                        # page 파일은 이미 atomic하게 남아 있어 수동 복구도 가능하다.
                        pass

        if fetch_error is None and not dry_run:
            write_json_atomic(raw_path, fetched_items)
            fetch_marker.update(
                fetched_complete=True,
                aggregate_items=len(fetched_items),
                fetched_completed_at=timezone.localtime().isoformat(),
            )
            fetch_marker.pop('failed_at', None)
            fetch_marker.pop('error_type', None)
            if fetch_marker_path is None:
                raise CommandError('계약 API 완료 marker 경로가 없어요.')
            write_json_atomic(fetch_marker_path, fetch_marker)
            self.stdout.write(f'  JSON 원본 저장: {raw_path}')
        elif fetch_error is None:
            self.stdout.write('  dry-run: 원본과 복구 marker는 저장하지 않아요.')
        else:
            self.stdout.write(
                self.style.WARNING(
                    (
                        f'  API 중단 전 page 원본 {len(fetched_items):,}건 저장됨'
                        if not dry_run
                        else '  dry-run API 조회가 중단됐어요.'
                    )
                )
            )

        if not fetched_items:
            self.stdout.write('  오늘 계약 데이터 없음 (기존 보조조회 대기열은 계속 처리)')

        # 1차 필터: 공사만 (물품/용역 제외)
        construction_items = [
            item for item in fetched_items
            if (item.get('bsnsDivNm', '') or '').strip() == '공사'
        ]

        # 2차 필터: 공고+가상 NOTICE로 서비스 범위가 확인된 건만
        candidate_nos = sorted({ntce_key(item)[0] for item in construction_items})
        construction_keys = {ntce_key(item) for item in construction_items}

        # 계약 API에는 공고일·추정가격·입찰/낙찰방법이 없다. Pipeline 1이
        # 저장한 공고와 NOTICE placeholder에서 같은 공고의 문맥을 가져온다.
        notice_context_index: dict[tuple[str, str], dict] = {}
        announcement_price_index: dict[tuple[str, str], int | None] = {}
        announcement_scope_index: dict[tuple[str, str], dict] = {}
        announcement_contexts = list(BidAnnouncement.objects.filter(
            bid_ntce_no__in=candidate_nos,
        ).values(
            'bid_ntce_no',
            'bid_ntce_ord',
            'presume_price',
            'license_limit_list',
            'service_scope_confirmed',
        ))
        for row in announcement_contexts:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            announcement_price_index[key] = row['presume_price']
            announcement_scope_index[key] = row
            merge_notice_context(notice_context_index, key, row)

        placeholder_scope_index: dict[tuple[str, str], dict] = {}
        placeholder_contexts = BidContract.objects.filter(
            bid_ntce_no__in=candidate_nos,
            contract_no=PLACEHOLDER_CONTRACT_NO,
        ).values(
            'bid_ntce_no',
            'bid_ntce_ord',
            'procurement_type',
            *NOTICE_CONTEXT_FIELDS,
        )
        for row in placeholder_contexts:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            placeholder_scope_index[key] = row
            merge_notice_context(notice_context_index, key, row)

        # NOTICE placeholder가 예전 범용 문구를 갖고 있어도, 최신
        # Announcement의 전용 면허 근거와 가격을 다시 우선시한다.
        for row in announcement_contexts:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            merge_notice_context(notice_context_index, key, row)

        existing_keys = set()
        known_out_of_scope_keys = set()
        for key in construction_keys:
            placeholder = placeholder_scope_index.get(key)
            price = announcement_price_index.get(key)
            if price is None and placeholder:
                price = placeholder.get('presume_price')
            price_is_supported = bool(
                price
                and 0 < price < SUPPORTED_PRESUME_PRICE_LIMIT
            )
            placeholder_is_eligible = bool(
                placeholder
                and placeholder.get('procurement_type') == '공사'
                and '적격' in (placeholder.get('win_method') or '')
            )
            scope_confirmed = bool(
                announcement_scope_index.get(key, {}).get(
                    'service_scope_confirmed'
                )
            )
            license_text = str(
                announcement_scope_index.get(key, {}).get('license_limit_list')
                or ''
            )
            if not industry_keyword:
                industry_confirmed = True
            elif license_text:
                # 명시된 타업종은 예전 true 플래그보다 우선한다.
                industry_confirmed = industry_text_matches_service(
                    license_text,
                    industry_keyword,
                )
            else:
                industry_confirmed = scope_confirmed
            if industry_confirmed and price_is_supported and placeholder_is_eligible:
                existing_keys.add(key)
                continue

            # 가격이 명백히 범위 밖이거나 NOTICE의 낙찰방법이
            # 비적격으로 확인된 건은 API를 다시 호출하지 않는다.
            if price is not None and not price_is_supported:
                known_out_of_scope_keys.add(key)
            elif placeholder and (
                (
                    placeholder.get('procurement_type')
                    and placeholder.get('procurement_type') != '공사'
                )
                or (
                    placeholder.get('win_method')
                    and '적격' not in placeholder.get('win_method')
                )
            ):
                known_out_of_scope_keys.add(key)

        # 범위가 확인되지 않은 키만 정확 조회한다. 빈 응답/비대상은
        # 영속 상태에 남겨 다음 실행이 뒤의 키로 계속 진행하게 한다.
        unknown_scope_keys = construction_keys - existing_keys - known_out_of_scope_keys
        result_service_keys = set(
            BidResult.objects.filter(
                bid_ntce_no__in=candidate_nos,
                presume_price__gt=0,
                presume_price__lt=SUPPORTED_PRESUME_PRICE_LIMIT,
                success_lowest_rate__gt=0,
            ).values_list('bid_ntce_no', 'bid_ntce_ord')
        )
        recoverable_unknown_keys = {
            key
            for key in unknown_scope_keys
            if (
                (
                    key in announcement_price_index
                    and (
                        announcement_price_index[key] is None
                        or 0 < announcement_price_index[key] < SUPPORTED_PRESUME_PRICE_LIMIT
                    )
                )
                or key in result_service_keys
            )
        }
        ignored_unknown_keys = unknown_scope_keys - recoverable_unknown_keys
        backfill_state = load_contract_backfill_state()
        queue_changed = False
        contract_items_by_key: dict[tuple[str, str], list[dict]] = {}
        for item in construction_items:
            contract_items_by_key.setdefault(ntce_key(item), []).append(item)

        # 조회창 3일이 지나도 보조조회를 이어갈 수 있게 계약 원본과
        # 우선순위를 queue에 저장한다.
        for key in recoverable_unknown_keys:
            serialized_key = backfill_state_key(key)
            entry = backfill_state.get(serialized_key, {})
            if entry.get('status') in {'ineligible', 'unavailable'}:
                continue
            ann_context = announcement_scope_index.get(key)
            if ann_context and ann_context.get('service_scope_confirmed'):
                priority = 0
            elif ann_context:
                priority = 1
            else:
                priority = 2
            queued_contract_items = merge_contract_items(
                entry.get('contract_items'),
                contract_items_by_key.get(key),
            )
            entry.update(
                bid_ntce_no=key[0],
                bid_ntce_ord=key[1],
                priority=priority,
                contract_items=queued_contract_items,
            )
            entry.setdefault('status', 'queued')
            entry.setdefault('queued_at', now.isoformat())
            backfill_state[serialized_key] = entry
            queue_changed = True

        # DB에서 이미 범위가 확정된 키는 예전 queue에서 제거한다.
        for key in existing_keys | known_out_of_scope_keys | ignored_unknown_keys:
            if backfill_state.pop(backfill_state_key(key), None) is not None:
                queue_changed = True

        queued_candidates: list[tuple[tuple, tuple[str, str]]] = []
        for serialized_key, entry in backfill_state.items():
            try:
                key = (
                    str(entry.get('bid_ntce_no') or serialized_key.split('\t', 1)[0]),
                    str(entry.get('bid_ntce_ord') or serialized_key.split('\t', 1)[1]),
                )
            except IndexError:
                continue
            if not should_attempt_backfill(entry, now):
                continue
            queued_candidates.append((
                (
                    int(entry.get('priority', 2)),
                    0 if entry.get('status') == 'queued' else 1,
                    str(entry.get('checked_at') or ''),
                    key,
                ),
                key,
            ))
        queued_candidates.sort(key=lambda item: item[0])
        backfill_targets = [key for _, key in queued_candidates]
        current_target_set = set(backfill_targets)
        cached_skip_count = sum(
            1
            for key in recoverable_unknown_keys
            if key not in current_target_set
        )
        if queue_changed and not dry_run:
            save_contract_backfill_state(backfill_state)
        missing_keys = set(backfill_targets)

        # exact 보조조회가 예산 소진/429로 중단되더라도, 이미 범위가
        # 확인된 계약은 버리지 않고 먼저 저장한다.
        initial_contract_rows = [
            sparse_contract_row(
                map_contract_item_to_bid_contract(
                    item,
                    notice_context_index.get(ntce_key(item)),
                )
            )
            for item in construction_items
            if ntce_key(item) in existing_keys
        ]
        created = 0
        updated = 0
        if initial_contract_rows and not dry_run:
            with transaction.atomic():
                created, updated = bulk_upsert(
                    BidContract,
                    initial_contract_rows,
                    unique_fields=[
                        'bid_ntce_no',
                        'bid_ntce_ord',
                        'contract_no',
                        'contract_ord',
                    ],
                )

        if missing_keys and fetch_error is None:
            self.stdout.write(
                f'  범위 미확인 공고 {len(missing_keys)}건 보조 조회 시작 '
                f'(비대상 {len(known_out_of_scope_keys)}건 / '
                f'서비스 근거 없음 {len(ignored_unknown_keys)}건 / '
                f'상태 휴지기 {cached_skip_count}건 제외)...'
            )
            # backfill 대상 제한
            if len(backfill_targets) > max_backfill:
                self.stdout.write(
                    f'  보조 조회 대상 {len(backfill_targets)}건 중 {max_backfill}건만 수행'
                )
                backfill_targets = backfill_targets[:max_backfill]

            backfilled_announcements = []
            backfilled_notice_contracts = []
            backfilled_queue_keys: set[tuple[str, str]] = set()
            state_dirty = False

            def remember_backfill_state(
                key: tuple[str, str],
                status: str,
            ) -> None:
                nonlocal state_dirty
                serialized_key = backfill_state_key(key)
                entry = backfill_state.setdefault(serialized_key, {})
                attempts = int(entry.get('attempts', 0)) + 1
                if status == 'missing':
                    missing_attempts = int(
                        entry.get('missing_attempts', 0)
                    ) + 1
                    entry['missing_attempts'] = missing_attempts
                    if missing_attempts >= BACKFILL_MAX_MISSING_ATTEMPTS:
                        status = 'unavailable'
                elif status == 'error':
                    entry['error_attempts'] = int(
                        entry.get('error_attempts', 0)
                    ) + 1
                entry.update(
                    status=status,
                    checked_at=now.isoformat(),
                    attempts=attempts,
                )
                if status in {'ineligible', 'unavailable'}:
                    entry.pop('contract_items', None)
                state_dirty = True

            def persist_backfilled_rows() -> int:
                nonlocal created, updated, state_dirty
                saved_count = len(backfilled_announcements)
                if saved_count and not dry_run:
                    saved_keys = {
                        (row['bid_ntce_no'], row['bid_ntce_ord'])
                        for row in backfilled_announcements
                    }
                    recovered_contract_rows = []
                    for saved_key in saved_keys:
                        state_entry = backfill_state.get(
                            backfill_state_key(saved_key),
                            {},
                        )
                        for item in state_entry.get('contract_items', []):
                            recovered_contract_rows.append(
                                sparse_contract_row(
                                    map_contract_item_to_bid_contract(
                                        item,
                                        notice_context_index.get(saved_key),
                                    )
                                )
                            )
                    with transaction.atomic():
                        bulk_upsert(
                            BidAnnouncement,
                            backfilled_announcements,
                            unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                        )
                        bulk_upsert(
                            BidContract,
                            backfilled_notice_contracts,
                            unique_fields=[
                                'bid_ntce_no',
                                'bid_ntce_ord',
                                'contract_no',
                                'contract_ord',
                            ],
                        )
                        recovered_created, recovered_updated = bulk_upsert(
                            BidContract,
                            recovered_contract_rows,
                            unique_fields=[
                                'bid_ntce_no',
                                'bid_ntce_ord',
                                'contract_no',
                                'contract_ord',
                            ],
                        )
                    created += recovered_created
                    updated += recovered_updated
                    backfilled_announcements.clear()
                    backfilled_notice_contracts.clear()
                    for saved_key in saved_keys:
                        backfill_state.pop(
                            backfill_state_key(saved_key),
                            None,
                        )
                        backfilled_queue_keys.discard(saved_key)
                    state_dirty = True
                if state_dirty and not dry_run:
                    save_contract_backfill_state(backfill_state)
                    state_dirty = False
                return saved_count

            def persist_authoritative_rejection(
                key: tuple[str, str],
                notice_item: dict,
                license_evidence_text: str,
            ) -> None:
                """전용 면허 API의 비대상 근거로 예전 오탐 값을 교정한다."""
                nonlocal created, updated
                if dry_run or not license_evidence_text:
                    return
                announcement_row = map_notice_to_announcement(notice_item)
                announcement_row['license_limit_list'] = license_evidence_text
                announcement_row['service_scope_confirmed'] = False
                notice_contract_row = map_notice_to_contract(notice_item)
                notice_contract_row['license_limit_list'] = (
                    license_evidence_text
                )
                with transaction.atomic():
                    bulk_upsert(
                        BidAnnouncement,
                        [sparse_announcement_row(announcement_row)],
                        unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                    )
                    notice_created, notice_updated = bulk_upsert(
                        BidContract,
                        [sparse_contract_row(notice_contract_row)],
                        unique_fields=[
                            'bid_ntce_no',
                            'bid_ntce_ord',
                            'contract_no',
                            'contract_ord',
                        ],
                    )
                    BidContract.objects.filter(
                        bid_ntce_no=key[0],
                        bid_ntce_ord=key[1],
                    ).update(
                        license_limit_list=license_evidence_text,
                    )
                created += notice_created
                updated += notice_updated

            for i, (ntce_no, ntce_ord) in enumerate(backfill_targets):
                try:
                    key = (ntce_no, ntce_ord)
                    checkpoint_path = notice_backfill_checkpoint_path(key)
                    existing_checkpoint = (
                        None
                        if dry_run
                        else load_notice_backfill_checkpoint(key)
                    )
                    checkpoint_payload = dict(existing_checkpoint or {})
                    checkpoint_status = str(
                        checkpoint_payload.get('licenseLookupStatus') or ''
                    )
                    existing_license_checked_at = str(
                        checkpoint_payload.get('licenseCheckedAt')
                        or checkpoint_payload.get('checkedAt')
                        or ''
                    )
                    if (
                        checkpoint_status in {
                            'pending_persist',
                            'matched',
                            'rejected',
                        }
                        and existing_license_checked_at
                    ):
                        checkpoint_payload['licenseCheckedAt'] = (
                            existing_license_checked_at
                        )
                    stored_notice_items = checkpoint_payload.get('noticeItems')
                    stored_license_items = checkpoint_payload.get(
                        'licenseLimitItems'
                    )
                    terminal_license_checkpoint = checkpoint_status in {
                        'matched',
                        'rejected',
                    }
                    if terminal_license_checkpoint and (
                        not isinstance(stored_notice_items, list)
                        or not isinstance(stored_license_items, list)
                    ):
                        raise CommandError(
                            '완료된 계약 면허 checkpoint의 원본이 없어요.'
                        )
                    if (
                        checkpoint_status in {
                            'general_fetched',
                            'pending',
                            'pending_persist',
                            'matched',
                            'rejected',
                        }
                        and isinstance(stored_notice_items, list)
                    ):
                        notice_items = stored_notice_items
                    else:
                        notice_items = fetch_construction_notices_by_no(
                            ntce_no,
                            ntce_ord,
                        )
                        checkpoint_payload = {
                            'bidNtceNo': ntce_no,
                            'bidNtceOrd': ntce_ord,
                            'checkedAt': now.isoformat(),
                            'noticeItems': notice_items,
                            'licenseLookupStatus': 'general_fetched',
                        }
                        checkpoint_status = 'general_fetched'
                        if not dry_run:
                            write_json_atomic(
                                checkpoint_path,
                                checkpoint_payload,
                            )
                    matched_notice_items = matching_notice_items(
                        notice_items,
                        ntce_no,
                        ntce_ord,
                    )
                    if (
                        terminal_license_checkpoint
                        and not matched_notice_items
                    ):
                        raise CommandError(
                            '완료된 계약 면허 checkpoint에 '
                            '요청한 공고가 없어요.'
                        )
                    checkpoint_payload['checkedAt'] = now.isoformat()

                    license_scope = 'not_checked'
                    license_evidence_text = ''
                    mapped_license_texts = [
                        str(
                            map_notice_to_announcement(item).get(
                                'license_limit_list'
                            )
                            or ''
                        ).strip()
                        for item in matched_notice_items
                    ]
                    has_explicit_industry_match = any(
                        text
                        and industry_text_matches_service(
                            text,
                            industry_keyword,
                        )
                        for text in mapped_license_texts
                    )
                    needs_license_lookup = bool(
                        terminal_license_checkpoint
                        or (
                            industry_keyword
                            and not has_explicit_industry_match
                            and any(
                                not (
                                    license_text
                                    and industry_text_matches_service(
                                        license_text,
                                        industry_keyword,
                                    )
                                )
                                and classify_notice_scope(item) == 'eligible'
                                for item, license_text in zip(
                                    matched_notice_items,
                                    mapped_license_texts,
                                )
                            )
                        )
                    )
                    if needs_license_lookup:
                        checkpoint_payload['items'] = []
                        if terminal_license_checkpoint:
                            if not isinstance(stored_license_items, list):
                                raise CommandError(
                                    '완료된 계약 면허 checkpoint에 '
                                    '면허 원본이 없어요.'
                                )
                            license_items = stored_license_items
                        else:
                            checkpoint_payload[
                                'licenseLookupStatus'
                            ] = 'pending'
                            if not dry_run:
                                write_json_atomic(
                                    checkpoint_path,
                                    checkpoint_payload,
                                )
                            if (
                                checkpoint_status == 'pending_persist'
                                and isinstance(stored_license_items, list)
                            ):
                                license_items = stored_license_items
                            else:
                                time.sleep(REQUEST_DELAY)
                                license_items = fetch_notice_license_limits(
                                    ntce_no,
                                    ntce_ord,
                                )
                                checkpoint_payload['licenseCheckedAt'] = (
                                    timezone.localtime().isoformat()
                                )
                            checkpoint_payload[
                                'licenseLimitItems'
                            ] = license_items
                            checkpoint_payload[
                                'licenseLookupStatus'
                            ] = 'pending_persist'
                            if not dry_run:
                                write_json_atomic(
                                    checkpoint_path,
                                    checkpoint_payload,
                                )
                        license_scope = classify_license_limit_scope(
                            license_items,
                            ntce_no,
                            ntce_ord,
                            industry_keyword,
                        )
                        license_evidence_text = license_limit_text_for_notice(
                            license_items,
                            ntce_no,
                            ntce_ord,
                        )
                        if terminal_license_checkpoint and (
                            license_scope != checkpoint_status
                            or not license_evidence_text
                        ):
                            raise CommandError(
                                '완료된 계약 면허 checkpoint의 '
                                '판정과 원본이 서로 달라요.'
                            )
                        if license_evidence_text:
                            checkpoint_payload['items'] = [
                                {
                                    **item,
                                    'mainCnsttyNm': license_evidence_text,
                                }
                                for item in matched_notice_items
                            ]
                        checkpoint_payload['licenseLookupStatus'] = (
                            license_scope
                            if license_scope != 'unknown'
                            else 'unknown'
                        )
                    else:
                        checkpoint_payload['items'] = matched_notice_items
                        checkpoint_payload[
                            'licenseLookupStatus'
                        ] = 'not_needed'
                    if not dry_run:
                        write_json_atomic(
                            checkpoint_path,
                            checkpoint_payload,
                        )
                    if matched_notice_items:
                        classified_items = [
                            (
                                notice_item,
                                classify_notice_scope(
                                    notice_item,
                                    industry_keyword,
                                    license_scope,
                                ),
                            )
                            for notice_item in matched_notice_items
                        ]
                        eligible_notice_items = [
                            notice_item
                            for notice_item, classification in classified_items
                            if classification == 'eligible'
                        ]
                        if not eligible_notice_items:
                            if any(
                                classification == 'unknown'
                                for _, classification in classified_items
                            ):
                                remember_backfill_state(
                                    (ntce_no, ntce_ord),
                                    'missing',
                                )
                                self.stdout.write(
                                    f'    보조 조회 판정 보류: '
                                    f'{ntce_no}-{ntce_ord}'
                                )
                            else:
                                if (
                                    license_scope == 'rejected'
                                    and license_evidence_text
                                ):
                                    persist_authoritative_rejection(
                                        (ntce_no, ntce_ord),
                                        matched_notice_items[-1],
                                        license_evidence_text,
                                    )
                                remember_backfill_state(
                                    (ntce_no, ntce_ord),
                                    'ineligible',
                                )
                                self.stdout.write(
                                    f'    보조 조회 비대상 확정: '
                                    f'{ntce_no}-{ntce_ord}'
                                )
                        for notice_item in eligible_notice_items:
                            row = map_notice_to_announcement(notice_item)
                            if license_evidence_text:
                                row['license_limit_list'] = (
                                    license_evidence_text
                                )
                            if industry_keyword:
                                row['service_scope_confirmed'] = True
                            notice_contract_row = map_notice_to_contract(notice_item)
                            if license_evidence_text:
                                notice_contract_row['license_limit_list'] = (
                                    license_evidence_text
                                )
                            backfilled_announcements.append(row)
                            backfilled_notice_contracts.append(notice_contract_row)
                            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
                            existing_keys.add(key)
                            backfilled_queue_keys.add(key)
                            merge_notice_context(
                                notice_context_index,
                                key,
                                notice_contract_row,
                            )
                    elif notice_items:
                        backfill_errors += 1
                        remember_backfill_state(
                            (ntce_no, ntce_ord),
                            'error',
                        )
                        self.stdout.write(
                            self.style.WARNING(
                                f'    요청키 불일치 응답 {len(notice_items)}건 무시: '
                                f'{ntce_no}-{ntce_ord}'
                            )
                        )
                    else:
                        remember_backfill_state(
                            (ntce_no, ntce_ord),
                            'missing',
                        )
                        self.stdout.write(
                            f'    보조 조회 결과 없음: {ntce_no}-{ntce_ord}'
                        )
                except ApiControlError:
                    # 일일 예산 소진/429 차단은 개별 공고 실패가 아니다. 상위
                    # 파이프라인까지 올려 이후 API 호출도 즉시 멈춘다.
                    saved_count = persist_backfilled_rows()
                    if saved_count and not dry_run:
                        self.stdout.write(
                            f'  중단 전 보조 공고 upsert: {saved_count}건'
                        )
                    raise
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 429:
                        saved_count = persist_backfilled_rows()
                        if saved_count and not dry_run:
                            self.stdout.write(
                                f'  중단 전 보조 공고 upsert: {saved_count}건'
                            )
                        raise ApiRateLimitError(
                            '보조 공고 조회 HTTP 429'
                        ) from None
                    else:
                        backfill_errors += 1
                        remember_backfill_state(
                            (ntce_no, ntce_ord),
                            'error',
                        )
                        self.stdout.write(
                            f'    보조 조회 실패 (skip): {ntce_no}-{ntce_ord} '
                            f'→ {mask_sensitive_text(e)}'
                        )
                except Exception as e:
                    backfill_errors += 1
                    remember_backfill_state(
                        (ntce_no, ntce_ord),
                        'error',
                    )
                    self.stdout.write(
                        f'    보조 조회 실패 (skip): {ntce_no}-{ntce_ord} '
                        f'→ {mask_sensitive_text(e)}'
                    )
                finally:
                    time.sleep(REQUEST_DELAY)

                if (i + 1) % 50 == 0:
                    persist_backfilled_rows()
                    self.stdout.write(f'    보조 조회 진행: {i + 1}/{len(backfill_targets)}')
            saved_count = persist_backfilled_rows()
            if saved_count and not dry_run:
                self.stdout.write(
                    f'  보조 공고 upsert: {saved_count}건'
                )

        filtered_items = [
            item for item in construction_items
            if ntce_key(item) in existing_keys
        ]

        contract_rows = [
            sparse_contract_row(
                map_contract_item_to_bid_contract(
                    item,
                    notice_context_index.get(ntce_key(item)),
                )
            )
            for item in filtered_items
        ]

        self.stdout.write(
            f'  원본 {len(fetched_items):,}건 / 공사 {len(construction_items):,}건 / 건설공사 필터 통과 {len(filtered_items):,}건'
        )

        if fetch_error is not None:
            # page 중간 실패는 성공으로 보이지 않게 원래 예외를 그대로
            # 올린다. 여기까지 오는 동안 기존 범위 계약과 queue는 저장됐다.
            raise fetch_error

        if dry_run:
            self.stdout.write(self.style.WARNING('dry-run: DB에는 적재하지 않습니다.'))
            if contract_rows:
                sample = contract_rows[0]
                self.stdout.write(
                    f"  sample: [{sample['bid_ntce_no']}] "
                    f"{sample.get('bid_ntce_nm', '')} / "
                    f"contract_no={sample['contract_no']} / "
                    f"amt={sample.get('contract_amt', '')}"
                )
            if backfill_errors:
                raise CommandError(f'보조 조회 에러: {backfill_errors}건')
            return

        self.stdout.write(
            self.style.SUCCESS(
                f'  적재 완료 (신규 {created:,} / 갱신 {updated:,})'
            )
        )
        # API 원본만 받고 프로세스가 끝나도 다음 실행이 aggregate를 다시
        # 적용할 수 있게, DB/queue 반영이 모두 끝난 지금에만 marker를 지운다.
        if fetch_marker_path is not None:
            fetch_marker_path.unlink(missing_ok=True)
        if fetch_page_dir is not None:
            cleanup_contract_fetch_journal(fetch_page_dir)
        if backfill_errors:
            raise CommandError(f'보조 조회 에러: {backfill_errors}건')
