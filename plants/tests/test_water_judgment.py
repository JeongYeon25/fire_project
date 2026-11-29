"""물 부족 판정: 최근 30분 중앙값 + 해제 여유(기준+5), 알림 다시 열기(6시간), 화면·알림 같은 판정."""

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from alerts.emails import send_alert_emails
from alerts.models import AlertLog, UserSetting
from alerts.services import process_reading
from plants.devices import rebuild_device
from plants.models import Crop, DeviceChannel, Plant, SensorDevice, SensorReading
from plants.services import THIRSTY, OK, judge_water, plant_status, water_judgment

User = get_user_model()
ADDRESS = "grower@example.com"
DEVICE_KEY = "water-judgment-device-key"
CALIBRATION = {1: (590, 269), 2: (578, 252), 3: (577, 248), 4: (571, 216)}


def raw_for(percent, air=571, water=216):
    """soil4 원시값 → 이 퍼센트가 되도록(소수 둘째 자리 근처)."""
    return round(air - percent / 100 * (air - water))


class JudgeWaterPureTests(TestCase):
    """DB 없이 판정 규칙만."""

    window = timedelta(minutes=30)

    def series(self, values, step=1):
        start = timezone.now().replace(microsecond=0) - timedelta(minutes=step * len(values))
        return [(start + timedelta(minutes=step * i), v) for i, v in enumerate(values)]

    def judge(self, values, step=1):
        return judge_water(self.series(values, step), 30, 35, self.window)

    def test_empty(self):
        self.assertEqual((self.judge([]).low, self.judge([]).median), (False, None))

    def test_below_and_above(self):
        self.assertTrue(self.judge([25] * 30).low)
        self.assertFalse(self.judge([50] * 30).low)

    def test_threshold_itself_is_ok(self):
        self.assertFalse(self.judge([30] * 30).low)

    def test_band_keeps_previous_state(self):
        self.assertTrue(self.judge([25] * 30 + [33] * 120).low)   # 부족 → 33%: 그대로 부족
        self.assertFalse(self.judge([50] * 30 + [33] * 120).low)  # 정상 → 33%: 그대로 정상

    def test_release_needs_median_at_release(self):
        self.assertTrue(self.judge([25] * 30 + [36] * 10).low)    # 중앙값이 아직 낮음
        self.assertFalse(self.judge([25] * 30 + [36] * 20).low)   # 30분 중 다수가 36 → 해제

    def test_spikes_ignored(self):
        values = [50] * 30
        values[-1] = values[-5] = 20
        self.assertFalse(self.judge(values).low)

    def test_median_reported_for_latest_window(self):
        self.assertEqual(self.judge([40] * 10 + [29, 31, 29]).median, 40)

    def test_band_longer_than_lookback_counts_as_ok(self):
        self.assertFalse(self.judge([25] + [33] * 26, step=60).low)  # 26시간 내내 33% → 24시간 안에 근거 없음


class Base(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        self.tomato = Crop.objects.get(slug="tomato")  # 물 30%
        self.user = User.objects.create_user("새싹", password="plant-pass-77", email=ADDRESS)
        Profile.objects.create(user=self.user, crop=self.tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=self.user)
        self.plant = Plant.objects.create(owner=self.user, slot="A", crop=self.tomato, name="민주마토")
        self.start = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=10)

    def feed(self, values, start=None, step=1, mail_out=True):
        """1분(step) 간격으로 값을 넣고 받을 때마다 알림 판정·메일(수신 API와 같은 순서). 마지막 시각."""
        when = start or self.start
        for value in values:
            reading = SensorReading.objects.create(plant=self.plant, measured_at=when, moisture=value, temp=22, humidity=55)
            created = process_reading(reading)
            if mail_out:
                send_alert_emails(created, background=False)
            when += timedelta(minutes=step)
        return when - timedelta(minutes=step)

    def water_alerts(self):
        return AlertLog.objects.filter(plant=self.plant, kind="water")


