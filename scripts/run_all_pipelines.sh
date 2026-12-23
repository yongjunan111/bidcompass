#!/usr/bin/env bash
# BidCompass 운영 스케줄러
#
# - 실행 상태를 영속 디렉터리에 원자적으로 기록한다.
# - 컨테이너 재시작 시 같은 날 완료한 전체 파이프라인을 다시 돌리지 않는다.
# - 각 단계의 종료 코드, 429, 부분 오류를 최종 상태에 반영한다.
# - API 키가 포함될 수 있는 URL은 stdout/영속 로그에 쓰기 전에 마스킹한다.
set -euo pipefail

umask 077

STATE_DIR="${PIPELINE_STATE_DIR:-/app/data/collected/ops}"
STATUS_FILE="${PIPELINE_STATUS_FILE:-$STATE_DIR/pipeline-status.env}"
LOG_DIR="${PIPELINE_LOG_DIR:-$STATE_DIR/logs}"
LOCK_DIR="${PIPELINE_LOCK_DIR:-$STATE_DIR/pipeline.lock}"

SCHEDULE_MODE="${PIPELINE_SCHEDULE_MODE:-fixed}"
SCHEDULE_HOUR="${PIPELINE_SCHEDULE_HOUR:-20}"
SCHEDULE_MINUTE="${PIPELINE_SCHEDULE_MINUTE:-30}"
SCHEDULE_TZ="${PIPELINE_SCHEDULE_TZ:-Asia/Seoul}"
INTERVAL="${SYNC_INTERVAL_SECONDS:-86400}"
FAILURE_RETRY_SECONDS="${PIPELINE_FAILURE_RETRY_SECONDS:-1800}"
LOCK_STALE_SECONDS="${PIPELINE_LOCK_STALE_SECONDS:-21600}"
LOG_RETENTION_DAYS="${PIPELINE_LOG_RETENTION_DAYS:-30}"

ANNOUNCE_DAYS="${SYNC_LOOKBACK_DAYS:-2}"
RESULT_DAYS="${RESULT_LOOKBACK_DAYS:-3}"
API_LIMIT="${API_DATA_LIMIT:-1000}"
API_DAILY="${API_DAILY_LIMIT:-900}"
CONTRACTS_RAW_DIR="${CONTRACTS_RAW_DIR:-/app/data/collected/api_raw/contracts}"

export TZ="$SCHEDULE_TZ"

mkdir -p "$STATE_DIR" "$LOG_DIR"

state_value() {
  local key="$1" file="${2:-$STATUS_FILE}"
  [ -f "$file" ] || return 0
  awk -F= -v key="$key" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "$file"
}

now_epoch() {
  if [ -n "${SCHEDULER_NOW_EPOCH:-}" ]; then
    printf '%s\n' "$SCHEDULER_NOW_EPOCH"
  else
    date +%s
  fi
}

now_date() {
  if [ -n "${SCHEDULER_NOW_DATE:-}" ]; then
    printf '%s\n' "$SCHEDULER_NOW_DATE"
  else
    date '+%F'
  fi
}

now_seconds_of_day() {
  local hour minute second
  hour="${SCHEDULER_NOW_HOUR:-$(date '+%H')}"
  minute="${SCHEDULER_NOW_MINUTE:-$(date '+%M')}"
  second="${SCHEDULER_NOW_SECOND:-$(date '+%S')}"
  printf '%s\n' "$((10#$hour * 3600 + 10#$minute * 60 + 10#$second))"
}

