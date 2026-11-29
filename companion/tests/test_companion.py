"""LCD 화면용 방문·식물 일기 테스트. LLM은 전부 가짜(llm._send mock). 실제 호출은 config/test_runner가 막는다."""

import json
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from advisor import llm
from advisor.tests import FAKE_KEY, FakeSend, openai_reply
from alerts.models import AlertLog, UserSetting
from plants.devices import archive_device
from plants.models import Crop, DeviceChannel, Plant, SensorDevice, SensorReading

from companion import services
from companion.context import bright_minutes, build_day_context, render_day_context
from companion.models import DeviceDiary, DeviceVisit, DiaryRun
from companion.prompts import RETRY_NOTE, SYSTEM_PROMPT
from companion.services import InvalidDiary, parse_reply

User = get_user_model()
LLM_ON = dict(
    LLM_PROVIDER="openai", LLM_API_KEY=FAKE_KEY, LLM_MODEL="test-model", LLM_REASONING_EFFORT="low", LLM_MAX_OUTPUT_TOKENS=1000,
    DIARY_HOUR=21, DIARY_DAILY_CALL_LIMIT=4, DIARY_GLOBAL_DAILY_CALL_LIMIT=10, DIARY_MAX_OUTPUT_TOKENS=1500,
    ALERT_EMAIL_ASYNC=False, LIGHT_LUX_SINCE="2026-01-01T00:00:00",
)
DIARY_TEXT = "오늘은 흙이 조금 말랐어요. 그래도 햇빛을 많이 받았어요. 두 번이나 와 주셔서 반가웠어요."


def seoul(y, m, d, hh, mm=0):
    return timezone.make_aware(datetime(y, m, d, hh, mm))


NOW = seoul(2026, 11, 17, 21, 0)


