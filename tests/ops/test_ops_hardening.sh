#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
assert_eq() { [ "$1" = "$2" ] || fail "$3 (expected=$2 actual=$1)"; }
assert_gt() { (( $1 > $2 )) || fail "$3 (expected>$2 actual=$1)"; }

for script in \
  scripts/run_all_pipelines.sh \
  scripts/run_web.sh \
  scripts/with_runtime_secrets.sh \
  scripts/ops_preflight.sh \
  ops/check_bidcompass_health.sh \
  ops/backup_collected.sh \
  ops/prepare_runtime_layout.sh \
  ops/seed_pipeline_state.sh; do
  bash -n "$ROOT/$script"
done
pass "bash syntax"
grep -qx '.env.runtime' "$ROOT/.dockerignore"
grep -qx 'secrets/' "$ROOT/.dockerignore"
pass "runtime env and secrets excluded from image build context"
grep -q 'runserver --insecure 0.0.0.0:8010' "$ROOT/scripts/run_web.sh"
pass "web static serving with DEBUG=False"

# 같은 날 성공 기록이 있으면 컨테이너 재시작 뒤 바로 전체 실행하지 않는다.
mkdir -p "$TMP/schedule/ops/logs"
cat > "$TMP/schedule/ops/pipeline-status.env" <<'EOF'
status=success
last_attempt_epoch=1000
last_success_epoch=1000
last_success_date=2026-08-27
EOF
wait_seconds="$(
  PIPELINE_STATE_DIR="$TMP/schedule/ops" \
  SCHEDULER_NOW_EPOCH=2000 \
  SCHEDULER_NOW_DATE=2026-08-27 \
  SCHEDULER_NOW_HOUR=19 SCHEDULER_NOW_MINUTE=41 SCHEDULER_NOW_SECOND=0 \
  "$ROOT/scripts/run_all_pipelines.sh" --print-wait-seconds
)"
assert_gt "$wait_seconds" 80000 "same-day success restart guard"

# 성공 기록이 오늘 것이 아니고 고정 시각 전이면 그 시각까지만 기다린다.
sed -i.bak 's/last_success_date=2026-08-27/last_success_date=2026-08-26/' \
  "$TMP/schedule/ops/pipeline-status.env"
rm -f "$TMP/schedule/ops/pipeline-status.env.bak"
wait_seconds="$(
  PIPELINE_STATE_DIR="$TMP/schedule/ops" \
  SCHEDULER_NOW_EPOCH=2000 \
  SCHEDULER_NOW_DATE=2026-08-27 \
  SCHEDULER_NOW_HOUR=19 SCHEDULER_NOW_MINUTE=41 SCHEDULER_NOW_SECOND=0 \
  "$ROOT/scripts/run_all_pipelines.sh" --print-wait-seconds
)"
assert_eq "$wait_seconds" 2940 "fixed schedule wait"

# last-success 모드에서는 컨테이너가 언제 재시작돼도 마지막 성공부터 24시간을 지킨다.
wait_seconds="$(
  PIPELINE_STATE_DIR="$TMP/schedule/ops" \
  PIPELINE_SCHEDULE_MODE=last-success SYNC_INTERVAL_SECONDS=86400 \
  SCHEDULER_NOW_EPOCH=2000 \
  "$ROOT/scripts/run_all_pipelines.sh" --print-wait-seconds
)"
assert_eq "$wait_seconds" 85400 "last-success schedule wait"
pass "persistent restart guard and fixed schedule"

# Compose 전환용 seed도 같은 날 중복 실행을 막는 상태를 만든다.
"$ROOT/ops/seed_pipeline_state.sh" \
  "$TMP/seed/ops/pipeline-status.env" 2026-08-27T20:25:00 Asia/Seoul >/dev/null
grep -q '^status=success$' "$TMP/seed/ops/pipeline-status.env"
grep -q '^last_success_date=2026-08-27$' "$TMP/seed/ops/pipeline-status.env"
[ "$(stat -f '%Lp' "$TMP/seed/ops/pipeline-status.env" 2>/dev/null || stat -c '%a' "$TMP/seed/ops/pipeline-status.env")" = 600 ]
pass "cutover state seed"

