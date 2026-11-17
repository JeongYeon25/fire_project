"""배포용 환경변수(http 기본값, DB 경로, .env 건너뛰기, whitenoise) 확인.

설정은 프로세스마다 한 번만 읽히므로 별도 프로세스에서 config.settings를 불러 값만(참/거짓·숫자·준 경로) 출력한다.
.env의 값은 출력하지 않는다.
"""

import json
import os
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase

PROBE = """
import json
from config import settings as s
print(json.dumps({
    "session_secure": s.SESSION_COOKIE_SECURE,
    "csrf_secure": s.CSRF_COOKIE_SECURE,
    "ssl_redirect": s.SECURE_SSL_REDIRECT,
    "hsts": s.SECURE_HSTS_SECONDS,
    "db": str(s.DATABASES["default"]["NAME"]),
    "db_timeout": s.DATABASES["default"]["OPTIONS"]["timeout"],
    "whitenoise": "whitenoise.middleware.WhiteNoiseMiddleware" in s.MIDDLEWARE,
    "whitenoise_index": s.MIDDLEWARE.index("whitenoise.middleware.WhiteNoiseMiddleware"),
    "static_storage": s.STORAGES["staticfiles"]["BACKEND"],
    "debug": s.DEBUG,
}))
"""

# 테스트용 값. 실제 키가 아니다.
BASE_ENV = {"DJANGO_NO_DOTENV": "1", "DJANGO_SECRET_KEY": "test-only-not-a-secret", "PYTHONIOENCODING": "utf-8"}
DEPLOY_KEYS = ["DJANGO_SECURE_COOKIES", "DJANGO_SSL_REDIRECT", "DJANGO_HSTS_SECONDS", "DJANGO_DB_PATH", "DJANGO_DEBUG"]


def run_probe(**env):
    clean = {k: v for k, v in os.environ.items() if k not in DEPLOY_KEYS and k != "DJANGO_SECRET_KEY"}
    result = subprocess.run(
        [sys.executable, "-c", PROBE], cwd=settings.BASE_DIR, env={**clean, **BASE_ENV, **env},
        capture_output=True, text=True, encoding="utf-8",
    )
    return result


class DeploySettingsTests(SimpleTestCase):
    def probe(self, **env):
        result = run_probe(**env)
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        return json.loads(result.stdout)

    def test_http_defaults(self):
        values = self.probe()
        self.assertFalse(values["session_secure"])
        self.assertFalse(values["csrf_secure"])
        self.assertFalse(values["ssl_redirect"])
        self.assertEqual(values["hsts"], 0)
        self.assertFalse(values["debug"])
        self.assertTrue(values["db"].endswith("db.sqlite3"))
        self.assertEqual(values["db_timeout"], 20)

    def test_https_switches(self):
        values = self.probe(DJANGO_SECURE_COOKIES="1", DJANGO_SSL_REDIRECT="1", DJANGO_HSTS_SECONDS="3600")
        self.assertTrue(values["session_secure"])
        self.assertTrue(values["csrf_secure"])
        self.assertTrue(values["ssl_redirect"])
        self.assertEqual(values["hsts"], 3600)

    def test_db_path(self):
        values = self.probe(DJANGO_DB_PATH="/usr/src/app/docker_test/db.sqlite3")
        self.assertEqual(values["db"], "/usr/src/app/docker_test/db.sqlite3")

    def test_whitenoise_right_after_security(self):
        values = self.probe()
        self.assertTrue(values["whitenoise"])
        self.assertEqual(values["whitenoise_index"], 1)
        self.assertEqual(values["static_storage"], "whitenoise.storage.CompressedStaticFilesStorage")

    def test_no_dotenv_skips_env_file(self):
        """DJANGO_NO_DOTENV=1이면 .env를 읽지 않는다: 시크릿 키를 환경변수로 주지 않으면 시작하지 않는다."""
        clean = {k: v for k, v in os.environ.items() if k != "DJANGO_SECRET_KEY"}
        result = subprocess.run(
            [sys.executable, "-c", PROBE], cwd=settings.BASE_DIR,
            env={**clean, "DJANGO_NO_DOTENV": "1", "PYTHONIOENCODING": "utf-8"},
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY", result.stderr)