def diary_json(diary=DIARY_TEXT, **overrides):
    data = {
        "diary": diary,
        "happy": ["와 주셔서 기뻐요", "햇빛이 좋아요", "오늘 기분 최고예요", "또 와 주세요"],
        "sad": ["목이 말라요", "조금 쓸쓸해요", "보고 싶어요", "물이 필요해요"],
        "angry": ["물 좀 주세요!", "왜 안 와요?", "흥, 토라졌어요", "나 여기 있어요"],
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


def reply(text=None):
    return openai_reply(text if text is not None else diary_json())


class Base(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        self.tomato = Crop.objects.get(slug="tomato")
        self.me = self.make_user("비밀닉네임", "secret@example.com")
        self.other = self.make_user("남의계정", "other@example.com")
        self.d = Plant.objects.create(owner=self.me, slot="D", name="토돌", crop=self.tomato, condition="방울토마토, 물+빛 줄임")
        self.a = Plant.objects.create(owner=self.me, slot="A", name="토토", crop=self.tomato)
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=self.me, last_seen=timezone.now())
        self.key = self.device.issue_key()
        DeviceChannel.objects.create(device=self.device, channel=4, plant=self.d)
        self.other_device = SensorDevice.objects.create(device_id="pi-02", owner=self.other, last_seen=timezone.now())
        self.other_key = self.other_device.issue_key()
        self.client.force_login(self.me)

    def make_user(self, name, email):
        user = User.objects.create_user(name, email=email, password="plant-pass-77")
        Profile.objects.create(user=user, crop=self.tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=user)
        return user

    def make_diary(self, device=None, date=None, plant=None, text="어제는 좋았어요. 물을 받았어요."):
        return DeviceDiary.objects.create(
            device=device or self.device, plant=plant or self.d, date=date or timezone.localdate(), diary=text,
            lines={"happy": ["좋아요"], "sad": ["슬퍼요"], "angry": ["흥"]},
        )


# ── 방문 API ──

class VisitApiTests(Base):
    def post(self, body, key=None, path="/api/visits"):
        headers = {} if key is False else {"HTTP_X_API_KEY": key or self.key}
        data = body if isinstance(body, str) else json.dumps(body)
        return Client().post(path, data=data, content_type="application/json", **headers)

    def body(self, *times, device_id="pi-01"):
        return {"device_id": device_id, "visits": [{"time": t} for t in times]}

    def recent(self, minutes):
        return timezone.localtime(timezone.now() - timedelta(minutes=minutes)).replace(tzinfo=None, microsecond=0).isoformat()

    def test_saves_and_upserts(self):
        t1, t2 = self.recent(30), self.recent(10)
        res = self.post(self.body(t1, t2))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"saved": 2, "skipped": []})
        res = self.post(self.body(t1, t1), path="/api/visits/")  # 다시 보내도 늘지 않음(같은 요청 안 중복도 한 번)
        self.assertEqual(res.json()["saved"], 1)
        self.assertEqual(DeviceVisit.objects.filter(device=self.device).count(), 2)

    def test_naive_time_is_seoul(self):
        self.post(self.body(self.recent(5)))
        visit = DeviceVisit.objects.get()
        self.assertEqual(timezone.localtime(visit.time).strftime("%Y-%m-%dT%H:%M:%S"), self.recent(5))

    def test_bad_rows_skipped_still_200(self):
        future = timezone.localtime(timezone.now() + timedelta(hours=2)).replace(tzinfo=None).isoformat()
        old = timezone.localtime(timezone.now() - timedelta(days=40)).replace(tzinfo=None).isoformat()
        res = self.post({"device_id": "pi-01", "visits": [{"time": "어제"}, {"time": future}, {"time": old}, "x", {"time": self.recent(1)}]})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["saved"], 1)
        self.assertEqual([s["index"] for s in res.json()["skipped"]], [0, 1, 2, 3])

    def test_auth(self):
        self.assertEqual(self.post(self.body(self.recent(1)), key=False).status_code, 401)
        self.assertEqual(self.post(self.body(self.recent(1)), key="wrong-key").status_code, 401)
        # 다른 기기의 키로 이 기기 방문을 쓸 수 없다
        self.assertEqual(self.post(self.body(self.recent(1)), key=self.other_key).status_code, 403)
        self.assertEqual(DeviceVisit.objects.count(), 0)
        archive_device(self.device)
        self.assertEqual(self.post(self.body(self.recent(1))).status_code, 401)

    def test_format_errors_400(self):
        self.assertEqual(self.post("{broken").status_code, 400)
        self.assertEqual(self.post({"device_id": "pi-01", "visits": "x"}).status_code, 400)
        self.assertEqual(self.post({"visits": []}).status_code, 400)
        self.assertEqual(self.post({"device_id": "pi-01", "visits": [{"time": self.recent(1)}] * 201}).status_code, 400)
        self.assertEqual(Client().get("/api/visits", HTTP_X_API_KEY=self.key).status_code, 405)

    def test_no_mail_or_alert(self):
        self.post(self.body(self.recent(1)))
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(AlertLog.objects.count(), 0)


# ── 최신 일기 API ──

class LatestDiaryApiTests(Base):
    def get(self, device_id="pi-01", key=None):
        headers = {} if key is False else {"HTTP_X_API_KEY": key or self.key}
        query = f"?device_id={device_id}" if device_id is not None else ""
        return Client().get("/api/diary/latest" + query, **headers)

    def test_404_when_none(self):
        res = self.get()
        self.assertEqual(res.status_code, 404)
        self.assertIn("error", res.json())

    def test_latest_shape(self):
        today = timezone.localdate()
        self.make_diary(date=today - timedelta(days=1), text="어제 일기예요. 좋았어요.")
        self.make_diary(date=today, text="오늘 일기예요. 좋았어요.")
        self.make_diary(device=self.other_device, plant=None, date=today + timedelta(days=1), text="남의 일기")
        res = self.get()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Cache-Control"].count("no-store"), 1)
        data = res.json()
        self.assertEqual(set(data), {"date", "created_at", "diary", "lines"})
        self.assertEqual(data["date"], today.isoformat())
        self.assertEqual(data["diary"], "오늘 일기예요. 좋았어요.")
        self.assertEqual(set(data["lines"]), {"happy", "sad", "angry"})
        self.assertTrue(all(len(v) >= 1 for v in data["lines"].values()))
        self.assertEqual(Client().get("/api/diary/latest/?device_id=pi-01", HTTP_X_API_KEY=self.key).status_code, 200)

    def test_auth_and_isolation(self):
        self.make_diary()
        self.assertEqual(self.get(key=False).status_code, 401)
        self.assertEqual(self.get(key="wrong").status_code, 401)
        self.assertEqual(self.get(key=self.other_key).status_code, 403)  # 다른 기기 일기는 볼 수 없다
        self.assertEqual(self.get(device_id="pi-02").status_code, 403)
        self.assertEqual(self.get(device_id=None).status_code, 400)
        self.assertEqual(self.get(key=self.other_key, device_id="pi-02").status_code, 404)  # 그 기기에는 일기가 없다


