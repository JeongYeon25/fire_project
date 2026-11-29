"""식물이 쓴 일기(화분 기준, 센서 기록 + 그날 대화)·LCD 방문·일기 API 테스트. LLM은 전부 가짜(llm._send mock).
실제 호출은 config/test_runner가 막는다."""

import json
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from advisor import llm
from advisor.models import TalkMessage
from advisor.tests import FAKE_KEY, FakeSend, openai_reply
from alerts.models import AlertLog, UserSetting
from plants.devices import archive_device
from plants.models import Crop, DeviceChannel, Plant, SensorDevice, SensorReading

from companion import services
from companion.context import bright_minutes, build_day_context, render_day_context
from companion.models import DeviceDiary, DeviceVisit, PlantDiary, PlantDiaryRun
from companion.prompts import RETRY_NOTE, SYSTEM_PROMPT
from companion.services import InvalidDiary, parse_reply

User = get_user_model()
LLM_ON = dict(
    LLM_PROVIDER="openai", LLM_API_KEY=FAKE_KEY, LLM_MODEL="test-model", LLM_REASONING_EFFORT="low", LLM_MAX_OUTPUT_TOKENS=1000,
    DIARY_HOUR=21, DIARY_MAX_OUTPUT_TOKENS=1500, TALK_DIARY_PAIRS=20,
    PLANT_DIARY_USER_DAILY_LIMIT=3, PLANT_DIARY_PLANT_DAILY_CALL_LIMIT=4, PLANT_DIARY_GLOBAL_DAILY_CALL_LIMIT=60,
    PLANT_DIARY_AUTO_MAX_ATTEMPTS=2, PLANT_DIARY_AUTO_PER_RUN=10,
    ALERT_EMAIL_ASYNC=False, LIGHT_LUX_SINCE="2026-01-01T00:00:00",
)
DIARY_TEXT = "오늘은 흙이 조금 말랐어요. 그래도 햇빛을 많이 받았어요. 두 번이나 와 주셔서 반가웠어요."
LINES = {"happy": ["좋아요"], "sad": ["슬퍼요"], "angry": ["흥"]}
QUOTA = (429, b'{"error": {"message": "BODY-SECRET", "code": "credit_balance_exhausted", "type": "insufficient_quota"}}')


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
        self._minute = 0

    def make_user(self, name, email):
        user = User.objects.create_user(name, email=email, password="plant-pass-77")
        Profile.objects.create(user=user, crop=self.tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=user)
        return user

    def make_diary(self, plant=None, date=None, text="어제는 좋았어요. 물을 받았어요.", lines=None, **extra):
        return PlantDiary.objects.create(
            plant=plant or self.d, date=date or timezone.localdate(), diary=text,
            lines=LINES if lines is None else lines, **extra,
        )

    def old_device_diary(self, device=None, date=None, plant=None, text="예전 기기 일기예요. 좋았어요."):
        return DeviceDiary.objects.create(device=device or self.device, plant=plant, date=date or timezone.localdate(), diary=text, lines=LINES)

    def talk(self, plant=None, said="오늘 기분 어때?", answer="목이 조금 말라요~", at=None, error=False):
        plant = plant or self.d
        self._minute += 2
        at = at or (NOW - timedelta(hours=3) + timedelta(minutes=self._minute))
        TalkMessage.objects.create(owner=plant.owner, plant=plant, role=TalkMessage.USER, content=said, created_at=at)
        TalkMessage.objects.create(owner=plant.owner, plant=plant, role=TalkMessage.PLANT, content=answer, is_error=error,
                                   created_at=at + timedelta(seconds=1))

    def reading(self, at, moisture=40.0, light=None, temp=None, humidity=None, plant=None):
        return SensorReading.objects.create(plant=plant or self.d, measured_at=at, moisture=moisture, light=light, temp=temp, humidity=humidity)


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



# ── 최신 일기 API (파이 LCD, 응답 모양은 그대로) ──

