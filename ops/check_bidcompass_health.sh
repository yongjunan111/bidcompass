#!/usr/bin/env bash
# 호스트 launchd와 컨테이너 healthcheck에서 함께 쓸 수 있는 읽기 전용 점검기.
set -u

STATUS_FILE="${PIPELINE_STATUS_FILE:-/app/data/collected/ops/pipeline-status.env}"
RAW_ROOT="${BIDCOMPASS_COLLECTED_DIR:-/app/data/collected}"
PIPELINE_MAX_AGE_SECONDS="${PIPELINE_MAX_AGE_SECONDS:-108000}"  # 30시간
RAW_MAX_AGE_SECONDS="${RAW_MAX_AGE_SECONDS:-108000}"            # 30시간
DB_MAX_AGE_SECONDS="${DB_MAX_AGE_SECONDS:-345600}"               # 4일
NOW_EPOCH="${HEALTHCHECK_NOW_EPOCH:-$(date +%s)}"

DB_CONTAINER="${BIDCOMPASS_DB_CONTAINER:-bidcompass_db}"
APP_CONTAINERS="${BIDCOMPASS_APP_CONTAINERS:-bidcompass_db bidcompass_web bidcompass_scheduler}"
SKIP_DOCKER_CHECK="${SKIP_DOCKER_CHECK:-0}"
SKIP_DB_CHECK="${SKIP_DB_CHECK:-0}"

FAILURES=()
OKS=()

add_fail() { FAILURES+=("$1"); }
add_ok() { OKS+=("$1"); }

state_value() {
  local key="$1"
  [ -f "$STATUS_FILE" ] || return 0
  awk -F= -v key="$key" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "$STATUS_FILE"
}

stat_epoch() {
  local value
  value="$(stat -f '%m' "$1" 2>/dev/null || true)"
  if [[ "$value" =~ ^[0-9]+$ ]]; then
    printf '%s\n' "$value"
  else
    stat -c '%Y' "$1" 2>/dev/null
  fi
}

check_age() {
  local label="$1" epoch="$2" max_age="$3"
  if ! [[ "$epoch" =~ ^[0-9]+$ ]] || ((epoch <= 0)); then
    add_fail "$label 시각을 읽을 수 없음"
    return
  fi
  local age=$((NOW_EPOCH - epoch))
  if ((age < 0)); then age=0; fi
  if ((age > max_age)); then
    add_fail "$label 오래됨: ${age}초 > ${max_age}초"
  else
    add_ok "$label ${age}초 전"
  fi
}

check_pipeline_status() {
  if [ ! -r "$STATUS_FILE" ]; then
    add_fail "파이프라인 상태 파일 없음"
    return
  fi

  local status failed_steps skipped_steps rate_limit partial_errors success_epoch run_log host_run_log
  status="$(state_value status)"
  failed_steps="$(state_value failed_steps)"
  skipped_steps="$(state_value skipped_steps)"
  rate_limit="$(state_value rate_limit_count)"
  partial_errors="$(state_value partial_error_count)"
  success_epoch="$(state_value last_success_epoch)"
  run_log="$(state_value run_log)"

  if [ "$status" != "success" ]; then
    add_fail "파이프라인 status=${status:-unknown} failed_steps=${failed_steps:-unknown} skipped_steps=${skipped_steps:-none}"
  else
    add_ok "파이프라인 마지막 실행 성공"
  fi

  if [[ "$rate_limit" =~ ^[0-9]+$ ]] && ((rate_limit > 0)); then
    add_fail "마지막 실행 HTTP 429/API 한도 오류 ${rate_limit}건"
  elif ! [[ "$rate_limit" =~ ^[0-9]+$ ]]; then
    add_fail "마지막 실행 429 집계를 읽을 수 없음"
  fi
  if [[ "$partial_errors" =~ ^[0-9]+$ ]] && ((partial_errors > 0)); then
    add_fail "마지막 실행 부분 오류 신호 ${partial_errors}건"
  elif ! [[ "$partial_errors" =~ ^[0-9]+$ ]]; then
    add_fail "마지막 실행 부분 오류 집계를 읽을 수 없음"
  fi
  if [ -n "$skipped_steps" ]; then
    add_fail "마지막 실행에서 건너뛴 단계: $skipped_steps"
  fi
  check_age "파이프라인 성공" "$success_epoch" "$PIPELINE_MAX_AGE_SECONDS"

  host_run_log="$run_log"
  if [ -n "$run_log" ] && [ ! -r "$host_run_log" ]; then
    host_run_log="$RAW_ROOT/ops/logs/$(basename "$run_log")"
  fi
  if [ -n "$host_run_log" ] && [ -r "$host_run_log" ]; then
    if grep -Eq '\[PIPELINE_STAGE_FAILED\]|\[PIPELINE_FAILED\]' "$host_run_log"; then
      add_fail "마지막 영속 로그에 단계 실패 표시가 남음"
    fi
    if grep -Eiq 'HTTP[[:space:]]+429|Too Many Requests|API 한도 초과|오늘 429로 차단|429 수신|호출 (예산|한도).*모두 썼' "$host_run_log"; then
      add_fail "마지막 영속 로그에 429/API 한도 오류가 남음"
    fi
    if grep -Eq '(ServiceKey|serviceKey|API_KEY)=[^[]' "$host_run_log"; then
      add_fail "마지막 영속 로그에 마스킹되지 않은 API 키 형식이 보임"
    fi
  fi
}