# 가짜 manage.py 실행으로 429가 종료 코드 0이어도 전체 실패가 되고 키가 마스킹되는지 본다.
mkdir -p "$TMP/fakebin" "$TMP/pipeline/ops/logs"
cat > "$TMP/fakebin/python" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_CALL_LOG"
if [ "${FAKE_FAILURE_MODE:-429}" = "429" ] && [[ "$*" == *fetch_announcements* ]]; then
  echo 'A값 에러: HTTP 429 Too Many Requests?ServiceKey=supersecret&x=1'
elif [ "${FAKE_FAILURE_MODE:-429}" = "budget" ] && [[ "$*" == *fetch_announcements* ]]; then
  echo 'bid_public API 일일 호출 예산 900회를 모두 썼어요.'
  exit 1
elif [ "${FAKE_FAILURE_MODE:-429}" = "exit" ] && [[ "$*" == *fetch_winning_bids* ]]; then
  echo 'winning bids command failed' >&2
  exit 7
else
  echo "fake python ok: $* R26BK00000429"
fi
exit 0
EOF
chmod 700 "$TMP/fakebin/python"
set +e
PATH="$TMP/fakebin:$PATH" FAKE_CALL_LOG="$TMP/fake-calls" \
  PIPELINE_STATE_DIR="$TMP/pipeline/ops" SCHEDULER_NOW_EPOCH=1787849400 \
  SCHEDULER_NOW_HOUR=20 SCHEDULER_NOW_MINUTE=30 SCHEDULER_NOW_SECOND=0 \
  "$ROOT/scripts/run_all_pipelines.sh" --run-once > "$TMP/pipeline.out" 2>&1
pipeline_rc=$?
set -e
[ "$pipeline_rc" -ne 0 ] || fail "429 run must fail"
[ -f "$TMP/pipeline/ops/pipeline-status.env" ] || {
  sed -n '1,160p' "$TMP/pipeline.out" >&2
  fail "pipeline status file missing"
}
grep -q '^status=failure$' "$TMP/pipeline/ops/pipeline-status.env"
grep -q '^rate_limit_count=1$' "$TMP/pipeline/ops/pipeline-status.env"
grep -q '^failed_steps=announcements$' "$TMP/pipeline/ops/pipeline-status.env"
grep -q '^skipped_steps=winning_bids,contracts,api_backfill,retry_pending$' \
  "$TMP/pipeline/ops/pipeline-status.env"
grep -q '^retry_after_epoch=1787935800$' "$TMP/pipeline/ops/pipeline-status.env"
grep -q 'fetch_announcements' "$TMP/fake-calls"
! grep -Eq 'fetch_winning_bids|fetch_contracts|collect_bid_api_data|retry_pending_inputs' \
  "$TMP/fake-calls" || fail "API calls continued after HTTP 429"
! grep -Rqs 'supersecret' "$TMP/pipeline" || fail "secret leaked to pipeline logs"
grep -Rqs '\[REDACTED\]' "$TMP/pipeline" || fail "redaction marker missing"
rate_wait="$(
  PIPELINE_STATE_DIR="$TMP/pipeline/ops" SCHEDULER_NOW_EPOCH=1787849400 \
  SCHEDULER_NOW_DATE=2026-08-27 \
  SCHEDULER_NOW_HOUR=20 SCHEDULER_NOW_MINUTE=30 SCHEDULER_NOW_SECOND=0 \
  "$ROOT/scripts/run_all_pipelines.sh" --print-wait-seconds
)"
assert_eq "$rate_wait" 86400 "429 must wait for next daily window"
pass "429 fail-fast, skipped stages, failure status, and log redaction"

