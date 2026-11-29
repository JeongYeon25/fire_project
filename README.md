# 반려식물 관리 서비스

식물을 자꾸 죽이는 초보자를 위한 개인 반려식물 관리 웹 서비스입니다.
화분 센서(토양수분·조도·온도·습도) 값으로 식물 상태를 판정하고, 물이나 빛이 부족하면 이메일로 먼저 알려 줍니다.
웹에서 센서 그래프, 사진첩, 다이어리, 할 일, 식물 상담소(AI 답변)를 쓸 수 있습니다.

Django 6.0 · SQLite · Django 템플릿 + 순수 JavaScript · Python 3.14

## 처음 실행하는 방법

```powershell
pip install -r requirements.txt
copy .env.example .env
```

`.env`의 `DJANGO_SECRET_KEY`를 긴 임의 문자열로 바꿉니다.

```powershell
python -c "import secrets; print(secrets.token_urlsafe(50))"
```

```powershell
python manage.py migrate
python manage.py loaddata crops      # 작물 기준값
python manage.py runserver
```

브라우저에서 http://127.0.0.1:8000 을 열고 회원가입 → 작물 선택 → 이름 짓기 순서로 시작합니다.
식물 상담소를 쓰려면 `.env`에 `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`을 채웁니다(비어 있으면 상담소는 꺼진 상태로 표시).
알림 메일은 `.env`의 `EMAIL_HOST`가 비어 있으면 서버 터미널에 출력만 하고, 메일 서버 정보(`EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` 또는 `EMAIL_USE_SSL`, `DEFAULT_FROM_EMAIL`)를 채우면 실제로 보냅니다.

## 폴더

| 폴더 | 내용 |
|---|---|
| `config/` | 설정, 주소 연결, 테스트 실행기(테스트 중 외부 네트워크 차단) |
| `accounts/` | 회원가입·로그인·온보딩·사용 안내, 프로필 |
| `plants/` | 작물·화분·센서값·사진·할 일, 상태 판정, 그래프, 센서 수신 API, 센서 기기 관리, 관리 명령(`management/commands`), 작물 초기 데이터(`fixtures/crops.json`) |
| `alerts/` | 알림 기록과 알림 설정, 알림 메일, 센서 점검 |
| `diary/` | 개인 다이어리 |
| `advisor/` | 식물 상담소(화분 데이터를 요약해 AI에게 질문, 대화 기록·하루 한도) |
| `templates/` | 공통 화면 틀 |
| `static/` | CSS, JavaScript, 작물 그림(`characters/`) |

## 화분 삭제

화분 상세 팝업 맨 아래 "화분 삭제"에서 지울 수 있습니다(화분 주인만). 그 화분의 센서 기록·일기·알림·사진(파일 포함)·할 일·상담 기록이 함께 지워지고 되돌릴 수 없습니다. 연결된 기기 채널은 연결만 풀리고, 기기가 보낸 원시값(기기 원시값)은 남습니다.

## 센서 전송 API

센서는 `POST /api/readings`로 JSON을 보내고, 헤더 `X-API-Key`에 키를 넣습니다. 화분 하나에서 값 하나를 보낼 때는 화분 키와 `{"moisture": 42.5, "light": 12.3, "temp": 23.1, "humidity": 55}`를 보냅니다. 라즈베리파이 같은 기기가 여러 화분 값을 한 번에 보낼 때는 "내 기기" 화면에서 기기를 등록해 받은 기기 키와 `{"device_id": "...", "readings": [{"time": "...", "soil1": ..., "soil2": ..., "light": ..., "temp": ..., "hum": ..., "n_samples": 1}]}`를 보냅니다. 키가 맞지 않으면 401이고, 서버 확인은 `GET /health`입니다.

새 기기는 키를 손으로 넣지 않고 연결 코드로 연결할 수도 있습니다. 기기가 키를 스스로 만들어 해시만 `POST /api/pair/start`로 보내면 6자리 코드(10분 만료)를 받아 화면에 띄우고, 사용자가 "내 기기" → "연결 코드로 기기 연결"에 코드와 화분을 넣으면 새 기기가 그 화분에 연결됩니다. 기기는 `POST /api/pair/poll`로 연결됐는지 확인합니다. 시작 요청은 같은 IP당 시간당 10번, 틀린 코드는 사용자당·IP당 10분에 10번까지 받습니다.

## 기기 화면(LCD)용 API

라즈베리파이는 센서 전송과 같은 기기 키(`X-API-Key`)로 아래 두 주소를 씁니다. 키가 틀리면 401, 다른 기기의 `device_id`면 403입니다.