class LatestDiaryApiTests(Base):
    def get(self, device_id="pi-01", key=None):
        headers = {} if key is False else {"HTTP_X_API_KEY": key or self.key}
        query = f"?device_id={device_id}" if device_id is not None else ""
        return Client().get("/api/diary/latest" + query, **headers)

    def test_404_when_none(self):
        res = self.get()
        self.assertEqual(res.status_code, 404)
        self.assertIn("error", res.json())

    def test_latest_shape_from_diary_plant(self):
        today = timezone.localdate()
        self.make_diary(date=today - timedelta(days=1), text="어제 일기예요. 좋았어요.")
        self.make_diary(date=today, text="오늘 일기예요. 좋았어요.")
        self.make_diary(plant=self.a, date=today + timedelta(days=1), text="다른 화분 일기")  # 기기에 연결 안 된 화분
        res = self.get()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Cache-Control"].count("no-store"), 1)
        data = res.json()
        self.assertEqual(set(data), {"date", "created_at", "diary", "lines"})
        self.assertEqual(data["date"], today.isoformat())
        self.assertEqual(data["diary"], "오늘 일기예요. 좋았어요.")
        self.assertEqual(data["lines"], {"happy": ["좋아요"], "sad": ["슬퍼요"], "angry": ["흥"]})
        self.assertEqual(Client().get("/api/diary/latest/?device_id=pi-01", HTTP_X_API_KEY=self.key).status_code, 200)

    def test_rows_without_lines_skipped(self):
        today = timezone.localdate()
        self.make_diary(date=today - timedelta(days=2), text="기분 문장이 있는 일기예요. 좋았어요.")
        self.make_diary(date=today, text="복사한 대화 일기", lines={}, origin=PlantDiary.ORIGIN_TALK, used_talk=True)
        self.make_diary(date=today - timedelta(days=1), text="한 기분이 비었어요", lines={"happy": ["a"], "sad": [], "angry": ["b"]})
        self.assertEqual(self.get().json()["diary"], "기분 문장이 있는 일기예요. 좋았어요.")

    def test_falls_back_to_old_device_diary(self):
        self.old_device_diary(plant=self.d, text="예전 기기 일기예요. 좋았어요.")
        self.assertEqual(self.get().json()["diary"], "예전 기기 일기예요. 좋았어요.")
        self.make_diary(text="새 식물 일기예요. 좋았어요.")
        self.assertEqual(self.get().json()["diary"], "새 식물 일기예요. 좋았어요.")
        DeviceChannel.objects.update(plant=None)  # 연결된 화분이 없으면 예전 기기 일기만
        self.assertEqual(self.get().json()["diary"], "예전 기기 일기예요. 좋았어요.")

    def test_follows_chosen_plant(self):
        DeviceChannel.objects.create(device=self.device, channel=1, plant=self.a)
        self.make_diary(plant=self.a, text="토토 일기예요. 좋았어요.")
        self.make_diary(plant=self.d, text="토돌 일기예요. 좋았어요.")
        self.assertEqual(self.get().json()["diary"], "토토 일기예요. 좋았어요.")  # 비어 있으면 가장 낮은 채널
        self.device.diary_plant = self.d
        self.device.save()
        self.assertEqual(self.get().json()["diary"], "토돌 일기예요. 좋았어요.")

    def test_auth_and_isolation(self):
        self.make_diary()
        self.assertEqual(self.get(key=False).status_code, 401)
        self.assertEqual(self.get(key="wrong").status_code, 401)
        self.assertEqual(self.get(key=self.other_key).status_code, 403)
        self.assertEqual(self.get(device_id="pi-02").status_code, 403)
        self.assertEqual(self.get(device_id=None).status_code, 400)
        self.assertEqual(self.get(key=self.other_key, device_id="pi-02").status_code, 404)


# ── 재료 ──

@override_settings(**LLM_ON)
class ContextTests(Base):
    def test_summary_numbers_visits_and_talk(self):
        self.reading(seoul(2026, 11, 16, 23, 50), moisture=10)  # 어제 값은 빠진다
        self.reading(seoul(2026, 11, 17, 9, 0), moisture=35, light=9.0, temp=18, humidity=40)
        self.reading(seoul(2026, 11, 17, 9, 5), moisture=33, light=2.0, temp=24, humidity=60)
        self.reading(seoul(2026, 11, 17, 20, 50), moisture=31, light=0.1, temp=20, humidity=50)
        DeviceVisit.objects.create(device=self.device, time=seoul(2026, 11, 17, 9, 2))
        DeviceVisit.objects.create(device=self.device, time=seoul(2026, 11, 17, 18, 30))
        DeviceVisit.objects.create(device=self.other_device, time=seoul(2026, 11, 17, 19, 0))  # 다른 기기 방문은 안 셈
        self.make_diary(date=seoul(2026, 11, 16, 12).date(), text="어제는 목이 말랐어요.")
        ctx = build_day_context(self.d, NOW, device=self.device, pairs=[("오늘 기분 <어때>?", "좋아요~")])
        text = render_day_context(ctx)
        self.assertIn("흙 촉촉함: 최저 31% / 최고 35% / 지금(마지막 값) 31%", text)
        self.assertIn("햇빛 기준 이상으로 밝았던 시간: 약 5분", text)
        self.assertIn("온도: 18~24°C", text)
        self.assertIn("공기 촉촉함(습도): 40~60%", text)
        self.assertIn("횟수: 2번 / 시각: 09:02, 18:30", text)
        self.assertIn("마지막 방문 후: 2시간 30분", text)
        self.assertIn("어제는 목이 말랐어요.", text)
        self.assertIn('이름: "토돌" / 설명: "방울토마토, 물+빛 줄임" / 작물: 토마토', text)
        self.assertIn("<말>오늘 기분 ＜어때＞?</말>\n식물: 좋아요~", text)
        for secret in ("비밀닉네임", "secret@example.com", "pi-01", self.key):
            self.assertNotIn(secret, text)

    def test_no_device_no_visit_block_no_talk(self):
        text = render_day_context(build_day_context(self.a, NOW))
        self.assertNotIn("[오늘 방문", text)
        self.assertIn("센서 연결 전이라 이 화분의 센서 값이 없어요", text)
        self.assertIn("센서 연결 전이라 물·빛 상태를 판정하지 않음", text)
        self.assertIn("[오늘 식물과 나눈 대화", text)
        self.assertIn("[어제 일기]\n없음", text)

    def test_offline_plant(self):
        self.reading(NOW - timedelta(hours=3), moisture=20)
        text = render_day_context(build_day_context(self.d, NOW, device=self.device))
        self.assertIn("마지막 센서 값이 3시간 전이라 지금 상태가 아님", text)

    def test_description_falls_back_to_crop(self):
        self.d.condition = ""
        self.d.save()
        self.assertIn('설명: "토마토"', render_day_context(build_day_context(self.d, NOW)))

    @override_settings(LIGHT_LUX_SINCE=None)
    def test_light_unverified_has_no_number(self):
        self.reading(seoul(2026, 11, 17, 20, 30), light=9.0)
        text = render_day_context(build_day_context(self.d, NOW, device=self.device))
        self.assertIn("햇빛: 정보 없음", text)
        self.assertNotIn("밝았던 시간", text)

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
        _, lines = parse_reply(diary_json(happy=["가" * 26, "좋아요", "좋아요", "기뻐요 😀", "햇빛", "물", "또 와요"]))
        self.assertEqual(lines["happy"], ["좋아요", "햇빛", "물", "또 와요"])
        _, lines = parse_reply(diary_json(sad=["가" * 25]))
        self.assertEqual(lines["sad"], ["가" * 25])

    def test_all_lines_removed_is_invalid(self):
        with self.assertRaises(InvalidDiary) as cm:
            parse_reply(diary_json(angry=["가" * 26, "벌레가 싫어요"]))
        self.assertEqual(cm.exception.kind, "empty_angry")

    def test_invented_sentence_dropped(self):
        diary, _ = parse_reply(diary_json(diary="오늘 잎에 벌레가 생겼어요. 슬펐어요. 물을 받았어요."))
        self.assertEqual(diary, "슬펐어요. 물을 받았어요.")
        with self.assertRaises(InvalidDiary) as cm:
            parse_reply(diary_json(diary="벌레가 생겼어요. 비료를 받았어요. 좋았어요."))
        self.assertEqual(cm.exception.kind, "invented")

    def test_invented_word_allowed_when_in_talk(self):
        talk = "잎에 벌레가 있는 것 같아 걱정돼 벌레 괜찮아?"
        diary, lines = parse_reply(diary_json(diary="주인님이 벌레 이야기를 했어요. 저는 괜찮아요. 걱정해 줘서 고마웠어요.",
                                              sad=["벌레가 무서워요"]), talk)
        self.assertIn("벌레 이야기", diary)
        self.assertEqual(lines["sad"], ["벌레가 무서워요"])

    def test_sentence_count(self):
        with self.assertRaises(InvalidDiary):
            parse_reply(diary_json(diary="한 문장뿐이에요."))
        with self.assertRaises(InvalidDiary):
            parse_reply(diary_json(diary="가. " * 400))