# ── 재료 ──

@override_settings(**LLM_ON)
class ContextTests(Base):
    def reading(self, at, moisture=40.0, light=None, temp=None, humidity=None, plant=None):
        return SensorReading.objects.create(plant=plant or self.d, measured_at=at, moisture=moisture, light=light, temp=temp, humidity=humidity)

    def test_summary_numbers(self):
        self.reading(seoul(2026, 11, 16, 23, 50), moisture=10)  # 어제 값은 빠진다
        self.reading(seoul(2026, 11, 17, 9, 0), moisture=35, light=9.0, temp=18, humidity=40)
        self.reading(seoul(2026, 11, 17, 9, 5), moisture=33, light=2.0, temp=24, humidity=60)
        self.reading(seoul(2026, 11, 17, 20, 50), moisture=31, light=0.1, temp=20, humidity=50)
        DeviceVisit.objects.create(device=self.device, time=seoul(2026, 11, 17, 9, 2))
        DeviceVisit.objects.create(device=self.device, time=seoul(2026, 11, 17, 18, 30))
        DeviceVisit.objects.create(device=self.other_device, time=seoul(2026, 11, 17, 19, 0))  # 다른 기기 방문은 안 셈
        self.make_diary(date=seoul(2026, 11, 16, 12).date(), text="어제는 목이 말랐어요.")
        ctx = build_day_context(self.device, self.d, NOW)
        text = render_day_context(ctx)
        self.assertIn("흙 촉촉함: 최저 31% / 최고 35% / 지금(마지막 값) 31%", text)
        self.assertIn("햇빛 기준 이상으로 밝았던 시간: 약 5분", text)  # 9:00~9:05만 8klux 이상
        self.assertIn("온도: 18~24°C", text)
        self.assertIn("공기 촉촉함(습도): 40~60%", text)
        self.assertIn("횟수: 2번 / 시각: 09:02, 18:30", text)
        self.assertIn("마지막 방문 후: 2시간 30분", text)
        self.assertIn("어제는 목이 말랐어요.", text)
        self.assertIn('이름: "토돌" / 설명: "방울토마토, 물+빛 줄임" / 작물: 토마토', text)
        for secret in ("비밀닉네임", "secret@example.com", "pi-01", self.key):
            self.assertNotIn(secret, text)

    def test_description_falls_back_to_crop(self):
        self.d.condition = ""
        self.d.save()
        text = render_day_context(build_day_context(self.device, self.d, NOW))
        self.assertIn('설명: "토마토"', text)

    @override_settings(LIGHT_LUX_SINCE=None)
    def test_light_unverified_has_no_number(self):
        self.reading(seoul(2026, 11, 17, 20, 30), light=9.0)
        text = render_day_context(build_day_context(self.device, self.d, NOW))
        self.assertIn("햇빛: 정보 없음", text)
        self.assertNotIn("밝았던 시간", text)

    def test_no_sensor_today_and_no_visits(self):
        text = render_day_context(build_day_context(self.device, self.d, NOW))
        self.assertIn("오늘 센서 값이 없어요", text)
        self.assertIn("횟수: 0번", text)
        self.assertIn("마지막 방문: 기록 없음", text)
        self.assertIn("[어제 일기]\n없음", text)

    def test_bright_minutes_gap_capped(self):
        t = seoul(2026, 11, 17, 9)
        self.assertEqual(bright_minutes([(t, 9.0), (t + timedelta(hours=2), 1.0)], 8), 10)
        self.assertEqual(bright_minutes([(t, 9.0)], 8), 1)
        self.assertEqual(bright_minutes([(t, None), (t, 1.0)], 8), 0)


