#!/usr/bin/env bash
# 첫 Compose 전환 전에 마지막 성공 시각을 넣어 재시작 직후 중복 수집을 막는다.
set -euo pipefail

umask 077

STATUS_FILE="${1:-}"
LAST_SUCCESS_AT="${2:-}"
SCHEDULE_TZ="${3:-Asia/Seoul}"

usage() {
  echo "사용법: $0 /absolute/path/pipeline-status.env YYYY-MM-DDTHH:MM:SS [timezone]" >&2
  exit 2
}

[ -n "$STATUS_FILE" ] && [ -n "$LAST_SUCCESS_AT" ] || usage
case "$STATUS_FILE" in /*) ;; *) usage ;; esac
[ "$STATUS_FILE" != "/" ] || usage
[[ "$LAST_SUCCESS_AT" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] || usage

if [ -e "$STATUS_FILE" ] && [ "${SEED_REPLACE:-0}" != "1" ]; then
  echo "상태 파일이 이미 있어요. 덮어쓰려면 내용을 확인한 뒤 SEED_REPLACE=1로 다시 실행하세요: $STATUS_FILE" >&2
  exit 1
fi

if epoch="$(TZ="$SCHEDULE_TZ" date -j -f '%Y-%m-%dT%H:%M:%S' "$LAST_SUCCESS_AT" '+%s' 2>/dev/null)"; then
  :
elif epoch="$(TZ="$SCHEDULE_TZ" date -d "$LAST_SUCCESS_AT" '+%s' 2>/dev/null)"; then
  :
else
  echo "마지막 성공 시각을 해석할 수 없어요: $LAST_SUCCESS_AT ($SCHEDULE_TZ)" >&2
  exit 2
fi

success_date="${LAST_SUCCESS_AT%%T*}"
status_dir="$(dirname "$STATUS_FILE")"
mkdir -p "$status_dir"
chmod 700 "$status_dir"
tmp="$STATUS_FILE.tmp.$$"
trap 'rm -f "$tmp"' EXIT INT TERM
{
  printf 'status=success\n'
  printf 'run_id=seed-before-compose-cutover\n'
  printf 'last_attempt_epoch=%s\n' "$epoch"
  printf 'started_at=%s%s\n' "$LAST_SUCCESS_AT" "[$SCHEDULE_TZ]"
  printf 'finished_epoch=%s\n' "$epoch"
  printf 'finished_at=%s%s\n' "$LAST_SUCCESS_AT" "[$SCHEDULE_TZ]"
  printf 'last_success_epoch=%s\n' "$epoch"
  printf 'last_success_date=%s\n' "$success_date"
  printf 'failed_steps=\n'
  printf 'skipped_steps=\n'
  printf 'rate_limit_count=0\n'
  printf 'partial_error_count=0\n'
  printf 'retry_after_epoch=\n'
  printf 'run_log=\n'
} > "$tmp"
chmod 600 "$tmp"
mv -f "$tmp" "$STATUS_FILE"
trap - EXIT INT TERM

echo "PIPELINE_STATE_SEEDED last_success=$LAST_SUCCESS_AT timezone=$SCHEDULE_TZ file=$STATUS_FILE"
