#!/usr/bin/env bash
# 실제 Compose 배포 전에 경로·권한·secret 분리·설정 렌더링을 확인한다.
set -euo pipefail

ENV_FILE="${BIDCOMPASS_ENV_FILE:-.env}"
PERMISSIONS_ONLY=0
[ "${1:-}" = "--permissions-only" ] && PERMISSIONS_ONLY=1

fail() { echo "PREFLIGHT_FAIL: $*" >&2; exit 1; }
ok() { echo "PREFLIGHT_OK: $*"; }

env_value() {
  local key="$1" file="$2"
  awk -F= -v key="$key" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "$file"
}

file_mode() {
  local value
  value="$(stat -f '%Lp' "$1" 2>/dev/null || true)"
  if [[ "$value" =~ ^[0-7]{3,4}$ ]]; then
    printf '%s\n' "$value"
  else
    stat -c '%a' "$1" 2>/dev/null
  fi
}

file_uid() {
  local value
  value="$(stat -f '%u' "$1" 2>/dev/null || true)"
  if [[ "$value" =~ ^[0-9]+$ ]]; then
    printf '%s\n' "$value"
  else
    stat -c '%u' "$1" 2>/dev/null
  fi
}

check_private_dir() {
  local directory="$1" mode owner
  [ -d "$directory" ] || fail "디렉터리 없음: $directory"
  [ ! -L "$directory" ] || fail "심볼릭 링크는 허용하지 않음: $directory"
  mode="$(file_mode "$directory")"
  [ "$mode" = "700" ] || fail "디렉터리 권한은 0700이어야 함: $directory (현재 $mode)"
  owner="$(file_uid "$directory")"
  [ "$owner" = "$(id -u)" ] || fail "현재 계정 소유가 아님: $directory"
}

check_private_file() {
  local file="$1" allow_empty="${2:-no}" mode owner
  [ -f "$file" ] || fail "파일 없음: $file"
  [ ! -L "$file" ] || fail "심볼릭 링크는 허용하지 않음: $file"
  mode="$(file_mode "$file")"
  case "$mode" in 600|400) ;; *) fail "권한은 0600 또는 0400이어야 함: $file (현재 $mode)" ;; esac
  owner="$(file_uid "$file")"
  [ "$owner" = "$(id -u)" ] || fail "현재 계정 소유가 아님: $file"
  [ "$allow_empty" = "yes" ] || [ -s "$file" ] || fail "필수 값이 비어 있음: $file"
}

check_private_file "$ENV_FILE" yes

RUNTIME_ENV="$(env_value BIDCOMPASS_RUNTIME_ENV_FILE "$ENV_FILE")"
SECRETS_DIR="$(env_value BIDCOMPASS_SECRETS_DIR "$ENV_FILE")"
COLLECTED_DIR="$(env_value BIDCOMPASS_COLLECTED_DIR "$ENV_FILE")"

[ -n "$RUNTIME_ENV" ] || RUNTIME_ENV=.env.runtime
case "$SECRETS_DIR" in /*) ;; *) fail "BIDCOMPASS_SECRETS_DIR는 절대 경로여야 함" ;; esac
case "$COLLECTED_DIR" in /*) ;; *) fail "BIDCOMPASS_COLLECTED_DIR는 절대 경로여야 함" ;; esac
[ "$SECRETS_DIR" != "/" ] && [ "$COLLECTED_DIR" != "/" ] || fail "루트 디렉터리는 사용할 수 없음"

check_private_file "$RUNTIME_ENV" yes
if grep -Eq '^(API_KEY|DB_PASSWORD|SECRET_KEY|OPENAI_API_KEY)=' "$RUNTIME_ENV"; then
  fail "runtime env에 비밀 키 이름이 들어 있음: $RUNTIME_ENV"
fi

check_private_dir "$SECRETS_DIR"
check_private_dir "$COLLECTED_DIR"
[ -w "$COLLECTED_DIR" ] || fail "collected 디렉터리에 쓸 수 없음: $COLLECTED_DIR"

check_private_file "$SECRETS_DIR/api_key"
check_private_file "$SECRETS_DIR/db_password"
check_private_file "$SECRETS_DIR/django_secret_key"
check_private_file "$SECRETS_DIR/openai_api_key" yes
ok "env/secret 권한과 분리"

if [ "$PERMISSIONS_ONLY" = "0" ]; then
  docker compose --env-file "$ENV_FILE" config --quiet
  ok "docker compose config"
  docker volume inspect bidcompass_pgdata >/dev/null
  ok "외부 PostgreSQL volume"
fi

echo "PREFLIGHT_COMPLETE"