# ── 만들기 ──

@override_settings(**LLM_ON)
class GenerateTests(Base):
    def gen(self, *replies, plant=None, trigger="manual", now=NOW, **kwargs):
        fake = FakeSend(*(replies or [reply()]))
        with mock.patch.object(llm, "_send", fake):
            result = services.generate_plant_diary(plant or self.d, trigger=trigger, now=now, **kwargs)
        return result, fake

    def test_success_stores_and_request_shape(self):
        self.reading(NOW - timedelta(minutes=5), moisture=33)
        self.talk(said="비밀-말", answer="비밀-답")
        with self.assertLogs("companion", level="INFO") as logs:
            result, fake = self.gen()
        self.assertEqual(result.status, services.MADE)
        diary = PlantDiary.objects.get(plant=self.d, date=NOW.date())
        self.assertEqual((diary.diary, diary.used_sensor, diary.used_talk, diary.origin), (DIARY_TEXT, True, True, ""))
        self.assertEqual(len(diary.lines["happy"]), 4)
        body = fake.calls[0]["body"]
        self.assertEqual(body["instructions"], SYSTEM_PROMPT)
        self.assertEqual(body["max_output_tokens"], 1500)
        material = body["input"][0]["content"]
        self.assertIn("<data>", material)
        self.assertIn("<말>비밀-말</말>", material)
        self.assertIn("[오늘 방문", material)  # 기기에 연결된 화분
        run = PlantDiaryRun.objects.get()
        self.assertEqual((run.ok, run.llm_calls, run.trigger, run.plant), (True, 1, "manual", self.d))
        joined = "\n".join(logs.output)
        for secret in (DIARY_TEXT, "와 주셔서 기뻐요", FAKE_KEY, "토돌", "비밀-말", "비밀-답"):
            self.assertNotIn(secret, joined)

    def test_plant_without_device_uses_talk_only(self):
        self.talk(plant=self.a)
        result, fake = self.gen(plant=self.a)
        self.assertEqual(result.status, services.MADE)
        material = fake.calls[0]["body"]["input"][0]["content"]
        self.assertNotIn("[오늘 방문", material)
        self.assertIn("센서 연결 전", material)
        diary = PlantDiary.objects.get(plant=self.a)
        self.assertEqual((diary.used_talk, diary.used_sensor), (True, False))

    def test_no_material_for_non_lcd_plant(self):
        self.talk(plant=self.a, error=True)  # 오류 안내뿐
        result, fake = self.gen(plant=self.a)
        self.assertEqual((result.status, fake.calls), (services.NO_MATERIAL, []))
        self.assertFalse(PlantDiaryRun.objects.exists())

    def test_lcd_plant_written_even_without_values(self):
        result, fake = self.gen()  # 기기가 고른 화분은 LCD에 매일 일기가 필요하다
        self.assertEqual(result.status, services.MADE)
        self.assertIn("센서 연결 전이라 이 화분의 센서 값이 없어요", fake.calls[0]["body"]["input"][0]["content"])

    def test_invalid_then_valid_retries_once(self):
        result, fake = self.gen(reply("형식이 아니에요"), reply())
        self.assertEqual(result.status, services.MADE)
        self.assertEqual(len(fake.calls), 2)
        self.assertIn(RETRY_NOTE, fake.calls[1]["body"]["input"][0]["content"])
        self.assertEqual(PlantDiaryRun.objects.get().llm_calls, 2)

    def test_two_invalid_keeps_previous_and_no_alert(self):
        old = self.make_diary(date=NOW.date() - timedelta(days=1))
        with self.assertLogs("companion", level="WARNING"):
            result, fake = self.gen(reply("x"), reply("y"))
        self.assertEqual(result.status, services.FAILED)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(list(PlantDiary.objects.all()), [old])
        self.assertEqual((AlertLog.objects.count(), len(mail.outbox)), (0, 0))
        self.assertEqual(PlantDiaryRun.objects.get().error_kind, "not_json")

    def test_llm_error_no_retry(self):
        with self.assertLogs("advisor", level="WARNING"), self.assertLogs("companion", level="WARNING"):
            result, fake = self.gen(llm.LLMError("timeout"))
        self.assertEqual((result.status, result.error_kind, len(fake.calls)), (services.FAILED, "timeout", 1))
        self.assertFalse(PlantDiary.objects.exists())

    def test_disabled_no_call(self):
        with override_settings(LLM_API_KEY=""):
            result, fake = self.gen()
        self.assertEqual((result.status, fake.calls), (services.DISABLED, []))

    def test_exists_and_force(self):
        self.make_diary(date=NOW.date())
        result, fake = self.gen()
        self.assertEqual((result.status, fake.calls), (services.EXISTS, []))
        result, _ = self.gen(force=True)
        self.assertEqual((result.status, result.replaced), (services.MADE, True))
        self.assertEqual(PlantDiary.objects.get(date=NOW.date()).diary, DIARY_TEXT)

    @override_settings(PLANT_DIARY_PLANT_DAILY_CALL_LIMIT=2)
    def test_daily_call_limit_per_plant(self):
        with self.assertLogs("companion", level="WARNING"):
            self.gen(reply("x"), reply("y"))
        result, fake = self.gen(force=True)
        self.assertEqual((result.status, fake.calls), (services.LIMIT, []))
        result, _ = self.gen(now=NOW + timedelta(days=1))
        self.assertEqual(result.status, services.MADE)

    @override_settings(PLANT_DIARY_GLOBAL_DAILY_CALL_LIMIT=1)
    def test_global_limit(self):
        PlantDiaryRun.objects.create(plant=self.a, date=NOW.date(), trigger="schedule", llm_calls=1, finished_at=NOW)
        result, fake = self.gen()
        self.assertEqual((result.status, fake.calls), (services.GLOBAL_LIMIT, []))

    @override_settings(PLANT_DIARY_PLANT_DAILY_CALL_LIMIT=1)
    def test_limit_stops_retry(self):
        with self.assertLogs("companion", level="WARNING"):
            result, fake = self.gen(reply("x"), reply())
        self.assertEqual((result.status, len(fake.calls)), (services.FAILED, 1))

    def test_busy(self):
        PlantDiaryRun.objects.create(plant=self.d, date=NOW.date(), trigger="schedule", started_at=NOW - timedelta(minutes=1))
        result, fake = self.gen()
        self.assertEqual((result.status, fake.calls), (services.BUSY, []))

    def test_plant_choice_and_no_plant(self):
        DeviceChannel.objects.create(device=self.device, channel=2, plant=self.a)
        self.assertEqual(services.diary_plant_for(self.device), self.a)
        self.device.diary_plant = self.d
        self.device.save()
        self.assertEqual(services.diary_plant_for(self.device), self.d)
        DeviceChannel.objects.filter(plant=self.d).update(plant=None)
        self.assertEqual(services.diary_plant_for(self.device), self.a)
        DeviceChannel.objects.update(plant=None)
        with mock.patch.object(llm, "_send", FakeSend(reply())) as fake:
            result = services.generate_for_device(self.device, trigger="manual", now=NOW)
        self.assertEqual(result.status, services.NO_PLANT)
        self.assertFalse(PlantDiaryRun.objects.exists())

    def test_command_device(self):
        out = StringIO()
        call_command("make_device_diary", "--device", "pi-01", "--dry-run", stdout=out)
        self.assertIn("[오늘 센서 요약", out.getvalue())
        self.assertFalse(PlantDiaryRun.objects.exists())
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
        with self.assertRaises(CommandError):
            call_command("make_plant_diary", stdout=StringIO())


