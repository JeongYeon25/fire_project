"""대화 일기 자동 생성(diary.talk_diary.run_due, make_talk_diary --due). LLM은 전부 가짜(llm._send mock)."""

import io
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from advisor import llm
from advisor.models import TalkMessage
from advisor.tests import FakeSend, openai_reply
from plants.models import Plant
from plants.removal import delete_plant

from . import talk_diary
from .models import DiaryEntry, TalkDiaryRun, TalkDiaryUsage
from .test_talk_diary import GOOD, TalkDiaryTestCase

NOW = timezone.make_aware(timezone.datetime(2026, 11, 29, 21, 30))
AUTO = dict(TALK_DIARY_HOUR=21, TALK_DIARY_AUTO_PER_RUN=10, TALK_DIARY_AUTO_MAX_ATTEMPTS=2,
            TALK_DIARY_DAILY_LIMIT=3, TALK_DIARY_GLOBAL_DAILY_LIMIT=50)
QUOTA = (429, b'{"error": {"code": "credit_balance_exhausted", "type": "insufficient_quota", "message": "BODY-SECRET"}}')


@override_settings(**AUTO)
class AutoTestCase(TalkDiaryTestCase):
    def setUp(self):
        super().setUp()
        self.minute = 0

    def chat(self, plant=None, said="오늘 기분 어때?", reply="목이 조금 말라요~", error=False, owner=None):
        self.minute += 2
        self.talk(said, reply, plant=plant, owner=owner, at=NOW - timedelta(hours=3) + timedelta(minutes=self.minute), error=error)

    def run_due(self, *replies, now=NOW, **kwargs):
        fake = FakeSend(*(replies or [openai_reply(GOOD)]))
        with mock.patch.object(llm, "_send", fake):
            summary = talk_diary.run_due(now=now, **kwargs)
        return summary, fake

    def new_plant(self, slot, owner=None, name=None):
        return Plant.objects.create(owner=owner or self.user, slot=slot, name=name or f"화분{slot}", crop=self.tomato)

    def talk_diaries(self):
        return DiaryEntry.objects.filter(source=DiaryEntry.SOURCE_TALK)


class AutoMakeTests(AutoTestCase):
    def test_makes_one_per_plant_with_talk(self):
        b = self.new_plant("B")
        self.new_plant("C")  # 대화 없음
        d = self.new_plant("D")
        self.chat()
        self.chat(plant=b)
        self.chat(plant=d, error=True)  # 오류 안내뿐 → 정상 대화 아님
        self.chat(plant=self.other_plant, owner=self.other)
        summary, fake = self.run_due()
        self.assertEqual((summary.made, summary.failed), (3, 0))
        self.assertEqual(len(fake.calls), 3)
        made = {(e.owner_id, e.plant_id, e.diary_date) for e in self.talk_diaries()}
        day = timezone.localdate(NOW)
        self.assertEqual(made, {(self.user.pk, self.plant.pk, day), (self.user.pk, b.pk, day), (self.other.pk, self.other_plant.pk, day)})
        entry = self.talk_diaries().get(plant=self.plant)
        self.assertEqual((entry.content, entry.is_auto, entry.source), (GOOD, False, "talk"))
        # 다이어리에서 같은 표시
        res = self.client.get(f"/diary/?plant={self.plant.slot}")
        self.assertContains(res, "식물과 대화로 쓴 일기")
        self.assertContains(res, GOOD)
        # 사용자 수동 한도는 쓰지 않았다
        self.assertFalse(TalkDiaryUsage.objects.exists())
        self.assertEqual(sorted(TalkDiaryRun.objects.values_list("attempts", "ok")), [(1, True)] * 3)

    def test_before_hour_does_nothing(self):
        self.chat()
        summary, fake = self.run_due(now=NOW.replace(hour=20, minute=59))
        self.assertEqual((summary.stopped, fake.calls), ("early", []))
        self.assertFalse(TalkDiaryRun.objects.exists())

    def test_disabled_does_nothing(self):
        self.chat()
        with override_settings(LLM_API_KEY=""):
            summary, fake = self.run_due()
        self.assertEqual((summary.stopped, fake.calls), ("disabled", []))

    def test_does_not_overwrite_existing_talk_diary(self):
        self.chat()
        DiaryEntry.objects.create(owner=self.user, plant=self.plant, source="talk", diary_date=timezone.localdate(NOW), content="수동 일기")
        summary, fake = self.run_due()
        self.assertEqual((summary.made, summary.skipped, fake.calls), (0, 1, []))
        self.assertEqual(self.talk_diaries().get().content, "수동 일기")

    def test_second_run_same_day_does_nothing(self):
        self.chat()
        self.run_due()
        summary, fake = self.run_due(now=NOW + timedelta(minutes=10))
        self.assertEqual((summary.made, fake.calls), (0, []))
        self.assertEqual(self.talk_diaries().count(), 1)

    def test_yesterdays_talk_not_used(self):
        self.talk("어제 말", "어제 답", at=NOW - timedelta(days=1))
        summary, fake = self.run_due()
        self.assertEqual((summary.made, fake.calls), (0, []))

    def test_manual_made_meanwhile_is_kept(self):
        self.chat()

        def manual_then_reply(url, headers, body, timeout):
            DiaryEntry.objects.create(owner=self.user, plant=self.plant, source="talk", diary_date=timezone.localdate(NOW), content="그 사이 수동")
            return openai_reply(GOOD)

        with mock.patch.object(llm, "_send", manual_then_reply):
            summary = talk_diary.run_due(now=NOW)
        self.assertEqual((summary.made, summary.skipped), (0, 1))
        self.assertEqual(self.talk_diaries().get().content, "그 사이 수동")
        self.assertEqual(TalkDiaryRun.objects.get().error_kind, "exists")

    def test_manual_button_after_auto_still_works(self):
        self.chat()
        self.run_due()
        with mock.patch.object(talk_diary.timezone, "now", return_value=NOW + timedelta(minutes=5)):
            res, _ = self.make(fake=FakeSend(openai_reply("주인님이 또 말을 걸어 줬어요. 저는 정말 기뻤어요.")))
        self.assertContains(res, "오늘 대화로 쓴 일기를 바꿨어요.")
        self.assertEqual(self.talk_diaries().count(), 1)
        self.assertEqual(TalkDiaryUsage.objects.get().count, 1)