validate_scheduler_config() {
  case "$SCHEDULE_MODE" in
    fixed|last-success) ;;
    *) echo "[scheduler] 잘못된 PIPELINE_SCHEDULE_MODE: $SCHEDULE_MODE" >&2; return 2 ;;
  esac

  [[ "$SCHEDULE_HOUR" =~ ^[0-9]+$ ]] || return 2
  [[ "$SCHEDULE_MINUTE" =~ ^[0-9]+$ ]] || return 2
  ((10#$SCHEDULE_HOUR >= 0 && 10#$SCHEDULE_HOUR <= 23)) || return 2
  ((10#$SCHEDULE_MINUTE >= 0 && 10#$SCHEDULE_MINUTE <= 59)) || return 2
  [[ "$INTERVAL" =~ ^[0-9]+$ ]] && ((INTERVAL > 0)) || return 2
  [[ "$FAILURE_RETRY_SECONDS" =~ ^[0-9]+$ ]] || return 2
}

retry_gate_seconds() {
  local status attempt current age retry_after wait
  status="$(state_value status)"
  attempt="$(state_value last_attempt_epoch)"
  current="$(now_epoch)"
  retry_after="$(state_value retry_after_epoch)"
  if [ "$(state_value error_category)" = "auth" ]; then printf '86400\n'; return; fi
  wait=0

  [ "$status" = "failure" ] || [ "$status" = "running" ] || {
    printf '0\n'
    return
  }

  if [[ "$attempt" =~ ^[0-9]+$ ]]; then
    age=$((current - attempt))
    if ((age < 0)); then age=0; fi
    if ((age < FAILURE_RETRY_SECONDS)); then
      wait=$((FAILURE_RETRY_SECONDS - age))
    fi
  fi

  # 429가 난 실행은 30분마다 다시 두드리지 않고 다음 일일 창까지 쉰다.
  if [[ "$retry_after" =~ ^[0-9]+$ ]] && ((retry_after > current)) && \
     ((retry_after - current > wait)); then
    wait=$((retry_after - current))
  fi
  printf '%s\n' "$wait"
}

seconds_until_due() {
  local current last_success success_date today target now_s wait retry_wait
  current="$(now_epoch)"
  last_success="$(state_value last_success_epoch)"
  success_date="$(state_value last_success_date)"
  retry_wait="$(retry_gate_seconds)"

  if [ "$SCHEDULE_MODE" = "last-success" ]; then
    if [[ "$last_success" =~ ^[0-9]+$ ]]; then
      wait=$((last_success + INTERVAL - current))
      if ((wait < 0)); then wait=0; fi
    else
      wait=0
    fi
  else
    today="$(now_date)"
    now_s="$(now_seconds_of_day)"
    target=$((10#$SCHEDULE_HOUR * 3600 + 10#$SCHEDULE_MINUTE * 60))

    if [ "$success_date" = "$today" ]; then
      wait=$((86400 - now_s + target))
    elif ((now_s < target)); then
      wait=$((target - now_s))
    else
      # 오늘 정해진 시각을 놓쳤고 성공 기록도 없으면 한 번 따라잡는다.
      wait=0
    fi
  fi

  if ((retry_wait > wait)); then wait="$retry_wait"; fi
  printf '%s\n' "$wait"
}

redact_stream() {
  sed -E \
    -e 's/((ServiceKey|serviceKey|API_KEY)=)[^&[:space:]]+/\1[REDACTED]/g' \
    -e 's/(Bearer )[A-Za-z0-9._~+\/-]+/\1[REDACTED]/g'
}

release_lock() {
  rm -f "$LOCK_DIR/owner" 2>/dev/null || true
  rmdir "$LOCK_DIR" 2>/dev/null || true
}

file_epoch() {
  local value
  value="$(stat -f '%m' "$1" 2>/dev/null || true)"
  if [[ "$value" =~ ^[0-9]+$ ]]; then
    printf '%s\n' "$value"
  else
    stat -c '%Y' "$1" 2>/dev/null
  fi
}

acquire_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s\n' "$$" > "$LOCK_DIR/owner"
    return 0
  fi

  local attempt current age lock_epoch
  attempt="$(state_value last_attempt_epoch)"
  current="$(now_epoch)"
  age=0
  if [[ "$attempt" =~ ^[0-9]+$ ]]; then
    age=$((current - attempt))
  else
    lock_epoch="$(file_epoch "$LOCK_DIR/owner" || file_epoch "$LOCK_DIR" || true)"
    if [[ "$lock_epoch" =~ ^[0-9]+$ ]]; then age=$((current - lock_epoch)); fi
  fi
  if ((age < 0)); then age=0; fi

  if ((age >= LOCK_STALE_SECONDS)); then
    rm -f "$LOCK_DIR/owner" 2>/dev/null || true
    rmdir "$LOCK_DIR" 2>/dev/null || true
    if mkdir "$LOCK_DIR" 2>/dev/null; then
      printf '%s\n' "$$" > "$LOCK_DIR/owner"
      return 0
    fi
  fi

  echo "[scheduler] 다른 전체 파이프라인이 실행 중이거나 재시작 대기 중이에요." >&2
  return 75
}

LAST_SUCCESS_EPOCH=""
LAST_SUCCESS_DATE=""
RUN_ID=""
RUN_STARTED_EPOCH=""
RUN_STARTED_AT=""
RUN_LOG=""
FAILED_STEPS=()
SKIPPED_STEPS=()
TOTAL_RATE_LIMIT=0
TOTAL_PARTIAL_ERRORS=0
RETRY_AFTER_EPOCH=""
ERROR_CATEGORY=""
FAILURE_ATTEMPTS=0
ANNOUNCE_RECOVERY_ARGS=()
RESULT_RECOVERY_ARGS=()

write_status() {
  local status="$1" finished_epoch="$2" finished_at="$3" failed_steps="$4"
  local tmp="$STATUS_FILE.tmp.$$" skipped_steps
  skipped_steps="$(IFS=,; echo "${SKIPPED_STEPS[*]-}")"
  {
    printf 'status=%s\n' "$status"
    printf 'run_id=%s\n' "$RUN_ID"
    printf 'last_attempt_epoch=%s\n' "$RUN_STARTED_EPOCH"
    printf 'started_at=%s\n' "$RUN_STARTED_AT"
    printf 'finished_epoch=%s\n' "$finished_epoch"
    printf 'finished_at=%s\n' "$finished_at"
    printf 'last_success_epoch=%s\n' "$LAST_SUCCESS_EPOCH"
    printf 'last_success_date=%s\n' "$LAST_SUCCESS_DATE"
    printf 'failed_steps=%s\n' "$failed_steps"
    printf 'skipped_steps=%s\n' "$skipped_steps"
    printf 'rate_limit_count=%s\n' "$TOTAL_RATE_LIMIT"
    printf 'partial_error_count=%s\n' "$TOTAL_PARTIAL_ERRORS"
    printf 'error_category=%s\n' "$ERROR_CATEGORY"
    printf 'failure_attempts=%s\n' "$FAILURE_ATTEMPTS"
    printf 'retry_after_epoch=%s\n' "$RETRY_AFTER_EPOCH"
    printf 'run_log=%s\n' "$RUN_LOG"
  } > "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" "$STATUS_FILE"
}

skip_remaining_stages() {
  local failed_step="$1"
  shift
  SKIPPED_STEPS=("$@")
  echo "[PIPELINE_ABORTED] failed_step=$failed_step skipped_steps=$(IFS=,; echo "${SKIPPED_STEPS[*]}")" \
    | tee -a "$RUN_LOG"
  return 1
}

execute_stages() {
  run_stage migration "마이그레이션" python manage.py migrate --noinput || \
    skip_remaining_stages migration announcements winning_bids contracts api_backfill retry_pending || return 1
  run_stage announcements "공고 수집" python manage.py fetch_announcements --days "$ANNOUNCE_DAYS" ${ANNOUNCE_RECOVERY_ARGS[@]+"${ANNOUNCE_RECOVERY_ARGS[@]}"} || \
    skip_remaining_stages announcements winning_bids contracts api_backfill retry_pending || return 1
  run_stage winning_bids "낙찰결과 수집" python manage.py fetch_winning_bids --days "$RESULT_DAYS" ${RESULT_RECOVERY_ARGS[@]+"${RESULT_RECOVERY_ARGS[@]}"} || \
    skip_remaining_stages winning_bids contracts api_backfill retry_pending || return 1
  if ! run_stage contracts "계약정보 수집" fetch_contracts_by_day; then
    # 계약정보는 뒤의 소급수집·재확인과 쓰는 데이터가 겹치지 않는다. 요청 조건(request)이나
    # 응답 형식(schema)처럼 이 API만의 실패면 뒤 단계는 계속 돌리고 최종 상태는 failure로 남긴다.
    # 한도·인증·점검·일시 장애이거나 원인을 모르면 기존처럼 뒤 API 호출을 시작하지 않는다.
    if ((TOTAL_RATE_LIMIT > 0)) || { [ "$ERROR_CATEGORY" != "request" ] && [ "$ERROR_CATEGORY" != "schema" ]; }; then
      skip_remaining_stages contracts api_backfill retry_pending || return 1
    fi
    echo "  계약정보 실패(category=$ERROR_CATEGORY)는 뒤 단계와 무관해 소급수집·재확인은 계속해요." | tee -a "$RUN_LOG"
  fi
  run_stage api_backfill "A값/복수예비 소급수집" \
    python manage.py collect_bid_api_data --limit "$API_LIMIT" --daily-limit "$API_DAILY" || \
    skip_remaining_stages api_backfill retry_pending || return 1
  run_stage retry_pending "A값/기초금액 미확정 재확인" \
    python manage.py retry_pending_inputs || return 1
}

# 계약정보 API(getDataSetOpnStdCntrctInfo)는 2026-11-10부터 여러 날짜를 한 번에 조회하면
# '입력범위값 초과(resultCode 07)'로 거부한다. 하루 범위는 정상이라 같은 수집 범위를 하루씩 받는다.
fetch_contracts_by_day() {
  local start end day legacy name range legacy_start legacy_end backfill back
  if [ "${#RESULT_RECOVERY_ARGS[@]}" -eq 4 ]; then
    start="${RESULT_RECOVERY_ARGS[1]}"
    end="${RESULT_RECOVERY_ARGS[3]}"
  else
    # sync_dates와 같은 범위: 오늘 - max(RESULT_DAYS, 1)일 ~ 오늘
    back="$RESULT_DAYS"
    if ((back < 1)); then back=1; fi
    end="$(now_date)"
    start="$(date -d "$end -$back day" '+%F')"
  fi
  # 여러 날짜로 남은 미완료 checkpoint는 같은 이유로 계속 거부되니 보관 이름으로 바꾸고,
  # 그 날짜들을 하루 단위 수집 범위에 넣는다. 이미 받은 page 원본은 _pages 아래 그대로 둔다.
  for legacy in "$CONTRACTS_RAW_DIR"/_fetch_incomplete_*.json; do
    [ -f "$legacy" ] || continue
    name="$(basename "$legacy" .json)"
    range="${name#_fetch_incomplete_}"
    legacy_start="${range%%_*}"
    legacy_end="${range#*_}"
    [[ "$legacy_start" =~ ^[0-9]{8}$ && "$legacy_end" =~ ^[0-9]{8}$ ]] || continue
    [ "$legacy_start" != "$legacy_end" ] || continue
    mv -f "$legacy" "$CONTRACTS_RAW_DIR/_fetch_retired_${range}_$(date '+%Y%m%d%H%M%S').json" || return 1
    echo "  여러 날짜 미완료 checkpoint 보관: ${legacy_start} ~ ${legacy_end} (하루씩 다시 수집)"
    legacy_start="${legacy_start:0:4}-${legacy_start:4:2}-${legacy_start:6:2}"
    if [[ "$legacy_start" < "$start" ]]; then start="$legacy_start"; fi
  done
  day="$start"
  while [[ ! "$day" > "$end" ]]; do
    # 보조 조회(공고 범위 확인)는 실행당 한 번만, 마지막 날짜에서 기존 기본값 50건으로 한다.
    backfill=0
    if [ "$day" = "$end" ]; then backfill=50; fi
    python manage.py fetch_contracts --start-date "$day" --end-date "$day" --max-backfill "$backfill" || return $?
    day="$(date -d "$day +1 day" '+%F')"
  done
}

run_stage() {
  local step="$1" label="$2"
  shift 2
  local stage_log="$LOG_DIR/.${RUN_ID}.${step}.tmp"
  local rc rate_count partial_count

  echo "[PIPELINE_STAGE_START] step=$step label=$label" | tee -a "$RUN_LOG"
  set +e
  "$@" 2>&1 | redact_stream | tee -a "$RUN_LOG" "$stage_log"
  rc=${PIPESTATUS[0]}
  set -e

  # 공고번호 안의 단순한 '429' 숫자는 제한 오류로 보지 않는다.
  rate_count=$(grep -Eic 'category=quota|HTTP[[:space:]]+429|Too Many Requests|API 한도 초과|오늘 429로 차단|429 수신|호출 (예산|한도).*모두 썼' "$stage_log" || true)
  partial_count=$(grep -Eic '에러:?[[:space:]]*[1-9][0-9]*건' "$stage_log" || true)
  TOTAL_RATE_LIMIT=$((TOTAL_RATE_LIMIT + rate_count))
  TOTAL_PARTIAL_ERRORS=$((TOTAL_PARTIAL_ERRORS + partial_count))

  if ((rc != 0 || rate_count > 0 || partial_count > 0)); then
    ERROR_CATEGORY="$(sed -n 's/.*\[API_DIAGNOSTIC category=\([a-z]*\)\].*/\1/p' "$stage_log" | tail -1)"
    FAILED_STEPS+=("$step")
    echo "[PIPELINE_STAGE_FAILED] step=$step rc=$rc rate_limit=$rate_count partial_errors=$partial_count" | tee -a "$RUN_LOG"
    rm -f "$stage_log"
    return 1
  fi

  echo "[PIPELINE_STAGE_OK] step=$step" | tee -a "$RUN_LOG"
  rm -f "$stage_log"
  return 0
}

run_pipeline_once() {
  acquire_lock || return $?
  trap release_lock EXIT INT TERM

  LAST_SUCCESS_EPOCH="$(state_value last_success_epoch)"
  LAST_SUCCESS_DATE="$(state_value last_success_date)"
  RUN_STARTED_EPOCH="$(now_epoch)"
  RUN_STARTED_AT="$(date '+%Y-%m-%dT%H:%M:%S%z')"
  RUN_ID="$(date '+%Y%m%d-%H%M%S')-$$"
  RUN_LOG="$LOG_DIR/pipeline-$RUN_ID.log"
  FAILED_STEPS=()
  SKIPPED_STEPS=()
  TOTAL_RATE_LIMIT=0
  TOTAL_PARTIAL_ERRORS=0
  RETRY_AFTER_EPOCH=""
  ERROR_CATEGORY=""
  FAILURE_ATTEMPTS="$(state_value failure_attempts)"
  [[ "$FAILURE_ATTEMPTS" =~ ^[0-9]+$ ]] || FAILURE_ATTEMPTS=0
  ANNOUNCE_RECOVERY_ARGS=()
  RESULT_RECOVERY_ARGS=()
  if [[ "$LAST_SUCCESS_EPOCH" =~ ^[0-9]+$ ]] && [[ "$LAST_SUCCESS_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && \
     ((RUN_STARTED_EPOCH - LAST_SUCCESS_EPOCH > ANNOUNCE_DAYS * 86400)); then
    ANNOUNCE_RECOVERY_ARGS=(--start-date "$LAST_SUCCESS_DATE" --end-date "$(now_date)")
  fi

  if [[ "$LAST_SUCCESS_EPOCH" =~ ^[0-9]+$ ]] && [[ "$LAST_SUCCESS_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && \
     ((RUN_STARTED_EPOCH - LAST_SUCCESS_EPOCH > RESULT_DAYS * 86400)); then
    RESULT_RECOVERY_ARGS=(--start-date "$LAST_SUCCESS_DATE" --end-date "$(now_date)")
  fi

  write_status running 0 "" ""
  echo "[PIPELINE_START] run_id=$RUN_ID started_at=$RUN_STARTED_AT" | tee -a "$RUN_LOG"

  # 한 단계라도 실패하거나 429/부분 오류가 감지되면 뒤 API 호출을 시작하지 않는다.
  execute_stages || true

  local finished_epoch finished_at failed_csv skipped_csv
  finished_epoch="$(now_epoch)"
  finished_at="$(date '+%Y-%m-%dT%H:%M:%S%z')"
  failed_csv="$(IFS=,; echo "${FAILED_STEPS[*]-}")"
  skipped_csv="$(IFS=,; echo "${SKIPPED_STEPS[*]-}")"

  if [ -n "$failed_csv" ]; then
    FAILURE_ATTEMPTS=$((FAILURE_ATTEMPTS + 1))
    if [ "$ERROR_CATEGORY" = "maintenance" ] || [ "$ERROR_CATEGORY" = "transient" ]; then
      local backoff_attempts=$FAILURE_ATTEMPTS
      if ((backoff_attempts > 3)); then backoff_attempts=3; fi
      RETRY_AFTER_EPOCH=$((finished_epoch + FAILURE_RETRY_SECONDS * (1 << (backoff_attempts - 1))))
      # At most three fast retries; persistent outages get one daily recovery check.
      if ((FAILURE_ATTEMPTS > 3)); then RETRY_AFTER_EPOCH=$((finished_epoch + 86400)); fi
    fi
    if ((TOTAL_RATE_LIMIT > 0)); then
      local rate_limit_wait
      if [ "$SCHEDULE_MODE" = "fixed" ]; then
        rate_limit_wait=$((
          86400 - $(now_seconds_of_day) +
          10#$SCHEDULE_HOUR * 3600 + 10#$SCHEDULE_MINUTE * 60
        ))
      else
        rate_limit_wait="$INTERVAL"
      fi
      RETRY_AFTER_EPOCH=$((finished_epoch + rate_limit_wait))
    fi
    write_status failure "$finished_epoch" "$finished_at" "$failed_csv"
    echo "[PIPELINE_FAILED] run_id=$RUN_ID failed_steps=$failed_csv skipped_steps=$skipped_csv rate_limit=$TOTAL_RATE_LIMIT partial_errors=$TOTAL_PARTIAL_ERRORS retry_after_epoch=$RETRY_AFTER_EPOCH" | tee -a "$RUN_LOG"
    release_lock
    trap - EXIT INT TERM
    return 1
  fi

  ERROR_CATEGORY=""
  FAILURE_ATTEMPTS=0
  LAST_SUCCESS_EPOCH="$finished_epoch"
  LAST_SUCCESS_DATE="$(date '+%F')"
  write_status success "$finished_epoch" "$finished_at" ""
  echo "[PIPELINE_SUCCESS] run_id=$RUN_ID finished_at=$finished_at" | tee -a "$RUN_LOG"

  find "$LOG_DIR" -type f -name 'pipeline-*.log' -mtime "+$LOG_RETENTION_DAYS" -delete 2>/dev/null || true
  release_lock
  trap - EXIT INT TERM
  return 0
}

validate_scheduler_config

case "${1:-}" in
  --print-wait-seconds)
    seconds_until_due
    exit 0
    ;;
  --run-once)
    run_pipeline_once
    exit $?
    ;;
  "") ;;
  *)
    echo "사용법: $0 [--print-wait-seconds|--run-once]" >&2
    exit 2
    ;;
esac

echo "[scheduler] mode=$SCHEDULE_MODE timezone=$SCHEDULE_TZ fixed=${SCHEDULE_HOUR}:${SCHEDULE_MINUTE}"
while true; do
  wait_seconds="$(seconds_until_due)"
  if ((wait_seconds > 0)); then
    echo "[scheduler] 다음 전체 실행까지 ${wait_seconds}초 대기"
    sleep "$wait_seconds"
    continue  # Recheck auth blocks and changed persisted deadlines before running.
  fi

  if ! run_pipeline_once; then
    echo "[scheduler] 전체 실행 실패. ${FAILURE_RETRY_SECONDS}초 뒤 다시 확인"
    sleep "$FAILURE_RETRY_SECONDS"
  fi
done