# ── 21시 자동 ──

@override_settings(**LLM_ON)
class DueTests(Base):
    def due(self, *replies, now=NOW, dry_run=False):
        fake = FakeSend(*(replies or [reply()]))
        with mock.patch.object(llm, "_send", fake):
            summary = services.run_due(now, dry_run=dry_run)
        return summary, fake

    def test_lcd_plant_and_talk_plants_once_each(self):
        b = Plant.objects.create(owner=self.me, slot="B", crop=self.tomato)
        theirs = Plant.objects.create(owner=self.other, slot="A", crop=self.tomato)
        self.talk(plant=self.a)
        self.talk(plant=theirs)
        self.talk(plant=b, error=True)  # 오류 안내뿐 → 대상 아님
        summary, fake = self.due()
        self.assertEqual((summary.made, summary.failed, len(fake.calls)), (3, 0, 3))
        self.assertEqual(set(PlantDiary.objects.values_list("plant_id", flat=True)), {self.d.pk, self.a.pk, theirs.pk})
        self.assertEqual(set(PlantDiaryRun.objects.values_list("trigger", "owner")), {("schedule", None)})

    def test_before_hour_and_disabled(self):
        self.talk(plant=self.a)
        summary, fake = self.due(now=seoul(2026, 11, 17, 20, 50))
        self.assertEqual((summary.stopped, fake.calls), ("early", []))
        with override_settings(LLM_API_KEY=""):
            summary, fake = self.due()
        self.assertEqual((summary.stopped, fake.calls), ("disabled", []))

    def test_old_and_new_command_names_make_one_diary_per_plant(self):
        self.talk(plant=self.a)
        fake = FakeSend(reply())
        out = StringIO()
        with mock.patch.object(llm, "_send", fake), mock.patch.object(services.timezone, "now", return_value=NOW):
            call_command("make_device_diary", "--due", stdout=out)
            call_command("make_talk_diary", "--due", stdout=out)
            call_command("make_plant_diary", "--due", stdout=out)
        self.assertEqual(len(fake.calls), 2)  # 토돌(기기 화분) + 토토(대화) 한 번씩
        self.assertEqual(PlantDiary.objects.count(), 2)
        self.assertIn("식물 일기 만듦 2개, 실패 0개", out.getvalue())
        for secret in (DIARY_TEXT, "토토", "토돌", "오늘 기분 어때?"):
            self.assertNotIn(secret, out.getvalue())

    def test_does_not_overwrite_button_diary_and_uses_no_presses(self):
        self.make_diary(date=NOW.date(), text="버튼으로 쓴 일기예요. 좋았어요.")
        summary, fake = self.due()
        self.assertEqual((summary.made, summary.skipped, fake.calls), (0, 1, []))
        self.assertEqual(PlantDiary.objects.get().diary, "버튼으로 쓴 일기예요. 좋았어요.")
        self.talk(plant=self.a)
        self.due(now=NOW + timedelta(minutes=10))
        self.assertEqual(services.presses_today(self.me, NOW.date()), 0)

    def test_failures_retried_at_most_twice(self):
        with self.assertLogs("companion", level="WARNING"), self.assertLogs("advisor", level="WARNING"):
            first, f1 = self.due(llm.LLMError("timeout"))
            second, f2 = self.due(llm.LLMError("timeout"), now=NOW + timedelta(minutes=10))
        third, f3 = self.due(now=NOW + timedelta(minutes=20))
        self.assertEqual([len(f.calls) for f in (f1, f2, f3)], [1, 1, 0])
        self.assertEqual((first.failed, second.failed, third.skipped), (1, 1, 1))
        self.assertFalse(PlantDiary.objects.exists())

    def test_quota_stops_for_the_day_with_one_log(self):
        self.talk(plant=self.a)
        with self.assertLogs("companion", level="WARNING") as logs, self.assertLogs("advisor", level="WARNING"):
            summary, fake = self.due(QUOTA)
        self.assertEqual((summary.stopped, summary.failed, len(fake.calls)), ("quota", 1, 1))
        self.assertEqual(sum("오늘은 멈춰요" in line for line in logs.output), 1)
        with self.assertNoLogs("companion", level="WARNING"):
            summary, fake = self.due(now=NOW + timedelta(minutes=10))
        self.assertEqual((summary.stopped, fake.calls), ("stopped", []))
        summary, fake = self.due(now=NOW + timedelta(days=1))  # 다음 날은 다시
        self.assertEqual(summary.made, 1)

    def test_per_run_cap(self):
        for slot in "BCE":
            self.talk(plant=Plant.objects.create(owner=self.me, slot=slot, crop=self.tomato))
        with override_settings(PLANT_DIARY_AUTO_PER_RUN=2):
            s1, f1 = self.due()
            s2, f2 = self.due(now=NOW + timedelta(minutes=10))
            s3, f3 = self.due(now=NOW + timedelta(minutes=20))
        self.assertEqual([len(f.calls) for f in (f1, f2, f3)], [2, 2, 0])
        self.assertEqual(PlantDiary.objects.count(), 4)

    @override_settings(PLANT_DIARY_GLOBAL_DAILY_CALL_LIMIT=2)
    def test_global_limit_shared_with_buttons(self):
        self.talk(plant=self.a)
        b = Plant.objects.create(owner=self.me, slot="B", crop=self.tomato)
        self.talk(plant=b)
        PlantDiaryRun.objects.create(plant=b, owner=self.me, date=NOW.date(), trigger="web", llm_calls=1,
                                     started_at=NOW - timedelta(hours=2), finished_at=NOW - timedelta(hours=2))
        summary, fake = self.due()
        self.assertEqual((summary.made, summary.stopped, len(fake.calls)), (1, "global_limit", 1))

    def test_dry_run_counts_only(self):
        self.talk(plant=self.a)
        out = StringIO()
        with mock.patch.object(services.timezone, "now", return_value=NOW):
            call_command("make_plant_diary", "--due", "--dry-run", stdout=out)
        self.assertIn("만들 화분 2개", out.getvalue())
        self.assertFalse(PlantDiaryRun.objects.exists())
        self.assertFalse(PlantDiary.objects.exists())

    def test_cleanup(self):
        DeviceVisit.objects.create(device=self.device, time=NOW - timedelta(days=31))
        DeviceVisit.objects.create(device=self.device, time=NOW - timedelta(days=29))
        PlantDiaryRun.objects.create(plant=self.d, date=NOW.date() - timedelta(days=31), trigger="schedule")
        recent = PlantDiaryRun.objects.create(plant=self.d, date=NOW.date() - timedelta(days=3), trigger="schedule")
        summary = services.run_due(seoul(2026, 11, 17, 10))
        self.assertEqual(summary.cleaned_visits, 1)
        self.assertEqual(list(PlantDiaryRun.objects.all()), [recent])

    def test_scheduler_runs_new_command(self):
        compose = open("docker-compose.yml", encoding="utf-8").read()
        self.assertIn("python manage.py make_plant_diary --due;", compose)
        self.assertNotIn("make_talk_diary", compose)
        self.assertNotIn("make_device_diary", compose)