latest_tree_epoch() {
  local directory="$1" latest=0 file epoch
  [ -d "$directory" ] || return 1
  while IFS= read -r file; do
    epoch="$(stat_epoch "$file")"
    if [[ "$epoch" =~ ^[0-9]+$ ]] && ((epoch > latest)); then latest="$epoch"; fi
  done < <(find "$directory" -type f -name '*.json' -print 2>/dev/null)
  ((latest > 0)) || return 1
  printf '%s\n' "$latest"
}

check_raw_freshness() {
  local name epoch
  for name in notices winning_bids contracts; do
    if epoch="$(latest_tree_epoch "$RAW_ROOT/api_raw/$name")"; then
      check_age "raw/$name" "$epoch" "$RAW_MAX_AGE_SECONDS"
    else
      add_fail "raw/$name JSON 없음"
    fi
  done
}

check_docker() {
  [ "$SKIP_DOCKER_CHECK" = "1" ] && return
  if ! docker info >/dev/null 2>&1; then
    add_fail "Docker backend 응답 없음"
    return
  fi
  add_ok "Docker backend"

  local container running
  for container in $APP_CONTAINERS; do
    running="$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null || echo false)"
    if [ "$running" = "true" ]; then
      add_ok "$container running"
    else
      add_fail "$container not running"
    fi
  done
}

check_db_freshness() {
  [ "$SKIP_DB_CHECK" = "1" ] && return
  if ! docker exec "$DB_CONTAINER" pg_isready -U postgres -d bidcompass >/dev/null 2>&1; then
    add_fail "PostgreSQL 응답 없음"
    return
  fi
  add_ok "PostgreSQL ready"

  local rows label epoch
  rows="$(docker exec "$DB_CONTAINER" psql -U postgres -d bidcompass -Atc "
    SELECT 'announcements|' || COALESCE(EXTRACT(EPOCH FROM MAX(created_at))::bigint, 0) FROM g2b_bidannouncement
    UNION ALL
    SELECT 'winning_bids|' || COALESCE(EXTRACT(EPOCH FROM MAX(created_at))::bigint, 0) FROM g2b_bidresult
    UNION ALL
    SELECT 'contracts|' || COALESCE(EXTRACT(EPOCH FROM MAX(created_at))::bigint, 0) FROM g2b_bidcontract;
  " 2>/dev/null)"
  if [ $? -ne 0 ] || [ -z "$rows" ]; then
    add_fail "DB 최신 적재 시각 조회 실패"
    return
  fi

  while IFS='|' read -r label epoch; do
    [ -n "$label" ] || continue
    check_age "DB/$label" "$epoch" "$DB_MAX_AGE_SECONDS"
  done <<< "$rows"
}

check_pipeline_status
check_raw_freshness
check_docker
check_db_freshness

if ((${#FAILURES[@]} > 0)); then
  echo "BIDCOMPASS_HEALTH=FAIL"
  printf 'FAIL: %s\n' "${FAILURES[@]}"
  if ((${#OKS[@]} > 0)); then printf 'OK: %s\n' "${OKS[@]}"; fi
  exit 1
fi

echo "BIDCOMPASS_HEALTH=OK"
printf 'OK: %s\n' "${OKS[@]}"
exit 0