# ── 검증 ──

class ParseTests(TestCase):
    def test_valid(self):
        diary, lines = parse_reply(diary_json())
        self.assertEqual(diary, DIARY_TEXT)
        self.assertEqual(len(lines["happy"]), 4)

    def test_code_fence_and_text_around(self):
        diary, _ = parse_reply("다음은 답이에요\n```json\n" + diary_json() + "\n```")
        self.assertEqual(diary, DIARY_TEXT)

    def test_missing_fields(self):
        for bad in ("그냥 글", "[]", json.dumps({"happy": [], "sad": [], "angry": []}), diary_json(sad="x")):
            with self.assertRaises(InvalidDiary):
                parse_reply(bad)
        with self.assertRaises(InvalidDiary) as cm:
            parse_reply(json.dumps({"diary": DIARY_TEXT, "happy": ["좋아요"], "sad": ["슬퍼요"]}))
        self.assertEqual(cm.exception.kind, "missing_angry")

    def test_long_dup_emoji_lines_removed_and_capped(self):
        long_line = "가" * 26
        _, lines = parse_reply(diary_json(happy=[long_line, "좋아요", "좋아요", "기뻐요 😀", "햇빛", "물", "또 와요"]))
        self.assertEqual(lines["happy"], ["좋아요", "햇빛", "물", "또 와요"])
        self.assertTrue(all(len(x) <= 25 for m in lines.values() for x in m))
        _, lines = parse_reply(diary_json(sad=["가" * 25]))
        self.assertEqual(lines["sad"], ["가" * 25])  # 25자는 통과

    def test_all_lines_removed_is_invalid(self):
        with self.assertRaises(InvalidDiary) as cm:
            parse_reply(diary_json(angry=["가" * 26, "벌레가 싫어요"]))
        self.assertEqual(cm.exception.kind, "empty_angry")

    def test_invented_and_sentence_count(self):
        with self.assertRaises(InvalidDiary) as cm:
            parse_reply(diary_json(diary="오늘 잎에 벌레가 생겼어요. 슬펐어요. 물을 받았어요."))
        self.assertEqual(cm.exception.kind, "invented")
        with self.assertRaises(InvalidDiary):
            parse_reply(diary_json(diary="한 문장뿐이에요."))
        with self.assertRaises(InvalidDiary):
            parse_reply(diary_json(diary="가. " * 400))


# ── 만들기 ──