# ── 웹: 내 기기 화면·다이어리·버튼·화분 삭제 ──

@override_settings(**LLM_ON)
class WebTests(Base):
    def talk_now(self, plant):
        self.talk(plant=plant, at=timezone.now() - timedelta(seconds=30))

    def test_device_page_section(self):
        self.make_diary()
        page = self.client.get(f"/devices/{self.device.pk}/")
        self.assertContains(page, "화면 속 식물 일기")
        self.assertContains(page, "오늘 일기 지금 만들기")
        self.assertContains(page, "어제는 좋았어요.")

    def test_choose_diary_plant(self):
        DeviceChannel.objects.create(device=self.device, channel=1, plant=self.a)
        self.client.post(f"/devices/{self.device.pk}/diary-plant/", {"plant": self.d.pk})
        self.device.refresh_from_db()
        self.assertEqual(self.device.diary_plant, self.d)
        self.client.post(f"/devices/{self.device.pk}/diary-plant/", {"plant": ""})
        self.device.refresh_from_db()
        self.assertIsNone(self.device.diary_plant)

    def test_choose_rejects_unlinked_or_others(self):
        theirs = Plant.objects.create(owner=self.other, slot="A", crop=self.tomato)
        for pk in (self.a.pk, theirs.pk):
            self.client.post(f"/devices/{self.device.pk}/diary-plant/", {"plant": pk})
            self.device.refresh_from_db()
            self.assertIsNone(self.device.diary_plant)
        self.assertEqual(self.client.post(f"/devices/{self.other_device.pk}/diary-plant/", {"plant": ""}).status_code, 404)

    def test_device_make_now_with_cooldown(self):
        fake = FakeSend(reply())
        with mock.patch.object(llm, "_send", fake):
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
            self.assertContains(res, "오늘 일기를 만들었어요")
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
            self.assertContains(res, "10분에 한 번만")
        self.assertEqual(len(fake.calls), 1)
        run = PlantDiaryRun.objects.get()
        self.assertEqual((run.trigger, run.owner, run.plant), ("web", self.me, self.d))
        self.assertTrue(PlantDiary.objects.filter(plant=self.d).exists())

    def test_device_make_now_failure_and_quota(self):
        with mock.patch.object(llm, "_send", FakeSend(llm.LLMError("auth", 401))), \
                self.assertLogs("companion", level="WARNING"), self.assertLogs("advisor", level="WARNING"):
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
        self.assertContains(res, "일기를 만들지 못했어요")
        self.assertNotContains(res, "auth")
        PlantDiaryRun.objects.all().delete()
        with mock.patch.object(llm, "_send", FakeSend(QUOTA)), \
                self.assertLogs("companion", level="WARNING"), self.assertLogs("advisor", level="WARNING"):
            res = self.client.post(f"/devices/{self.device.pk}/diary/", follow=True)
        self.assertContains(res, "식물 일기의 이번 사용량이 모두 찼어요")
        self.assertNotContains(res, "BODY-SECRET")

    def test_device_make_now_permissions(self):
        self.assertEqual(self.client.post(f"/devices/{self.other_device.pk}/diary/").status_code, 404)
        self.assertEqual(self.client.get(f"/devices/{self.device.pk}/diary/").status_code, 405)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.me)
        self.assertEqual(client.post(f"/devices/{self.device.pk}/diary/").status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(f"/devices/{self.device.pk}/diary/").status_code, 302)
        self.assertFalse(PlantDiaryRun.objects.exists())

    def test_unsafe_next_falls_back_to_device_page(self):
        device_page = f"/devices/{self.device.pk}/"
        for bad in ("https://evil.example/", "//evil.example/x", "javascript:alert(1)", "/\\evil.example", "", "diary/"):
            PlantDiaryRun.objects.all().delete()
            with mock.patch.object(llm, "_send", FakeSend(reply())):
                res = self.client.post(f"/devices/{self.device.pk}/diary/", {"next": bad})
            self.assertEqual(res["Location"], device_page, bad)

    def test_diary_page_split(self):
        from diary.models import DiaryEntry

        DiaryEntry.objects.create(owner=self.me, plant=self.d, content="내가 쓴 일기")
        DiaryEntry.objects.create(owner=self.me, plant=self.d, content="예전 대화 일기", source="talk", diary_date=timezone.localdate())
        self.make_diary(text="식물이 쓴 문장이에요. 좋아요.", used_sensor=True, used_talk=True)
        self.make_diary(plant=Plant.objects.create(owner=self.other, slot="A", crop=self.tomato), text="남의 식물 일기")
        page = self.client.get("/diary/")
        self.assertEqual([e.content for e in page.context["entries"]], ["내가 쓴 일기"])  # 사람이 쓴 글만
        self.assertNotContains(page, "예전 대화 일기")
        self.assertNotContains(page, "식물과 대화로 쓴 일기")
        self.assertNotContains(page, "diary-entry--talk")
        self.assertContains(page, "식물이 쓴 문장이에요. 좋아요.")
        self.assertContains(page, "센서 기록</span>")
        self.assertContains(page, "대화 반영</span>")
        self.assertNotContains(page, "남의 식물 일기")
        self.assertNotContains(self.client.get("/diary/?plant=A"), "식물이 쓴 문장이에요.")
        self.assertContains(self.client.get("/diary/?plant=D"), "식물이 쓴 문장이에요.")

    def test_diary_page_button(self):
        page = self.client.get("/diary/?plant=A")
        self.assertContains(page, 'action="/diary/plant-diary/"')
        self.assertContains(page, "오늘 일기 쓰기")
        self.assertContains(page, "오늘 3번 더 쓸 수 있어요")
        self.assertContains(page, "오늘 나눈 대화와 센서 요약이 OpenAI로 전송돼 일기로 정리돼요.")
        self.assertContains(page, f'<option value="{self.a.pk}" selected>')
        self.assertNotContains(page, "오늘 대화로 일기 쓰기")
        with override_settings(LLM_API_KEY=""):
            self.assertNotContains(self.client.get("/diary/"), 'action="/diary/plant-diary/"')

    def test_plant_diary_button_makes_and_replaces(self):
        self.talk_now(self.a)
        fake = FakeSend(reply(), reply(diary_json(diary="다시 쓴 일기예요. 좋았어요.")))
        with mock.patch.object(llm, "_send", fake):
            res = self.client.post("/diary/plant-diary/", {"plant": self.a.pk})
            self.assertRedirects(res, "/diary/?plant=A#plant-diary", fetch_redirect_response=False)
            self.assertContains(self.client.get("/diary/?plant=A"), "오늘 식물 일기를 썼어요.")
            PlantDiaryRun.objects.update(started_at=timezone.now() - timedelta(minutes=11))
            res = self.client.post("/diary/talk/", {"plant": self.a.pk}, follow=True)  # 옛 주소도 같다
        self.assertContains(res, "오늘 식물 일기를 새로 썼어요.")
        self.assertEqual(PlantDiary.objects.get(plant=self.a).diary, "다시 쓴 일기예요. 좋았어요.")
        self.assertEqual(services.presses_today(self.me, timezone.localdate()), 2)

    def test_plant_diary_button_refusals(self):
        theirs = Plant.objects.create(owner=self.other, slot="A", crop=self.tomato)
        self.assertEqual(self.client.post("/diary/plant-diary/", {"plant": theirs.pk}).status_code, 404)
        self.assertEqual(self.client.post("/diary/plant-diary/", {"plant": "x"}).status_code, 404)
        self.assertEqual(self.client.get("/diary/plant-diary/").status_code, 405)
        res = self.client.post("/diary/plant-diary/", {"plant": self.a.pk}, follow=True)  # 대화도 센서도 없음
        self.assertContains(res, "오늘 센서 기록도 식물과 나눈 대화도 없어서")
        self.assertFalse(PlantDiaryRun.objects.exists())

    @override_settings(PLANT_DIARY_USER_DAILY_LIMIT=2)
    def test_user_limit_shared_by_all_buttons(self):
        self.talk_now(self.a)
        b = Plant.objects.create(owner=self.me, slot="B", crop=self.tomato)
        self.talk_now(b)
        with mock.patch.object(llm, "_send", FakeSend(reply())):
            self.client.post(f"/devices/{self.device.pk}/diary/")  # 내 기기 화면
            self.client.post("/diary/plant-diary/", {"plant": self.a.pk})  # 다이어리
            res = self.client.post("/diary/plant-diary/", {"plant": b.pk}, follow=True)  # 식물과 대화 창과 같은 주소
        self.assertContains(res, "오늘 식물 일기는 여기까지 쓸 수 있어요.")
        self.assertFalse(PlantDiary.objects.filter(plant=b).exists())

    def test_home_talk_window_button(self):
        self.reading(timezone.now() - timedelta(minutes=1), plant=self.d)
        self.talk_now(self.d)
        page = self.client.get("/home/")
        self.assertContains(page, "식물 일기 쓰기")
        self.assertContains(page, 'action="/diary/plant-diary/"')
        self.assertContains(page, "일기는 다이어리의 '식물이 쓴 일기'에 남아요.")
        self.assertNotContains(page, "오늘 대화로 일기 쓰기")

    def test_plant_delete_removes_plant_diaries_keeps_visits_and_runs(self):
        self.make_diary()
        PlantDiaryRun.objects.create(plant=self.d, owner=self.me, date=timezone.localdate(), trigger="web", llm_calls=1)
        DeviceVisit.objects.create(device=self.device, time=timezone.now())
        panel = self.client.get(f"/plants/{self.d.pk}/panel/")
        self.assertContains(panel, "식물이 쓴 일기 <b>1</b>개", html=False)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/plants/{self.d.pk}/delete/")
        self.assertFalse(PlantDiary.objects.exists())
        self.assertEqual(DeviceVisit.objects.count(), 1)
        run = PlantDiaryRun.objects.get()  # 한도가 다시 늘지 않게 기록은 남는다
        self.assertIsNone(run.plant)
        self.assertEqual(services.presses_today(self.me, timezone.localdate()), 1)

    def test_layout_right_column_grouped(self):
        self.make_diary()
        html = self.client.get("/diary/").content.decode()
        side = html.index('class="diary-side"')
        self.assertLess(side, html.index('id="diary-list-title"'))
        self.assertLess(html.index('id="diary-list-title"'), html.index('id="plant-diary-title"'))


