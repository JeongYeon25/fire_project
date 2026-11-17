"""alerts 0003(알림 받을 곳 = 이메일) 마이그레이션 검증. 임시 SQLite 파일만 쓴다(개발 DB는 건드리지 않음)."""

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

MIGRATE_TO_0002 = """
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
MigrationExecutor(connection).migrate([("alerts", "0002_alert_resolved_at")])
"""


class EmailChannelMigrationTests(SimpleTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fire_mig_email_"))
        self.db = self.tmp / "old.sqlite3"
        self.env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "plants.tests.migration_settings",
            "MIGRATION_TEST_DB": str(self.db),
            "PYTHONIOENCODING": "utf-8",
        }
        self.run_py("-c", MIGRATE_TO_0002)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_py(self, *args):
        result = subprocess.run(
            [sys.executable, *args], cwd=settings.BASE_DIR, env=self.env, capture_output=True, text=True, encoding="utf-8"
        )
        if result.returncode != 0:
            self.fail(f"명령 실패: {args}\n{result.stdout}\n{result.stderr}")

    def query(self, sql):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def test_settings_become_email(self):
        con = sqlite3.connect(self.db)
        con.executescript(
            """
            INSERT INTO auth_user (id, password, last_login, is_superuser, username, first_name, last_name, email, is_staff, is_active, date_joined)
            VALUES (11, '!', '2026-10-01 00:00:00', 0, 'a', '', '', '', 0, 1, '2026-10-01 00:00:00'),
                   (12, '!', '2026-10-01 00:00:00', 0, 'b', '', '', '', 0, 1, '2026-10-01 00:00:00'),
                   (13, '!', '2026-10-01 00:00:00', 0, 'c', '', '', '', 0, 1, '2026-10-01 00:00:00');
            INSERT INTO alerts_usersetting (id, user_id, notify_water, notify_light, notify_sensor, notify_summary, channel)
            VALUES (1, 11, 1, 1, 1, 1, 'telegram'), (2, 12, 1, 0, 1, 1, 'kakao'), (3, 13, 0, 1, 1, 1, 'email');
            """
        )
        con.commit()
        con.close()
        self.run_py("manage.py", "migrate", "--noinput")
        self.assertEqual(
            self.query("SELECT id, user_id, notify_water, notify_light, channel FROM alerts_usersetting ORDER BY id"),
            [(1, 11, 1, 1, "email"), (2, 12, 1, 0, "email"), (3, 13, 0, 1, "email")],
        )
        # 예전 알림 기록의 channel(telegram)이 그대로인지는 plants.tests.test_migration_personal에서 본다.