@override_settings(ALERT_EMAIL_ASYNC=False, PUBLIC_BASE_URL="")
class FlappingTests(Base):
    def test_flapping_makes_one_alert_one_mail(self):
        self.feed([40] * 30)
        self.feed([29, 31] * 60, start=self.start + timedelta(minutes=30))  # 2시간 동안 29/31 반복 → 중앙값 30 근처
        self.feed([28] * 30, start=self.start + timedelta(minutes=150))
        self.feed([29, 31, 29, 31] * 15, start=self.start + timedelta(minutes=180))
        self.assertEqual(self.water_alerts().count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("목이 말라요", mail.outbox[0].subject)
        self.assertIsNone(self.water_alerts().get().resolved_at)  # 35%를 넘은 적이 없으니 해결 안 됨

    def test_33_percent_for_hours_does_not_resolve(self):
        self.feed([25] * 30)
        last = self.feed([33] * 240, start=self.start + timedelta(minutes=30))
        alert = self.water_alerts().get()
        self.assertIsNone(alert.resolved_at)
        status = plant_status(self.plant, last)
        self.assertEqual((status.state, status.water_low, status.hp), (THIRSTY, True, 3))

    def test_resolves_after_median_reaches_release(self):
        self.feed([25] * 30)
        self.feed([36] * 30, start=self.start + timedelta(minutes=30))
        self.assertIsNotNone(self.water_alerts().get().resolved_at)

    def test_spikes_during_normal_make_no_alert(self):
        values = [50] * 60
        values[20] = values[45] = 20
        last = self.feed(values)
        self.assertFalse(self.water_alerts().exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(plant_status(self.plant, last).state, OK)

    def test_alert_message_uses_median(self):
        self.feed([25] * 29 + [31])
        self.assertIn("촉촉함 25%", self.water_alerts().get().message)


@override_settings(ALERT_EMAIL_ASYNC=False, PUBLIC_BASE_URL="")
class DirectPlantTests(Base):
    """화분별 키로 직접 보내는 화분(값이 드문드문): 30분 안에 값이 1개라 중앙값 = 그 값."""

    def post(self, moisture):
        body = {"moisture": moisture, "light": 10, "temp": 22, "humidity": 55}
        return self.client.post("/api/readings/", data=json.dumps(body), content_type="application/json",
                                HTTP_X_API_KEY=self.plant.api_key)

    def test_single_value_same_as_before(self):
        res = self.post(25)
        self.assertEqual((res.status_code, res.json()["state"]), (201, "thirsty"))  # 응답 상태도 같은 판정
        self.assertTrue(plant_status(self.plant).water_low)
        self.assertEqual(self.water_alerts().count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("촉촉함 25%", self.water_alerts().get().message)

    def test_single_value_above_threshold_ok(self):
        self.post(31)
        self.assertFalse(plant_status(self.plant).water_low)
        self.assertFalse(self.water_alerts().exists())

    def test_hourly_values_use_hysteresis_too(self):
        self.feed([25], mail_out=False)
        self.feed([32], start=self.start + timedelta(hours=1), mail_out=False)
        self.assertTrue(plant_status(self.plant, self.start + timedelta(hours=1)).water_low)  # 30~35는 직전 상태 유지
        self.feed([40], start=self.start + timedelta(hours=2), mail_out=False)
        self.assertFalse(plant_status(self.plant, self.start + timedelta(hours=2)).water_low)


@override_settings(ALERT_EMAIL_ASYNC=False, PUBLIC_BASE_URL="")
class ReopenTests(Base):
    def test_reopen_within_6_hours_no_new_alert_no_mail(self):
        self.feed([25] * 30)
        self.feed([40] * 30, start=self.start + timedelta(minutes=30))
        first = self.water_alerts().get()
        self.assertIsNotNone(first.resolved_at)
        self.feed([25] * 30, start=self.start + timedelta(hours=3))
        self.assertEqual(self.water_alerts().count(), 1)
        first.refresh_from_db()
        self.assertIsNone(first.resolved_at)  # 다시 열림
        self.assertEqual(len(mail.outbox), 1)

    def test_after_6_hours_new_alert_and_mail(self):
        self.feed([25] * 30)
        self.feed([40] * 30, start=self.start + timedelta(minutes=30))
        self.feed([25] * 30, start=self.start + timedelta(hours=7, minutes=30))
        self.assertEqual(self.water_alerts().count(), 2)
        self.assertEqual(len(mail.outbox), 2)

    @override_settings(ALERT_REOPEN_HOURS=1)
    def test_reopen_hours_setting(self):
        self.feed([25] * 30)
        self.feed([40] * 30, start=self.start + timedelta(minutes=30))
        self.feed([25] * 30, start=self.start + timedelta(hours=3))
        self.assertEqual(self.water_alerts().count(), 2)

    def test_owner_off_does_not_reopen(self):
        self.feed([25] * 30)
        self.feed([40] * 30, start=self.start + timedelta(minutes=30))
        UserSetting.objects.filter(user=self.user).update(notify_water=False)
        self.feed([25] * 30, start=self.start + timedelta(hours=2))
        self.assertIsNotNone(self.water_alerts().get().resolved_at)


@override_settings(ALERT_EMAIL_ASYNC=False, PUBLIC_BASE_URL="")
class ScreensMatchAlertTests(Base):
    """상태·HP·자동 할 일·LCD 홈이 알림과 같은 판정."""

    def band_after_low(self):
        """25% 30분 → 33% 1시간: 알림은 열린 채, 최신 값 33(기준 이상)."""
        self.feed([25] * 30, start=timezone.now().replace(second=0, microsecond=0) - timedelta(minutes=95))
        self.feed([33] * 60, start=timezone.now().replace(second=0, microsecond=0) - timedelta(minutes=64))

    def test_band_after_low_screens_show_thirsty(self):
        self.band_after_low()
        self.assertTrue(self.water_alerts().filter(resolved_at__isnull=True).exists())
        status = plant_status(self.plant)
        self.assertEqual((status.state, status.hp, status.water_low), (THIRSTY, 3, True))
        self.client.force_login(self.user)
        for url in ("/home/", "/home/?lcd=1"):
            page = self.client.get(url)
            self.assertContains(page, "state-chip--thirsty")
            self.assertContains(page, "목이 말라요")
            self.assertContains(page, "민주마토에 물 주기 (흙 촉촉함 33%)")  # 할 일 숫자 = 중앙값
        panel = self.client.get(f"/plants/{self.plant.pk}/panel/")
        self.assertContains(panel, "목말라요… 물 주세요")

    def test_normal_spike_screens_show_ok(self):
        values = [50] * 40
        values[-1] = 20  # 최신 값만 튐
        self.feed(values, start=timezone.now().replace(second=0, microsecond=0) - timedelta(minutes=41))
        self.assertFalse(self.water_alerts().exists())
        self.client.force_login(self.user)
        page = self.client.get("/home/?lcd=1")
        self.assertContains(page, "state-chip--ok")
        self.assertNotContains(page, "state-chip--thirsty")
        self.assertNotContains(page, "물 주기 (흙 촉촉함")
        self.assertContains(self.client.get(f"/plants/{self.plant.pk}/panel/"), "잘 크고 있어요!")

    def test_owner_off_screens_same_without_alert(self):
        UserSetting.objects.filter(user=self.user).update(notify_water=False)
        self.band_after_low()
        self.assertFalse(self.water_alerts().exists())
        self.assertEqual(plant_status(self.plant).state, THIRSTY)
        self.assertEqual(len(mail.outbox), 0)

    def test_gauge_shows_latest_and_judge_note(self):
        self.band_after_low()
        self.client.force_login(self.user)
        panel = self.client.get(f"/plants/{self.plant.pk}/panel/")
        self.assertContains(panel, "판정은 최근 30분 기준이에요 · 물이 부족해지면 35% 이상이 돼야 풀려요")
        self.assertContains(panel, 'aria-label="흙 촉촉함 33%')  # 게이지 "지금" = 최신 값

    @override_settings(WATER_RELEASE_MARGIN=10, WATER_MEDIAN_MINUTES=20)
    def test_settings_change_rule_and_note(self):
        self.band_after_low()
        self.client.force_login(self.user)
        self.assertContains(self.client.get(f"/plants/{self.plant.pk}/panel/"), "판정은 최근 20분 기준이에요 · 물이 부족해지면 40% 이상이 돼야 풀려요")


@override_settings(SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, SENSOR_IGNORE_BEFORE=None,
                   ALERT_EMAIL_ASYNC=False, PUBLIC_BASE_URL="")
class DeviceTests(Base):
    """기기 수신 API(원시값 → 환산) 경로와 rebuild 뒤 판정."""

    def setUp(self):
        super().setUp()
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=self.user)
        self.device.set_key(DEVICE_KEY)
        DeviceChannel.objects.create(device=self.device, channel=4, plant=self.plant)
        self.now = timezone.now().replace(second=0, microsecond=0)

    def send(self, when, percent):
        row = {"time": timezone.localtime(when).replace(tzinfo=None).isoformat(), "soil1": 590, "soil2": 450, "soil3": 450,
               "soil4": raw_for(percent), "light": 900, "temp": 24.0, "hum": 50.0, "n_samples": 1}
        res = self.client.post("/api/readings", data=json.dumps({"device_id": "pi-01", "readings": [row]}),
                               content_type="application/json", HTTP_X_API_KEY=DEVICE_KEY)
        self.assertEqual(res.status_code, 200)

    def test_device_flapping_one_alert_one_mail(self):
        start = self.now - timedelta(minutes=50)
        for i in range(10):
            self.send(start + timedelta(minutes=i), 25)
        for i in range(40):
            self.send(start + timedelta(minutes=10 + i), 29 if i % 2 == 0 else 31)
        self.assertEqual(self.water_alerts().count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_same_judgment_after_rebuild(self):
        start = self.now - timedelta(minutes=50)
        for i in range(20):
            self.send(start + timedelta(minutes=i), 25)
        for i in range(30):
            self.send(start + timedelta(minutes=20 + i), 33)
        before = plant_status(self.plant)
        latest = self.plant.readings.order_by("-measured_at").first().measured_at
        judged = water_judgment(self.plant, latest)
        rebuild_device(self.device)
        self.assertEqual((before.state, before.water_low), (THIRSTY, True))
        after = plant_status(self.plant)
        self.assertEqual((after.state, after.water_low, after.moisture), (before.state, before.water_low, before.moisture))
        self.assertEqual(water_judgment(self.plant, latest), judged)