# ── 예전 일기 복사 마이그레이션(companion 0003) ──

class CopyMigrationTests(Base):
    def run_copy(self, backward=False):
        from contextlib import redirect_stdout
        from importlib import import_module

        from django.apps import apps

        module = import_module("companion.migrations.0003_copy_old_diaries")
        out = StringIO()
        with redirect_stdout(out):
            (module.copy_backward if backward else module.copy_forward)(apps, None)
        return out.getvalue()

    def test_copy_counts_conflicts_and_reverse(self):
        from diary.models import DiaryEntry

        day = timezone.localdate()
        self.old_device_diary(plant=self.d, date=day, text="기기 일기 최신")
        older = self.old_device_diary(device=self.other_device, plant=self.d, date=day, text="같은 날 다른 기기")
        DeviceDiary.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(hours=3))
        self.old_device_diary(plant=None, date=day - timedelta(days=1), text="화분 없음")
        DiaryEntry.objects.create(owner=self.me, plant=self.d, source="talk", diary_date=day, content="충돌하는 대화 일기")
        DiaryEntry.objects.create(owner=self.me, plant=self.a, source="talk", diary_date=day, content="옮길 대화 일기")
        DiaryEntry.objects.create(owner=self.me, plant=None, source="talk", diary_date=day, content="화분 없는 대화 일기")
        DiaryEntry.objects.create(owner=self.me, plant=self.a, content="사람이 쓴 일기")
        out = self.run_copy()
        self.assertIn("기기 일기 복사 1개 · 건너뜀 2개", out)
        self.assertIn("대화 일기 복사 1개 · 충돌 1개(원래 자리에 남김) · 건너뜀 1개", out)
        for secret in ("기기 일기 최신", "옮길 대화 일기", "토토", "토돌"):
            self.assertNotIn(secret, out)
        rows = {(r.plant_id, r.origin): r for r in PlantDiary.objects.all()}
        self.assertEqual(set(rows), {(self.d.pk, "device_import"), (self.a.pk, "talk_import")})
        self.assertEqual(rows[(self.d.pk, "device_import")].diary, "기기 일기 최신")
        talk_row = rows[(self.a.pk, "talk_import")]
        self.assertEqual((talk_row.lines, talk_row.used_talk, talk_row.has_lines), ({}, True, False))
        # 원래 행은 그대로
        self.assertEqual(DeviceDiary.objects.count(), 3)
        self.assertEqual(DiaryEntry.objects.count(), 4)
        # 다시 실행해도 같다
        again = self.run_copy()
        self.assertIn("기기 일기 복사 0개", again)
        self.assertIn("대화 일기 복사 0개", again)
        self.assertEqual(PlantDiary.objects.count(), 2)
        # 되돌리면 복사한 행만 지운다
        self.make_diary(plant=self.a, date=day + timedelta(days=1), text="새로 쓴 일기예요. 좋았어요.")
        self.assertIn("복사했던 식물 일기 2개", self.run_copy(backward=True))
        self.assertEqual(list(PlantDiary.objects.values_list("origin", flat=True)), [""])
        self.assertEqual((DeviceDiary.objects.count(), DiaryEntry.objects.count()), (3, 4))

    def test_empty_db_prints_nothing(self):
        self.assertEqual(self.run_copy(), "")


# ── 화분 이동: 식물 일기는 화분과 함께 새 주인에게 ──

class TransferTests(Base):
    def test_plant_diary_follows_plant(self):
        from plants.transfer import transfer_plant

        newbie = self.make_user("새주인", "new@example.com")
        self.make_diary(text="옮겨 갈 일기예요. 좋았어요.")
        transfer_plant(self.d, self.device, self.me, newbie)
        self.d.refresh_from_db()
        self.assertEqual(self.d.owner, newbie)
        self.assertEqual(PlantDiary.objects.get().plant, self.d)
        self.client.force_login(newbie)
        self.assertContains(self.client.get("/diary/"), "옮겨 갈 일기예요. 좋았어요.")
        self.client.force_login(self.me)
        self.assertNotContains(self.client.get("/diary/"), "옮겨 갈 일기예요.")