- `POST /api/visits` — 본문 `{"device_id": "...", "visits": [{"time": "2026-11-17T09:02:11"}]}`(시간대가 없으면 서울 시각, 한 번에 200줄까지). 같은 기기·시각은 덮어쓰고, 잘못된 줄은 건너뛰어 항상 200 `{"saved": N, "skipped": [...]}`. 방문 기록은 30일 뒤 지워집니다.
- `GET /api/diary/latest?device_id=...` — 가장 최근 식물 일기 `{"date", "created_at", "diary", "lines": {"happy": [...], "sad": [...], "angry": [...]}}`, 아직 없으면 404.

식물이 쓴 일기는 화분마다 하루 하나입니다. 그날의 센서 요약·방문 기록(기기에 연결된 화분)·그날 식물과 나눈 대화·어제 일기로 LLM에 한 번 요청해 일기와 LCD용 기분별 짧은 문장을 함께 씁니다(형식이 틀리면 한 번만 다시 요청, 대화에 나오지 않은 사건 낱말이 든 문장은 뺌, 실패하면 전에 쓴 일기 유지). 매일 21시(서울) 이후 scheduler(`python manage.py make_plant_diary --due [--dry-run]`)가 기기가 고른 화분과 그날 대화가 있는 화분 중 그날 일기가 없는 것만 만듭니다(덮어쓰지 않음, 한 번에 10개·화분당 하루 2번 시도, 사용량 한도·키 오류면 그날 멈춤). 버튼은 다이어리 '식물이 쓴 일기'의 "오늘 일기 쓰기", 식물과 대화 창의 "식물 일기 쓰기", 내 기기 화면의 "오늘 일기 지금 만들기"이고 그날 일기를 새로 씁니다(세 버튼 합쳐 사용자 하루 3번, 같은 화분 10분에 한 번). 호출 상한은 화분당 하루 4번·전체 하루 60번(버튼+자동)입니다. LCD 화면(`/api/diary/latest`)은 기기가 고른 화분("내 기기"에서 고름, 비우면 가장 낮은 채널)의 일기 중 기분별 문장이 있는 최신 것을 보여 줍니다. `python manage.py make_device_diary --device <기기 ID> [--force] [--dry-run]`으로 그 화분 일기를 바로 만들 수 있습니다.

"내 다이어리"에는 사람이 직접 쓴 글만 보입니다. 예전 대화 일기와 기기 일기는 companion 0003 마이그레이션에서 '식물이 쓴 일기'로 복사했고(원래 행은 남김), 옛 명령 이름 `make_device_diary --due`·`make_talk_diary --due`는 한 배포 동안 `make_plant_diary --due`와 같은 일을 합니다.

## 배포 (AWS EC2, Docker)

Ubuntu 24.04 EC2 한 대에서 `docker compose`로 실행합니다. 웹(`web`, gunicorn `config.wsgi:application`, 워커 1·스레드 8)과 10분마다 `check_sensors`·`make_plant_diary --due`·`purge_pairing_codes`를 돌리는 `scheduler` 두 컨테이너가 프로젝트 폴더를 `/usr/src/app`에 마운트해 같은 `db.sqlite3`를 씁니다.

- **보안 그룹**: SSH(22)는 내 IP만, 웹(HTTP 80)은 전체(0.0.0.0/0) 허용.
- **서버용 `.env`**(값에 따옴표를 쓰지 않음 — docker는 따옴표까지 값으로 읽음): `DJANGO_DEBUG=0`, 새 `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS=서버IP`, `PUBLIC_BASE_URL=http://서버IP`, `WEB_PORT=80`, `UID=1000`, `GID=1000`(서버에서 `id -u`, `id -g`). 
- http 기준이라 `DJANGO_SECURE_COOKIES`, `DJANGO_SSL_REDIRECT`, `DJANGO_HSTS_SECONDS`는 비워 둡니다(https로 바꾼 뒤에만 켬. http에서 켜면 로그인이 안 됨).
- 정적 파일은 whitenoise가 냅니다(`collectstatic` 필요). 사진은 화분 주인만 보는 주소(`/photos/<번호>/file/`)로만 보입니다.
- 라즈베리파이 전송 주소: `http://서버IP/api/readings`. 서버가 200을 주지 않으면 Pi가 같은 값을 계속 다시 보내므로 `DJANGO_ALLOWED_HOSTS`에 서버 IP가 꼭 있어야 합니다.

서버에서(프로젝트 폴더):

```bash
docker compose build
docker compose run --rm web python manage.py migrate
docker compose run --rm web python manage.py collectstatic --noinput
docker compose up -d
curl -s http://서버IP/health    # {"status": "ok"}
docker compose logs --tail 50 web scheduler
```

내 PC 시험은 `docker-compose.test.yml`(시험용 `.env.docker-test`와 `docker_test/db.sqlite3` 복사본만 사용, http://localhost:18000)로 합니다.

## 테스트

```powershell
python manage.py test
```

테스트 중에는 실제 AI 호출과 외부 네트워크 연결을 막아 둡니다(`.env`에 키가 있어도 호출하지 않음).