class AutoLimitTests(AutoTestCase):
    def test_per_run_cap(self):
        for slot in "BCD":
            self.chat(plant=self.new_plant(slot))
        with override_settings(TALK_DIARY_AUTO_PER_RUN=2):
            summary, fake = self.run_due()
            self.assertEqual((summary.made, len(fake.calls)), (2, 2))
            summary, fake = self.run_due(now=NOW + timedelta(minutes=10))
            self.assertEqual((summary.made, len(fake.calls)), (1, 1))
            summary, fake = self.run_due(now=NOW + timedelta(minutes=20))
            self.assertEqual((summary.made, fake.calls), (0, []))
        self.assertEqual(self.talk_diaries().count(), 3)

    def test_failures_retried_at_most_max_attempts(self):
        self.chat()
        with self.assertLogs("diary.talk_diary", level="WARNING"), self.assertLogs("advisor.llm", level="WARNING"):
            first, fake1 = self.run_due(llm.LLMError("timeout"))
            second, fake2 = self.run_due(llm.LLMError("timeout"), now=NOW + timedelta(minutes=10))
        third, fake3 = self.run_due(now=NOW + timedelta(minutes=20))
        self.assertEqual([len(f.calls) for f in (fake1, fake2, fake3)], [1, 1, 0])
        self.assertEqual((first.failed, second.failed, third.skipped), (1, 1, 1))
        run = TalkDiaryRun.objects.get()
        self.assertEqual((run.attempts, run.ok, run.error_kind), (2, False, "timeout"))
        self.assertFalse(self.talk_diaries().exists())

    def test_format_retry_inside_one_attempt(self):
        self.chat()
        with self.assertLogs("diary.talk_diary", level="WARNING"):
            summary, fake = self.run_due(openai_reply("짧음"), openai_reply("짧음"))
        self.assertEqual((summary.failed, len(fake.calls)), (1, 2))
        self.assertEqual(TalkDiaryRun.objects.get().attempts, 1)
        self.assertEqual(summary.errors, {"invalid": 1})

    def test_quota_stops_for_the_day_with_one_log(self):
        for slot in "BC":
            self.chat(plant=self.new_plant(slot))
        self.chat()
        with self.assertLogs("diary.talk_diary", level="WARNING") as logs, self.assertLogs("advisor.llm", level="WARNING"):
            summary, fake = self.run_due(QUOTA)
        self.assertEqual((summary.stopped, summary.failed, len(fake.calls)), ("quota", 1, 1))
        self.assertEqual(sum("오늘은 멈춰요" in line for line in logs.output), 1)
        # 다음 실행: 부르지 않고 다시 로그도 남기지 않는다
        with self.assertNoLogs("diary.talk_diary", level="WARNING"):
            summary, fake = self.run_due(now=NOW + timedelta(minutes=10))
        self.assertEqual((summary.stopped, fake.calls), ("stopped", []))
        self.assertFalse(self.talk_diaries().exists())
        # 다음 날은 다시 한다
        self.talk("내일 말", "내일 답", at=NOW + timedelta(days=1) - timedelta(hours=1))
        summary, fake = self.run_due(now=NOW + timedelta(days=1))
        self.assertEqual((summary.made, len(fake.calls)), (1, 1))

    def test_auth_also_stops(self):
        self.chat()
        self.chat(plant=self.new_plant("B"))
        with self.assertLogs("diary.talk_diary", level="WARNING"), self.assertLogs("advisor.llm", level="WARNING"):
            summary, fake = self.run_due((401, b'{"error": {"code": "invalid_api_key"}}'))
        self.assertEqual((summary.stopped, len(fake.calls)), ("auth", 1))

    def test_global_limit_counts_manual_and_auto(self):
        b = self.new_plant("B")
        self.chat()
        self.chat(plant=b)
        with override_settings(TALK_DIARY_GLOBAL_DAILY_LIMIT=3):
            TalkDiaryUsage.objects.create(owner=self.other, date=timezone.localdate(NOW), count=2)
            summary, fake = self.run_due()
            self.assertEqual((summary.made, summary.stopped, len(fake.calls)), (1, "global_limit", 1))
            # 자동 1 + 수동 2 = 3 → 수동 버튼도 전체 한도
            with mock.patch.object(talk_diary.timezone, "now", return_value=NOW + timedelta(minutes=1)):
                result = talk_diary.write_talk_diary(self.user, b)
            self.assertEqual(result.status, talk_diary.GLOBAL_LIMIT)

    def test_auto_does_not_use_user_limit(self):
        for slot in "BCDE":
            self.chat(plant=self.new_plant(slot))
        self.chat()
        with override_settings(TALK_DIARY_DAILY_LIMIT=1):
            summary, _ = self.run_due()
            self.assertEqual(summary.made, 5)
            with mock.patch.object(llm, "_send", FakeSend(openai_reply(GOOD))):
                result = talk_diary.write_talk_diary(self.user, self.plant, now=NOW + timedelta(minutes=1))
            self.assertEqual(result.status, talk_diary.MADE)  # 버튼 1번은 그대로 남아 있다