# 영속 일일 예산이 다 찬 경우도 다음 일일 창까지 쉬어야 한다.
mkdir -p "$TMP/pipeline-budget/ops/logs"
set +e
PATH="$TMP/fakebin:$PATH" FAKE_CALL_LOG="$TMP/fake-calls-budget" FAKE_FAILURE_MODE=budget \
  PIPELINE_STATE_DIR="$TMP/pipeline-budget/ops" SCHEDULER_NOW_EPOCH=1787849400 \
  SCHEDULER_NOW_HOUR=20 SCHEDULER_NOW_MINUTE=30 SCHEDULER_NOW_SECOND=0 \
  "$ROOT/scripts/run_all_pipelines.sh" --run-once > "$TMP/pipeline-budget.out" 2>&1
budget_rc=$?
set -e
[ "$budget_rc" -ne 0 ] || fail "daily budget exhaustion must fail"
grep -q '^rate_limit_count=1$' "$TMP/pipeline-budget/ops/pipeline-status.env"
grep -q '^retry_after_epoch=1787935800$' "$TMP/pipeline-budget/ops/pipeline-status.env"
! grep -Eq 'fetch_winning_bids|fetch_contracts|collect_bid_api_data|retry_pending_inputs' \
  "$TMP/fake-calls-budget" || fail "API calls continued after daily budget exhaustion"
pass "daily API budget waits for next fixed window"

# 평범한 비정상 종료도 뒤 단계를 부르지 않고 실패 상태로 남긴다.
mkdir -p "$TMP/pipeline-exit/ops/logs"
set +e
PATH="$TMP/fakebin:$PATH" FAKE_CALL_LOG="$TMP/fake-calls-exit" FAKE_FAILURE_MODE=exit \
  PIPELINE_STATE_DIR="$TMP/pipeline-exit/ops" \
  "$ROOT/scripts/run_all_pipelines.sh" --run-once > "$TMP/pipeline-exit.out" 2>&1
pipeline_exit_rc=$?
set -e
[ "$pipeline_exit_rc" -ne 0 ] || fail "nonzero stage must fail"
grep -q '^failed_steps=winning_bids$' "$TMP/pipeline-exit/ops/pipeline-status.env"
grep -q '^skipped_steps=contracts,api_backfill,retry_pending$' \
  "$TMP/pipeline-exit/ops/pipeline-status.env"
! grep -Eq 'fetch_contracts|collect_bid_api_data|retry_pending_inputs' \
  "$TMP/fake-calls-exit" || fail "API calls continued after nonzero stage"
pass "nonzero stage fail-fast"

# healthcheck 성공/실패 fixture.
health_now="$(date +%s)"
mkdir -p \
  "$TMP/health/api_raw/notices" \
  "$TMP/health/api_raw/winning_bids" \
  "$TMP/health/api_raw/contracts" \
  "$TMP/health/ops/logs"
for name in notices winning_bids contracts; do
  printf '{}\n' > "$TMP/health/api_raw/$name/latest.json"
done
cat > "$TMP/health/ops/logs/latest.log" <<'EOF'
[PIPELINE_SUCCESS] run_id=test
EOF
cat > "$TMP/health/ops/pipeline-status.env" <<EOF
status=success
run_id=test
last_attempt_epoch=$((health_now - 120))
last_success_epoch=$((health_now - 60))
last_success_date=$(date +%F)
failed_steps=
rate_limit_count=0
partial_error_count=0
run_log=/app/data/collected/ops/logs/latest.log
EOF
SKIP_DOCKER_CHECK=1 SKIP_DB_CHECK=1 \
  BIDCOMPASS_COLLECTED_DIR="$TMP/health" \
  PIPELINE_STATUS_FILE="$TMP/health/ops/pipeline-status.env" \
  "$ROOT/ops/check_bidcompass_health.sh" > "$TMP/health-ok.out"
grep -q '^BIDCOMPASS_HEALTH=OK$' "$TMP/health-ok.out"

sed -i.bak -e 's/status=success/status=failure/' -e 's/rate_limit_count=0/rate_limit_count=3/' \
  "$TMP/health/ops/pipeline-status.env"
rm -f "$TMP/health/ops/pipeline-status.env.bak"
set +e
SKIP_DOCKER_CHECK=1 SKIP_DB_CHECK=1 \
  BIDCOMPASS_COLLECTED_DIR="$TMP/health" \
  PIPELINE_STATUS_FILE="$TMP/health/ops/pipeline-status.env" \
  "$ROOT/ops/check_bidcompass_health.sh" > "$TMP/health-fail.out"
