#!/usr/bin/env bash
# Docker Compose secret 파일을 기존 애플리케이션 환경변수로 넘긴다.
# 값은 Docker container config에 남기지 않고 실행 프로세스에만 주입한다.
set -euo pipefail

load_secret() {
  local env_name="$1" file_name="$2" required="${3:-required}"
  local path="/run/secrets/$file_name"

  if [ ! -f "$path" ]; then
    if [ "$required" = "required" ]; then
      echo "필수 secret 파일이 없어요: $file_name" >&2
      exit 78
    fi
    export "$env_name="
    return
  fi

  local value
  value="$(tr -d '\r\n' < "$path")"
  if [ -z "$value" ] && [ "$required" = "required" ]; then
    echo "필수 secret 파일이 비어 있어요: $file_name" >&2
    exit 78
  fi
  export "$env_name=$value"
}

load_secret API_KEY api_key
load_secret DB_PASSWORD db_password
load_secret SECRET_KEY django_secret_key
load_secret OPENAI_API_KEY openai_api_key optional

exec "$@"
