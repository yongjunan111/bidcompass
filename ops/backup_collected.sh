#!/usr/bin/env bash
# DB dump와 별개로 raw JSON + 파이프라인 상태를 호스트 백업에 보관한다.
set -euo pipefail

umask 077

SOURCE_DIR="${1:-${BIDCOMPASS_COLLECTED_DIR:-}}"
BACKUP_DIR="${2:-${BIDCOMPASS_RAW_BACKUP_DIR:-}}"
RETENTION="${RAW_BACKUP_RETENTION:-14}"

usage() {
  echo "사용법: $0 /absolute/collected-dir /absolute/backup-dir" >&2
  exit 2
}

[ -n "$SOURCE_DIR" ] && [ -n "$BACKUP_DIR" ] || usage
case "$SOURCE_DIR" in /*) ;; *) usage ;; esac
case "$BACKUP_DIR" in /*) ;; *) usage ;; esac
[ "$SOURCE_DIR" != "/" ] && [ "$BACKUP_DIR" != "/" ] || usage
[ "$SOURCE_DIR" != "$BACKUP_DIR" ] || usage
[ -d "$SOURCE_DIR/api_raw" ] || { echo "api_raw 디렉터리가 없어요: $SOURCE_DIR" >&2; exit 1; }
[[ "$RETENTION" =~ ^[0-9]+$ ]] && ((RETENTION > 0)) || {
  echo "RAW_BACKUP_RETENTION은 1 이상의 숫자여야 해요." >&2
  exit 2
}

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
SOURCE_DIR="$(cd "$SOURCE_DIR" && pwd -P)"
BACKUP_DIR="$(cd "$BACKUP_DIR" && pwd -P)"
case "$BACKUP_DIR/" in "$SOURCE_DIR/"*) echo "백업 경로를 collected 안에 둘 수 없어요." >&2; exit 2 ;; esac
case "$SOURCE_DIR/" in "$BACKUP_DIR/"*) echo "collected 경로를 백업 경로 안에 둘 수 없어요." >&2; exit 2 ;; esac

stamp="$(date '+%Y%m%d-%H%M%S')"
tmp="$BACKUP_DIR/.inprogress-bidcompass-raw-$stamp.tar.gz"
final="$BACKUP_DIR/bidcompass-raw-$stamp.tar.gz"

cleanup() { rm -f "$tmp"; }
trap cleanup EXIT INT TERM

members=(api_raw)
[ -d "$SOURCE_DIR/ops" ] && members+=(ops)
tar -C "$SOURCE_DIR" -czf "$tmp" "${members[@]}"
tar -tzf "$tmp" >/dev/null
[ "$(stat -f '%z' "$tmp" 2>/dev/null || stat -c '%s' "$tmp")" -gt 0 ]
mv -f "$tmp" "$final"
chmod 600 "$final"
trap - EXIT INT TERM

count=0
while IFS= read -r archive; do
  count=$((count + 1))
  if ((count > RETENTION)); then rm -f -- "$archive"; fi
done < <(ls -1t "$BACKUP_DIR"/bidcompass-raw-*.tar.gz 2>/dev/null || true)

echo "RAW_BACKUP_OK file=$final"
