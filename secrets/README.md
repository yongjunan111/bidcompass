# Runtime secrets

운영 키는 저장소 밖의 전용 디렉터리에 아래 네 파일로 둬요.

- `api_key`: 공공데이터 API 키
- `db_password`: PostgreSQL 비밀번호
- `django_secret_key`: Django secret key
- `openai_api_key`: OpenAI 키. 쓰지 않으면 빈 파일로 둬도 돼요.

디렉터리는 `0700`, 파일은 `0600`, 소유자는 서비스를 실행하는 macOS 계정이어야 해요.
Compose에는 파일 경로만 들어가고 값은 들어가지 않아요. 앱 시작 래퍼가 `/run/secrets`에서 읽어 기존 환경변수로 넘겨요.

준비 뒤 `scripts/ops_preflight.sh`를 실행하면 경로, 권한, 빈 필수 값, Compose 렌더링을 배포 전에 확인할 수 있어요.
