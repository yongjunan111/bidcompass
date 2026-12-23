#!/usr/bin/env bash
# 운영 디렉터리와 빈 secret 파일을 안전한 권한으로 준비한다.
# 값을 채우거나 Compose를 실행하지는 않는다.
set -euo pipefail

umask 077

COLLECTED_DIR="${1:-}"
SECRETS_DIR="${2:-}"

if [ -z "$COLLECTED_DIR" ] || [ -z "$SECRETS_DIR" ]; then
  echo "사용법: $0 /absolute/collected-dir /absolute/secrets-dir" >&2
  exit 2
fi
case "$COLLECTED_DIR" in /*) ;; *) exit 2 ;; esac
case "$SECRETS_DIR" in /*) ;; *) exit 2 ;; esac
[ "$COLLECTED_DIR" != "/" ] && [ "$SECRETS_DIR" != "/" ] || exit 2
[ "$COLLECTED_DIR" != "$SECRETS_DIR" ] || exit 2
[ ! -L "$COLLECTED_DIR" ] && [ ! -L "$SECRETS_DIR" ] || {
  echo "심볼릭 링크 경로는 사용할 수 없어요." >&2
  exit 1
}

mkdir -p \
  "$COLLECTED_DIR/api_raw/notices" \
  "$COLLECTED_DIR/api_raw/winning_bids" \
  "$COLLECTED_DIR/api_raw/contracts" \
  "$COLLECTED_DIR/api_raw/a_values" \
  "$COLLECTED_DIR/api_raw/prelim_prices" \
  "$COLLECTED_DIR/ops/logs" \
  "$SECRETS_DIR"
chmod 700 "$COLLECTED_DIR" "$COLLECTED_DIR/ops" "$COLLECTED_DIR/ops/logs" "$SECRETS_DIR"

for name in api_key db_password django_secret_key openai_api_key; do
  [ ! -L "$SECRETS_DIR/$name" ] || {
    echo "secret 파일은 심볼릭 링크일 수 없어요: $SECRETS_DIR/$name" >&2
    exit 1
  }
  if [ -e "$SECRETS_DIR/$name" ] && [ ! -f "$SECRETS_DIR/$name" ]; then
    echo "secret 경로가 일반 파일이 아니에요: $SECRETS_DIR/$name" >&2
    exit 1
  fi
  if [ ! -e "$SECRETS_DIR/$name" ]; then
    : > "$SECRETS_DIR/$name"
  fi
  chmod 600 "$SECRETS_DIR/$name"
done

echo "RUNTIME_LAYOUT_READY collected=$COLLECTED_DIR secrets=$SECRETS_DIR"
echo "필수 secret 세 파일에 값을 넣은 뒤 scripts/ops_preflight.sh를 실행하세요."
