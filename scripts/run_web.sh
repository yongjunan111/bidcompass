#!/usr/bin/env bash
set -euo pipefail

mkdir -p /app/static/frontend
cp -r /opt/frontend-dist/. /app/static/frontend/
# 현재 운영 구성은 별도의 static 프록시가 없어서 DEBUG=False에서도
# runserver가 빌드된 SPA 자산을 직접 내보내야 한다.
exec python manage.py runserver --insecure 0.0.0.0:8010