class AutoOtherTests(AutoTestCase):
    def test_logs_have_no_text(self):
        self.chat(said="비밀-대화-말", reply="비밀-식물-답")
        with self.assertLogs("diary", level="INFO") as logs:
            talk_diary.logger.setLevel("INFO")
            try:
                self.run_due()
            finally:
                talk_diary.logger.setLevel("NOTSET")
        joined = "\n".join(logs.output)
        self.assertIn("made=1", joined)
        for secret in ("비밀-대화-말", "비밀-식물-답", GOOD, "토토", "비밀닉네임"):
            self.assertNotIn(secret, joined)

    def test_command_output_counts_only(self):
        self.chat(said="비밀-대화-말")
        out = io.StringIO()
        with mock.patch.object(llm, "_send", FakeSend(openai_reply(GOOD))), \
                mock.patch.object(talk_diary.timezone, "now", return_value=NOW):
            call_command("make_talk_diary", "--due", "--dry-run", stdout=out)
            self.assertFalse(TalkDiaryRun.objects.exists())
            self.assertFalse(self.talk_diaries().exists())
            call_command("make_talk_diary", "--due", stdout=out)
        text = out.getvalue()
        self.assertIn("만들 화분 1개", text)
        self.assertIn("대화 일기 만듦 1개, 실패 0개", text)
        for secret in ("비밀-대화-말", GOOD, "토토"):
            self.assertNotIn(secret, text)
        out = io.StringIO()
        with mock.patch.object(llm, "_send", FakeSend(QUOTA)), mock.patch.object(talk_diary.timezone, "now", return_value=NOW), \
                self.assertLogs("diary.talk_diary", level="WARNING"), self.assertLogs("advisor.llm", level="WARNING"):
            self.chat(plant=self.new_plant("B"))
            call_command("make_talk_diary", "--due", stdout=out)
        self.assertIn("사용량 한도라 오늘은 남은 화분을 건너뛰어요", out.getvalue())

    def test_plant_delete_removes_auto_diary_and_runs(self):
        self.chat()
        self.run_due()
        counts = delete_plant(self.plant)
        self.assertGreaterEqual(counts["diary"], 1)
        self.assertFalse(self.talk_diaries().exists())
        self.assertFalse(TalkDiaryRun.objects.exists())
        self.assertFalse(TalkMessage.objects.filter(owner=self.user).exists())

    def test_old_runs_cleaned(self):
        old = TalkDiaryRun.objects.create(plant=self.plant, date=timezone.localdate(NOW) - timedelta(days=31), attempts=1)
        recent = TalkDiaryRun.objects.create(plant=self.plant, date=timezone.localdate(NOW) - timedelta(days=5), attempts=1)
        self.run_due()
        self.assertFalse(TalkDiaryRun.objects.filter(pk=old.pk).exists())
        self.assertTrue(TalkDiaryRun.objects.filter(pk=recent.pk).exists())

    def test_scheduler_runs_command(self):
        compose = open("docker-compose.yml", encoding="utf-8").read()
        self.assertIn("python manage.py make_talk_diary --due;", compose)
