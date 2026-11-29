"""
Django settings for config project.

시크릿과 환경별 값은 프로젝트 루트의 .env에서 읽는다 (.env.example 참고).
Docker에서는 docker-compose의 env_file로 환경변수를 넣고 DJANGO_NO_DOTENV=1로 .env 파일 읽기를 건너뛴다.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# 컨테이너는 env_file로 받은 값만 쓴다(프로젝트 폴더를 마운트해도 그 안의 .env를 다시 읽지 않도록).
if os.environ.get("DJANGO_NO_DOTENV", "").strip().lower() not in {"1", "true", "yes", "on"}:
    load_dotenv(BASE_DIR / ".env")


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default):
    value = (os.environ.get(name) or "").strip()
    try:
        return int(value) if value else default
    except ValueError:
        raise RuntimeError(f".env의 {name}는 숫자여야 해요.") from None


def env_float(name, default):
    value = (os.environ.get(name) or "").strip()
    try:
        return float(value) if value else default
    except ValueError:
        raise RuntimeError(f".env의 {name}는 숫자여야 해요.") from None


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    raise RuntimeError(".env에 DJANGO_SECRET_KEY를 설정하세요. (.env.example 참고)")

DEBUG = env_bool("DJANGO_DEBUG", False)

ALLOWED_HOSTS = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "").split(",") if h.strip()]

# https 임시 링크(cloudflared)나 LAN 주소로 웹 화면의 로그인·저장 폼을 쓰려면 필요하다. 예: https://*.trycloudflare.com
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]

# https 보안 설정. 학교 서버는 http라 기본은 모두 꺼 둔다(http에서 켜면 로그인·저장이 깨진다). https로 바꾼 뒤에만 켠다.
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = env_bool("DJANGO_SECURE_COOKIES", False)
SECURE_SSL_REDIRECT = env_bool("DJANGO_SSL_REDIRECT", False)
SECURE_HSTS_SECONDS = env_int("DJANGO_HSTS_SECONDS", 0)  # 한 번 켜면 브라우저가 기억해서 되돌리기 어렵다


INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "accounts",
    "plants",
    "diary",
    "alerts",
    "advisor",
    "companion",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # DEBUG가 꺼져 있어도 정적 파일(static)을 gunicorn에서 바로 낸다
    "django.contrib.sessions.middleware.SessionMiddleware",
    "accounts.lcd.LcdModeMiddleware",  # ?lcd=1 이면 LCD(800x480) 배치
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.context_processors.profile",
                "accounts.lcd.lcd_mode",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # 비우면 프로젝트 폴더의 db.sqlite3. 컨테이너 시험 때 복사본을 쓰려면 경로를 준다(예: /usr/src/app/docker_test/db.sqlite3).
        "NAME": os.environ.get("DJANGO_DB_PATH", "").strip() or BASE_DIR / "db.sqlite3",
        # 센서 수신과 check_sensors가 동시에 쓸 때 "database is locked" 대신 잠깐 기다린다(초).
        "OPTIONS": {"timeout": 20},
    }
}


AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "accounts:onboarding"
LOGIN_REDIRECT_URL = "plants:home"
LOGOUT_REDIRECT_URL = "accounts:onboarding"


LANGUAGE_CODE = "ko-kr"
TIME_ZONE = "Asia/Seoul"
USE_I18N = True
USE_TZ = True


STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"  # collectstatic이 모으는 곳(whitenoise가 여기서 낸다)
# 압축만 하고 파일 이름에 해시를 붙이지 않는다(빠진 파일이 있어도 화면 전체가 오류가 나지 않게).
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

MEDIA_URL = "media/"
# 비우면 프로젝트 폴더의 media/. 복사본 DB로 시험할 때 사진 폴더 사본 경로를 준다(예: /usr/src/app/docker_test/transfer/media).
MEDIA_ROOT = Path(os.environ.get("DJANGO_MEDIA_ROOT", "").strip() or BASE_DIR / "media")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# 로그는 콘솔로(gunicorn·docker logs에서 보임). 메일 실패 등 경고 이상만.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {
        **{
            name: {"handlers": ["console"], "level": "WARNING", "propagate": False}
            for name in ("accounts", "plants", "diary", "alerts", "advisor", "companion")
        },
        # 사진 질문 한 번의 사용 토큰 수(숫자만). 사진·질문·답 원문은 남기지 않는다.
        "advisor.usage": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}


# 하드웨어 센서 기기 (plants/devices.py)
# 기기 키는 DB(SensorDevice.key_hash)에 해시로만 둔다. 수신 API는 DB만 본다.
# 아래는 예전 .env 키를 DB로 옮기는 `python manage.py adopt_env_device_keys` 전용(옮긴 뒤에는 .env에서 지워도 된다).
SENSOR_DEVICE_KEYS = {"pi-01": os.environ.get("SENSOR_KEY_PI01", "").strip()}
# 한 사용자가 쓸 수 있는 기기 수(보관한 기기는 세지 않는다)
DEVICE_LIMIT_PER_USER = 5

# 기기 연결 코드 (plants/pairing.py). 횟수는 Django 캐시(메모리, gunicorn 워커 1개)로 센다.
PAIR_START_PER_IP_PER_HOUR = env_int("PAIR_START_PER_IP_PER_HOUR", 10)   # 같은 IP의 /api/pair/start 시간당 횟수
PAIR_MAX_ACTIVE_CODES = env_int("PAIR_MAX_ACTIVE_CODES", 50)             # 동시에 기다리는(미사용·미만료) 코드 수
PAIR_CLAIM_FAIL_PER_USER = env_int("PAIR_CLAIM_FAIL_PER_USER", 10)       # 틀린 코드 입력: 사용자당 10분에
PAIR_CLAIM_FAIL_PER_IP = env_int("PAIR_CLAIM_FAIL_PER_IP", 10)           # 틀린 코드 입력: 같은 IP당 10분에(여러 계정으로 추측 막기)
PAIR_CLAIM_FAIL_WINDOW_SECONDS = 10 * 60
# 요청 IP를 읽을 헤더. 비어 있으면 REMOTE_ADDR(프록시 뒤에서는 모든 요청이 같은 IP로 보일 수 있음).
# cloudflared 뒤에서 서버 포트가 밖에 열려 있지 않을 때만 CF-Connecting-IP 처럼 프록시가 넣는 헤더 이름을 적는다(아무나 넣을 수 있는 헤더라서).
CLIENT_IP_HEADER = os.environ.get("CLIENT_IP_HEADER", "").strip()
if CLIENT_IP_HEADER and not CLIENT_IP_HEADER.startswith("HTTP_"):
    CLIENT_IP_HEADER = "HTTP_" + CLIENT_IP_HEADER.upper().replace("-", "_")

# 내 기기 화면에 보여 줄 전송 주소의 앞부분. 비어 있으면 접속한 주소로 만든다. 예: https://abc.trycloudflare.com
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
# cloudflared 같은 https 프록시 뒤에서 X-Forwarded-Proto를 믿을지(기본 꺼짐). 켜면 전송 주소가 https로 나온다.
if env_bool("DJANGO_TRUST_FORWARDED_PROTO", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# 토양수분 채널별 보정값 (공기 중 원시값, 물속 원시값). 수분 % = (공기 - 원시) / (공기 - 물) × 100, 0~100으로 자름.
# ※ 하드웨어 담당자 확인 전의 임시값. 규격(docs/hardware/api_spec_261021.txt 6번) 예시 "(590 - raw) / 321"의
#   321을 분모(공기 - 물속)로 보고 물속 원시값을 590 - 321 = 269 등으로 계산했다(교정 이후 실제 최저 원시값 284/218/256/224).
#   납땜 후 다시 재면 바꾸고 `python manage.py rebuild_device_readings --device pi-01`을 실행한다.
#   센서를 다른 흙(화분)에 옮겨 다시 쟀을 때처럼 어느 시각부터만 바꾸려면 여기를 고치지 말고
#   `python manage.py set_soil_calibration`(SoilCalibration 표, 그 시각 이후 값만 다시 계산)을 쓴다.
SOIL_CALIBRATION = {
    1: (590, 269),  # 분모 321
    2: (578, 252),  # 분모 326
    3: (577, 248),  # 분모 329
    4: (571, 216),  # 2026-11-01 측정: 마른 흙 571 = 0%, 물 흠뻑 준 직후 216 = 100% (분모 355)
}
# 이 범위를 벗어난 원시값(0, 1023 초과)은 센서 오류로 보고 판정에 쓰지 않는다.
SOIL_RAW_VALID = (1, 1023)

# 조도가 lux 단위로 바뀐 시각(서울, "YYYY-MM-DDTHH:MM:SS"). 그 전 값은 CdS 상대값이라 빛 판정에 쓰지 않는다.
# 비워 두면 모든 조도 값을 아직 확인 전으로 보고 빛 판정을 하지 않는다.
LIGHT_LUX_SINCE = os.environ.get("LIGHT_LUX_SINCE", "").strip() or None

# 센서를 만지며 교정한 구간. 이 시각(서울) 이전 행은 원시값만 저장하고 화분 측정값은 만들지 않는다.
SENSOR_IGNORE_BEFORE = os.environ.get("SENSOR_IGNORE_BEFORE", "").strip() or "2026-10-12T08:15:00"

# 기기 수신 API(POST /api/readings, 본문에 device_id·readings) 한 번에 받을 최대 줄 수
DEVICE_MAX_ROWS = 200

# '센서 연결 끊김' 기준: 마지막 유효 측정값이 이보다 오래되면 판정하지 않고 센서 점검 알림을 만든다.
SENSOR_STALE_AFTER_HOURS = 24  # 화분별 키로 직접 보내는 화분
DEVICE_STALE_AFTER_HOURS = 1  # 기기 채널에 연결된 화분 (1분 간격)

# 물 부족 판정(plants.services.water_judgment — 상태·HP·자동 할 일·LCD·알림이 모두 같은 판정)
# 최근 WATER_MEDIAN_MINUTES분 토양수분 중앙값이 작물 기준 미만이면 물 부족, 한번 부족하면 기준 + WATER_RELEASE_MARGIN 이상이 돼야 해제.
WATER_MEDIAN_MINUTES = env_int("WATER_MEDIAN_MINUTES", 30)
WATER_RELEASE_MARGIN = env_float("WATER_RELEASE_MARGIN", 5.0)  # 퍼센트포인트
# 같은 화분·같은 종류 알림이 해결된 지 이 시간 안에 다시 생기면 새로 만들지 않고 그 알림을 다시 연다(메일 다시 안 보냄).
ALERT_REOPEN_HOURS = env_float("ALERT_REOPEN_HOURS", 6.0)


# 식물 상담(AI에게 물어보기, advisor 앱). 회사·키·모델이 모두 있어야 켜진다(없으면 "AI 상담은 준비 중이에요").
# 키와 모델명은 코드에 쓰지 않는다. 지금 지원하는 회사: openai
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "").strip().lower()
LLM_API_KEY = os.environ.get("LLM_API_KEY", "").strip()
LLM_MODEL = os.environ.get("LLM_MODEL", "").strip()
LLM_TIMEOUT_SECONDS = env_int("LLM_TIMEOUT_SECONDS", 20)
# 출력 한도(추론 토큰 포함). 추론 모델은 생각하는 데도 이 한도를 쓰므로 답변 길이보다 넉넉히 둔다.
LLM_MAX_OUTPUT_TOKENS = env_int("LLM_MAX_OUTPUT_TOKENS", 1000)
# 추론 강도(지원하는 모델만). 비우면 보내지 않는다.
LLM_REASONING_EFFORT = os.environ.get("LLM_REASONING_EFFORT", "low").strip().lower()
# 이미지 질문(사진 상담). detail은 low/high/auto/original 중 하나(그 밖의 값은 low). 시간 제한은 gunicorn timeout(60초)보다 짧게.
LLM_IMAGE_DETAIL = os.environ.get("LLM_IMAGE_DETAIL", "low").strip().lower()
LLM_IMAGE_TIMEOUT_SECONDS = env_int("LLM_IMAGE_TIMEOUT_SECONDS", 40)
LLM_IMAGE_MAX_BYTES = 2 * 1024 * 1024  # 보내기 전 이미지 1장(1024px JPEG면 보통 수백 KB). 공식 문서에 1장 한도가 없어 우리가 정한 값
LLM_IMAGE_MAX_COUNT = 1  # 질문 한 번에 사진 1장
# 하루(서울 날짜) 질문 한도. 0이면 제한 없음. 켜져 있으면 답을 받지 못한 질문도 센다.
CHAT_DAILY_LIMIT = env_int("CHAT_DAILY_LIMIT", 30)  # 사용자당 (글 질문)
CHAT_GLOBAL_DAILY_LIMIT = env_int("CHAT_GLOBAL_DAILY_LIMIT", 300)  # 서비스 전체 (글 질문)
# 사진을 붙인 질문은 글 질문과 따로 센다(ChatUsage.photo_count). 0이면 제한 없음. 실패도 센다.
CHAT_PHOTO_DAILY_LIMIT = env_int("CHAT_PHOTO_DAILY_LIMIT", 5)  # 사용자당
CHAT_PHOTO_GLOBAL_DAILY_LIMIT = env_int("CHAT_PHOTO_GLOBAL_DAILY_LIMIT", 50)  # 서비스 전체
CHAT_PHOTO_LLM_SIDE = 1024  # 저장은 긴 변 1600px(사진첩과 같음), LLM에는 1024px JPEG로 줄여 보낸다
CHAT_QUESTION_MAX = 200  # 질문 글자 수
CHAT_HISTORY_SHOWN = 10  # 화면에 보여 줄 최근 대화 수
CHAT_HISTORY_PAIRS = 2  # 이어지는 질문을 위해 함께 보내는 직전 대화(질문+답) 쌍

# 식물과 대화(홈 화면, advisor/talk.py). 식물 말투 놀이 — 상담소와 횟수를 따로 센다. LLM 설정은 상담소와 같이 쓴다.
# 하루(서울 날짜) 한도는 기본으로 켜 둔다. 0이면 제한 없음. 답을 받지 못한 말도 센다.
TALK_DAILY_LIMIT = env_int("TALK_DAILY_LIMIT", 30)  # 사용자당
TALK_GLOBAL_DAILY_LIMIT = env_int("TALK_GLOBAL_DAILY_LIMIT", 300)  # 서비스 전체
TALK_INPUT_MAX = 100  # 사용자가 보내는 말 글자 수
TALK_REPLY_MAX = 200  # 식물 답 글자 수(넘으면 문장 끝에서 자른다)
TALK_HISTORY_SHOWN = 10  # 화면에 보여 줄 최근 대화 수
TALK_HISTORY_PAIRS = 3  # 함께 보내는 직전 대화(말+답) 쌍
# 출력 한도(추론 토큰 포함). 답은 한두 문장이지만 추론 모델이 생각하는 몫까지 넉넉히 둔다.
TALK_MAX_OUTPUT_TOKENS = env_int("TALK_MAX_OUTPUT_TOKENS", 600)

# Pi LCD 화면용 식물 일기(companion 앱). LLM 설정(회사·키·모델)은 위 상담소와 같이 쓴다.
DIARY_HOUR = env_int("DIARY_HOUR", 21)  # 매일 이 시각(서울) 이후 scheduler가 오늘 일기를 만든다
DIARY_DAILY_CALL_LIMIT = env_int("DIARY_DAILY_CALL_LIMIT", 4)  # 기기 하나의 하루 LLM 호출 상한(재요청 포함)
DIARY_GLOBAL_DAILY_CALL_LIMIT = env_int("DIARY_GLOBAL_DAILY_CALL_LIMIT", 10)  # 서비스 전체 하루 상한
DIARY_MAX_OUTPUT_TOKENS = env_int("DIARY_MAX_OUTPUT_TOKENS", 1500)
DIARY_COOLDOWN_MINUTES = 10  # 내 기기 화면 "오늘 일기 지금 만들기" 기기당 간격

# 식물과 대화로 쓰는 일기(diary/talk_diary.py). 버튼 한 번 = 1회(형식이 틀려 한 번 더 묻는 것도 그 1회 안), 실패도 센다. 0이면 제한 없음.
TALK_DIARY_DAILY_LIMIT = env_int("TALK_DIARY_DAILY_LIMIT", 3)  # 사용자당
TALK_DIARY_GLOBAL_DAILY_LIMIT = env_int("TALK_DIARY_GLOBAL_DAILY_LIMIT", 50)  # 서비스 전체
TALK_DIARY_MAX_OUTPUT_TOKENS = env_int("TALK_DIARY_MAX_OUTPUT_TOKENS", 1200)
TALK_DIARY_PAIRS = 20  # 일기 재료로 쓰는 그날 대화(말+답) 쌍, 최근 것부터
# 자동 생성(scheduler, make_talk_diary --due). 사용자 수동 한도와 따로 세고, 전체 하루 한도에는 함께 센다.
TALK_DIARY_HOUR = env_int("TALK_DIARY_HOUR", 21)  # 이 시각(서울) 이후, 그날 대화 일기가 없는 화분만
TALK_DIARY_AUTO_PER_RUN = env_int("TALK_DIARY_AUTO_PER_RUN", 10)  # 한 번 실행에 시도하는 화분 수
TALK_DIARY_AUTO_MAX_ATTEMPTS = env_int("TALK_DIARY_AUTO_MAX_ATTEMPTS", 2)  # 한 화분 하루 시도 수(실패 포함)
VISIT_KEEP_DAYS = 30  # 방문 기록 보관 기간

# 알림 메일 (alerts/emails.py). EMAIL_HOST가 비어 있으면 실제로 보내지 않고 터미널에 출력한다.
# 비밀번호는 코드에 쓰지 않는다. 587(STARTTLS)이면 EMAIL_USE_TLS=1, 465(SSL)이면 EMAIL_USE_SSL=1 (둘 중 하나만).
EMAIL_HOST = os.environ.get("EMAIL_HOST", "").strip()
EMAIL_PORT = env_int("EMAIL_PORT", 587)
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "").strip()
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "").strip()
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", False)
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", False)
if EMAIL_USE_TLS and EMAIL_USE_SSL:
    raise RuntimeError(".env의 EMAIL_USE_TLS와 EMAIL_USE_SSL은 둘 중 하나만 켜 주세요.")
EMAIL_BACKEND = (
    "django.core.mail.backends.smtp.EmailBackend" if EMAIL_HOST else "django.core.mail.backends.console.EmailBackend"
)
EMAIL_TIMEOUT = 5  # 초. 메일 서버가 느려도 오래 붙잡지 않는다.
# 보내는 사람 표시: "심어스 <주소>". 비어 있으면 EMAIL_HOST_USER, 그것도 없으면 개발용 주소.
_from_address = os.environ.get("DEFAULT_FROM_EMAIL", "").strip() or EMAIL_HOST_USER or "noreply@localhost"
DEFAULT_FROM_EMAIL = _from_address if "<" in _from_address else f"심어스 <{_from_address}>"
# 알림 메일을 백그라운드 스레드로 보낼지(센서 수신 API 응답을 늦추지 않으려고). 테스트에서는 끄고 바로 보낸다.
ALERT_EMAIL_ASYNC = True
TEST_EMAIL_MIN_INTERVAL_SECONDS = 60  # 테스트 메일: 1분에 한 번
TEST_EMAIL_DAILY_LIMIT = 5  # 테스트 메일: 하루(서울 날짜) 5통

# 테스트 중에는 실제 LLM·네트워크 호출을 막는다(.env에 키가 있어도). config/test_runner.py
TEST_RUNNER = "config.test_runner.NoNetworkTestRunner"