@override_settings(**LLM_ON)
class GenerateTests(Base):
    def run_gen(self, *replies, now=NOW, **kwargs):
        fake = FakeSend(*(replies or [reply()]))
        with mock.patch.object(llm, "_send", fake):
            result = services.generate_diary(self.device, trigger=kwargs.pop("trigger", "manual"), now=now, **kwargs)
        return result, fake

    def test_success_stores_and_request_shape(self):
        with self.assertLogs("companion", level="INFO") as logs:
            result, fake = self.run_gen()
        self.assertEqual(result.status, services.MADE)
        diary = DeviceDiary.objects.get(device=self.device, date=NOW.date())
        self.assertEqual(diary.plant, self.d)
        self.assertEqual(diary.diary, DIARY_TEXT)
        self.assertEqual(len(fake.calls), 1)
        body = fake.calls[0]["body"]
        self.assertEqual(body["instructions"], SYSTEM_PROMPT)
        self.assertEqual(body["max_output_tokens"], 1500)
        self.assertIn("<data>", body["input"][0]["content"])
        run = DiaryRun.objects.get()
        self.assertTrue(run.ok)
        self.assertEqual(run.llm_calls, 1)
        joined = "\n".join(logs.output)
        for secret in (DIARY_TEXT, "와 주셔서 기뻐요", FAKE_KEY, "토돌"):
            self.assertNotIn(secret, joined)

    def test_invalid_then_valid_retries_once(self):
        result, fake = self.run_gen(reply("형식이 아니에요"), reply())
        self.assertEqual(result.status, services.MADE)
        self.assertEqual(len(fake.calls), 2)
        self.assertIn(RETRY_NOTE, fake.calls[1]["body"]["input"][0]["content"])

    def test_two_invalid_keeps_previous_and_no_alert(self):
        old = self.make_diary(date=NOW.date() - timedelta(days=1))
        with self.assertLogs("companion", level="WARNING"):
            result, fake = self.run_gen(reply("x"), reply("y"))
        self.assertEqual(result.status, services.FAILED)
        self.assertEqual(len(fake.calls), 2)  # 다시 묻는 건 한 번만
        self.assertEqual(list(DeviceDiary.objects.all()), [old])
        self.assertEqual(AlertLog.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(DiaryRun.objects.get().error_kind, "not_json")

    def test_llm_error_no_retry(self):
        with self.assertLogs("advisor", level="WARNING"), self.assertLogs("companion", level="WARNING"):
            result, fake = self.run_gen(llm.LLMError("timeout"))
        self.assertEqual(result.status, services.FAILED)
        self.assertEqual(result.error_kind, "timeout")
        self.assertEqual(len(fake.calls), 1)
        self.assertFalse(DeviceDiary.objects.exists())

    def test_disabled_no_call(self):
        with override_settings(LLM_API_KEY=""):
            result, fake = self.run_gen()
        self.assertEqual(result.status, services.DISABLED)
        self.assertEqual(fake.calls, [])

    def test_exists_and_force(self):
        self.make_diary(date=NOW.date())
        result, fake = self.run_gen()
        self.assertEqual(result.status, services.EXISTS)
        self.assertEqual(fake.calls, [])
        result, fake = self.run_gen(force=True)
        self.assertEqual(result.status, services.MADE)
        self.assertEqual(DeviceDiary.objects.get(date=NOW.date()).diary, DIARY_TEXT)

    @override_settings(DIARY_DAILY_CALL_LIMIT=2)
    def test_daily_limit_per_device(self):
        with self.assertLogs("companion", level="WARNING"):
            self.run_gen(reply("x"), reply("y"))
        result, fake = self.run_gen(force=True)
        self.assertEqual(result.status, services.LIMIT)
        self.assertEqual(fake.calls, [])
        # 다음 날은 다시
        result, _ = self.run_gen(now=NOW + timedelta(days=1))
        self.assertEqual(result.status, services.MADE)

    @override_settings(DIARY_GLOBAL_DAILY_CALL_LIMIT=1)
    def test_global_limit(self):
        DiaryRun.objects.create(device=self.other_device, date=NOW.date(), attempt=1, trigger="manual", llm_calls=1, finished_at=NOW)
        result, fake = self.run_gen()
        self.assertEqual(result.status, services.LIMIT)
        self.assertEqual(fake.calls, [])

    @override_settings(DIARY_DAILY_CALL_LIMIT=1)
    def test_limit_stops_retry(self):
        with self.assertLogs("companion", level="WARNING"):
            result, fake = self.run_gen(reply("x"), reply())
        self.assertEqual(result.status, services.FAILED)
        self.assertEqual(len(fake.calls), 1)

    def test_busy_and_unique_attempt(self):
        DiaryRun.objects.create(device=self.device, date=NOW.date(), attempt=1, trigger="schedule", started_at=NOW - timedelta(minutes=1))
        result, fake = self.run_gen()
        self.assertEqual(result.status, services.BUSY)
        self.assertEqual(fake.calls, [])
        with self.assertRaises(IntegrityError), transaction.atomic():
            DiaryRun.objects.create(device=self.device, date=NOW.date(), attempt=1, trigger="manual")

    def test_plant_choice(self):
        DeviceChannel.objects.create(device=self.device, channel=2, plant=self.a)
        self.assertEqual(services.diary_plant_for(self.device), self.a)  # 비어 있으면 가장 낮은 채널
        self.device.diary_plant = self.d
        self.device.save()
        self.assertEqual(services.diary_plant_for(self.device), self.d)
        DeviceChannel.objects.filter(plant=self.d).update(plant=None)  # 고른 화분이 연결에서 빠지면 낮은 채널
        self.assertEqual(services.diary_plant_for(self.device), self.a)
        DeviceChannel.objects.update(plant=None)
        result, fake = self.run_gen()
        self.assertEqual(result.status, services.NO_PLANT)
        self.assertEqual(fake.calls, [])
        self.assertFalse(DiaryRun.objects.exists())

    def test_run_due_schedule(self):
        fake = FakeSend(reply())
        with mock.patch.object(llm, "_send", fake):
            self.assertNotIn("pi-01", services.run_due(seoul(2026, 11, 17, 20, 50)))  # 21시 전에는 안 만듦
            self.assertEqual(services.run_due(NOW + timedelta(minutes=5))["pi-01"], services.MADE)
            self.assertEqual(services.run_due(NOW + timedelta(minutes=15))["pi-01"], services.EXISTS)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(DiaryRun.objects.get().trigger, "schedule")
        # pi-02(채널 연결 없음)는 만들지 않는다
        self.assertFalse(DeviceDiary.objects.filter(device=self.other_device).exists())

    def test_run_due_retries_next_tick_after_failure(self):
        fake = FakeSend(llm.LLMError("network"), reply())
        with mock.patch.object(llm, "_send", fake), self.assertLogs("companion", level="WARNING"), self.assertLogs("advisor", level="WARNING"):
            self.assertEqual(services.run_due(NOW)["pi-01"], services.FAILED)
            self.assertEqual(services.run_due(NOW + timedelta(minutes=10))["pi-01"], services.MADE)

    def test_cleanup_old_visits(self):
        DeviceVisit.objects.create(device=self.device, time=NOW - timedelta(days=31))
        DeviceVisit.objects.create(device=self.device, time=NOW - timedelta(days=29))
        result = services.run_due(seoul(2026, 11, 17, 10))
        self.assertEqual(result["cleaned_visits"], 1)
        self.assertEqual(DeviceVisit.objects.count(), 1)

    def test_command(self):
        out = StringIO()
        call_command("make_device_diary", "--device", "pi-01", "--dry-run", stdout=out)
        self.assertIn("[오늘 센서 요약", out.getvalue())
        self.assertFalse(DiaryRun.objects.exists())
        out = StringIO()
        with mock.patch.object(llm, "_send", FakeSend(reply())):
            call_command("make_device_diary", "--device", "pi-01", stdout=out)
        self.assertIn("오늘 일기를 만들었어요", out.getvalue())
        self.assertNotIn(DIARY_TEXT, out.getvalue())
        out = StringIO()
        call_command("make_device_diary", "--device", "pi-01", stdout=out)
        self.assertIn("이미 있어요", out.getvalue())
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("make_device_diary", "--device", "nope", stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("make_device_diary", stdout=StringIO())


# ── 웹: 내 기기 화면·다이어리·화분 삭제 ──

@override_settings(**LLM_ON)
class WebTests(Base):
    def test_device_page_section(self):
        self.make_diary()
        page = self.client.get(f"/devices/{self.device.pk}/")
        self.assertContains(page, "화면 속 식물 일기")
        self.assertContains(page, "오늘 일기 지금 만들기")
        self.assertContains(page, "어제는 좋았어요.")

    def test_choose_diary_plant(self):
        DeviceChannel.objects.create(device=self.device, channel=1, plant=self.a)
        res = self.client.post(f"/devices/{self.device.pk}/diary-plant/", {"plant": self.d.pk})
        self.assertEqual(res.status_code, 302)
        self.device.refresh_from_db()
        self.assertEqual(self.device.diary_plant, self.d)
        self.client.post(f"/devices/{self.device.pk}/diary-plant/", {"plant": ""})
        self.device.refresh_from_db()
        self.assertIsNone(self.device.diary_plant)

    def test_choose_rejects_unlinked_or_others(self):
        theirs = Plant.objects.create(owner=self.other, slot="A", crop=self.tomato)
        for pk in (self.a.pk, theirs.pk):  # 이 기기에 연결 안 된 화분, 남의 화분
            self.client.post(f"/devices/{self.device.pk}/diary-plant/", {"plant": pk})
            self.device.refresh_from_db()
            self.assertIsNone(self.device.diary_plant)
        self.assertEqual(self.client.post(f"/devices/{self.other_device.pk}/diary-plant/", {"plant": ""}).status_code, 404)

    def test_make_now_with_cooldown(self):
        fake = FakeSend(reply())
        with mock.patch.object(llm, "_send", fake):
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
            self.assertContains(res, "오늘 일기를 만들었어요")
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
            self.assertContains(res, "10분에 한 번만")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(DiaryRun.objects.get().trigger, "web")

    def test_make_now_failure_message_has_no_detail(self):
        with mock.patch.object(llm, "_send", FakeSend(llm.LLMError("auth", 401))), \
                self.assertLogs("companion", level="WARNING"), self.assertLogs("advisor", level="WARNING"):
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
        self.assertContains(res, "일기를 만들지 못했어요")
        self.assertNotContains(res, "auth")

    def test_make_now_quota_message(self):
        quota = (429, b'{"error": {"message": "BODY-SECRET", "code": "credit_balance_exhausted", "type": "insufficient_quota"}}')
        with mock.patch.object(llm, "_send", FakeSend(quota)), \
                self.assertLogs("companion", level="WARNING"), self.assertLogs("advisor", level="WARNING"):
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
        self.assertContains(res, "식물 일기의 이번 사용량이 모두 찼어요")
        self.assertNotContains(res, "BODY-SECRET")
        run = DiaryRun.objects.get()
        self.assertEqual((run.ok, run.error_kind, run.llm_calls), (False, "quota", 1))

    def test_make_now_permissions(self):
        self.assertEqual(self.client.post(f"/devices/{self.other_device.pk}/diary/").status_code, 404)
        self.assertEqual(self.client.get(f"/devices/{self.device.pk}/diary/").status_code, 405)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.me)
        self.assertEqual(client.post(f"/devices/{self.device.pk}/diary/").status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(f"/devices/{self.device.pk}/diary/").status_code, 302)
        self.assertFalse(DiaryRun.objects.exists())

    def test_diary_page_cards_separate(self):
        from diary.models import DiaryEntry

        DiaryEntry.objects.create(owner=self.me, plant=self.d, content="내가 쓴 일기")
        self.make_diary(text="식물이 쓴 문장이에요. 좋아요.")
        self.make_diary(device=self.other_device, plant=None, text="남의 식물 일기")
        page = self.client.get("/diary/")
        self.assertContains(page, "식물이 쓴 일기")
        self.assertContains(page, "식물이 쓴 문장이에요. 좋아요.")
        self.assertNotContains(page, "남의 식물 일기")
        self.assertEqual(len(page.context["entries"]), 1)  # 내 다이어리 목록에는 섞이지 않는다
        self.assertNotContains(self.client.get("/diary/?plant=A"), "식물이 쓴 문장이에요.")
        self.assertContains(self.client.get("/diary/?plant=D"), "식물이 쓴 문장이에요.")

    def test_plant_delete_removes_plant_diaries_keeps_visits(self):
        self.make_diary()
        DeviceVisit.objects.create(device=self.device, time=timezone.now())
        panel = self.client.get(f"/plants/{self.d.pk}/panel/")
        self.assertContains(panel, "식물이 쓴 일기 <b>1</b>개", html=False)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/plants/{self.d.pk}/delete/")
        self.assertFalse(DeviceDiary.objects.exists())
        self.assertEqual(DeviceVisit.objects.count(), 1)
        self.device.refresh_from_db()
        self.assertIsNone(self.device.diary_plant)


# ── 다이어리 화면의 "오늘 일기 지금 만들기" ──

@override_settings(**LLM_ON)
class DiaryPageButtonTests(Base):
    BUTTON = "오늘 일기 지금 만들기"
    NOTE = "10분에 한 번, 하루에 정해진 횟수까지 만들 수 있어요"

    def press(self, next_value=None, follow=False):
        data = {} if next_value is None else {"next": next_value}
        return self.client.post(f"/devices/{self.device.pk}/diary/", data, follow=follow)

    def test_owner_sees_button_even_without_diaries(self):
        page = self.client.get("/diary/")
        self.assertContains(page, "식물이 쓴 일기")
        self.assertContains(page, self.BUTTON)
        self.assertContains(page, self.NOTE)
        self.assertContains(page, "아직 식물이 쓴 일기가 없어요.")
        self.assertContains(page, f'action="/devices/{self.device.pk}/diary/"')
        self.assertContains(page, 'name="next" value="/diary/#plant-diary-title"')
        self.assertContains(page, "csrfmiddlewaretoken")
        self.assertNotContains(page, f"/devices/{self.other_device.pk}/diary/")  # 남의 기기 버튼은 없다

    def test_hidden_for_others_and_devices_without_plant(self):
        # 다른 사용자: 기기는 있지만 채널에 연결된 화분이 없다
        self.client.force_login(self.other)
        page = self.client.get("/diary/")
        self.assertNotContains(page, self.BUTTON)
        self.assertNotContains(page, f"/devices/{self.device.pk}/diary/")
        self.assertNotContains(page, "식물이 쓴 일기")
        self.assertEqual(self.client.post(f"/devices/{self.device.pk}/diary/").status_code, 404)
        # 내 기기라도 보관했거나 화분 연결이 없으면 숨김
        self.client.force_login(self.me)
        DeviceChannel.objects.update(plant=None)
        self.assertNotContains(self.client.get("/diary/"), self.BUTTON)
        DeviceChannel.objects.filter(device=self.device, channel=4).update(plant=self.d)
        archive_device(self.device)
        self.assertNotContains(self.client.get("/diary/"), self.BUTTON)

    def test_keeps_filter_in_next(self):
        page = self.client.get("/diary/?plant=D")
        self.assertContains(page, 'name="next" value="/diary/?plant=D#plant-diary-title"')

    def test_redirect_back_to_diary(self):
        with mock.patch.object(llm, "_send", FakeSend(reply())):
            res = self.press("/diary/?plant=D#plant-diary-title")
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res["Location"], "/diary/?plant=D#plant-diary-title")
        page = self.client.get("/diary/")
        self.assertContains(page, "오늘 일기를 만들었어요")
        self.assertContains(page, DIARY_TEXT)

    def test_unsafe_next_falls_back_to_device_page(self):
        device_page = f"/devices/{self.device.pk}/"
        for bad in ("https://evil.example/", "//evil.example/x", "javascript:alert(1)", "/\\evil.example", "", "diary/"):
            DiaryRun.objects.all().delete()  # 쿨다운 없이 매번 확인
            with mock.patch.object(llm, "_send", FakeSend(reply())):
                res = self.press(bad)
            self.assertEqual(res["Location"], device_page, bad)
        DiaryRun.objects.all().delete()
        with mock.patch.object(llm, "_send", FakeSend(reply())):
            res = self.press()  # 내 기기 화면 버튼(next 없음)은 그대로
        self.assertEqual(res["Location"], device_page)

    def test_cooldown_message_on_diary_page(self):
        fake = FakeSend(reply())
        with mock.patch.object(llm, "_send", fake):
            self.press("/diary/")
            res = self.press("/diary/", follow=True)
        self.assertEqual(res.redirect_chain[-1][0], "/diary/")
        self.assertContains(res, "10분에 한 번만 만들 수 있어요")
        self.assertEqual(len(fake.calls), 1)

    @override_settings(DIARY_DAILY_CALL_LIMIT=1)
    def test_limit_message_on_diary_page(self):
        DiaryRun.objects.create(device=self.device, date=timezone.localdate(), attempt=1, trigger="schedule", llm_calls=1,
                                started_at=timezone.now() - timedelta(hours=1), finished_at=timezone.now() - timedelta(hours=1))
        fake = FakeSend(reply())
        with mock.patch.object(llm, "_send", fake):
            res = self.press("/diary/", follow=True)
        self.assertEqual(res.redirect_chain[-1][0], "/diary/")
        self.assertContains(res, "오늘 만들 수 있는 횟수를 다 썼어요")
        self.assertEqual(fake.calls, [])

    def test_layout_right_column_grouped(self):
        self.make_diary()
        html = self.client.get("/diary/").content.decode()
        side = html.index('class="diary-side"')
        self.assertLess(side, html.index('id="diary-list-title"'))
        self.assertLess(html.index('id="diary-list-title"'), html.index('id="plant-diary-title"'))