health_rc=$?
set -e
[ "$health_rc" -ne 0 ] || fail "failed/429 health status must fail"
grep -q 'HTTP 429' "$TMP/health-fail.out"
pass "healthcheck success and 429 failure fixtures"

# 상태만 성공이어도 raw/DB 기준 시각이 오래되면 실패해야 한다.
sed -i.bak -e 's/status=failure/status=success/' -e 's/rate_limit_count=3/rate_limit_count=0/' \
  "$TMP/health/ops/pipeline-status.env"
rm -f "$TMP/health/ops/pipeline-status.env.bak"
set +e
SKIP_DOCKER_CHECK=1 SKIP_DB_CHECK=1 \
  HEALTHCHECK_NOW_EPOCH=$((health_now + 108001)) \
  BIDCOMPASS_COLLECTED_DIR="$TMP/health" \
  PIPELINE_STATUS_FILE="$TMP/health/ops/pipeline-status.env" \
  "$ROOT/ops/check_bidcompass_health.sh" > "$TMP/health-stale.out"
stale_rc=$?
set -e
[ "$stale_rc" -ne 0 ] || fail "stale raw data must fail"
grep -q 'raw/notices 오래됨' "$TMP/health-stale.out"
pass "healthcheck data freshness failure"

# runtime 권한 사전점검.
"$ROOT/ops/prepare_runtime_layout.sh" "$TMP/collected" "$TMP/secrets" >/dev/null
printf 'fixture-api-key\n' > "$TMP/secrets/api_key"
printf 'fixture-db-password\n' > "$TMP/secrets/db_password"
printf 'fixture-django-secret\n' > "$TMP/secrets/django_secret_key"
chmod 600 "$TMP/secrets"/*
cat > "$TMP/.env.runtime" <<'EOF'
DB_NAME=bidcompass
DB_USER=postgres
DEBUG=False
ALLOWED_HOSTS=localhost,127.0.0.1
EOF
cat > "$TMP/.env" <<EOF
BIDCOMPASS_RUNTIME_ENV_FILE=$TMP/.env.runtime
BIDCOMPASS_SECRETS_DIR=$TMP/secrets
BIDCOMPASS_COLLECTED_DIR=$TMP/collected
DOCKER_LOG_MAX_SIZE=20m
DOCKER_LOG_MAX_FILES=5
EOF
chmod 600 "$TMP/.env" "$TMP/.env.runtime"
(
  cd "$ROOT"
  BIDCOMPASS_ENV_FILE="$TMP/.env" ./scripts/ops_preflight.sh --permissions-only
) > "$TMP/preflight.out"
grep -q 'PREFLIGHT_COMPLETE' "$TMP/preflight.out"
pass "private env/secret permission preflight"

# Compose는 raw를 명시적 호스트 bind로, 로그를 회전 설정으로 렌더링해야 한다.
if docker compose version >/dev/null 2>&1; then
  (
    cd "$ROOT"
    docker compose --env-file "$TMP/.env" config
  ) > "$TMP/compose.rendered"
  grep -q "$TMP/collected" "$TMP/compose.rendered"
  grep -q 'max-size: 20m' "$TMP/compose.rendered"
  ! grep -q 'fixture-api-key' "$TMP/compose.rendered" || fail "secret value rendered into compose config"
  pass "compose persistence, log rotation, and secret indirection"
else
  echo "SKIP: docker compose render"
fi

# raw 백업은 검증 가능한 tar.gz로 만들어진다.
"$ROOT/ops/backup_collected.sh" "$TMP/health" "$TMP/raw-backups" > "$TMP/backup.out"
archive="$(find "$TMP/raw-backups" -type f -name 'bidcompass-raw-*.tar.gz' -print -quit)"
[ -n "$archive" ] || fail "raw backup missing"
tar -tzf "$archive" | grep -q '^api_raw/notices/latest.json$'
pass "raw backup archive validation"

echo "ALL_OPS_HARDENING_TESTS_PASSED"
