"""기기 채널 연결을 푼 화분 = '센서 연결 전'.

- 센서 점검 알림·메일을 만들지 않고, 열린 센서 점검 알림은 해결로 둔다(알림 기록은 남김).
- 기기 보관처럼 값이 남는 경우 값은 그대로 두고 판정만 하지 않는다.
- 다시 연결하면 보통 기기 화분(1시간 기준)으로 돌아간다.
"""

import time
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from advisor.context import build_context, render_context
from alerts.models import AlertLog, UserSetting
from alerts.services import check_sensor
from plants.devices import save_rows
from plants.models import Crop, DeviceChannel, DeviceReading, Plant, SensorDevice, SensorReading
from plants.services import NODATA, OFFLINE, OK, is_released, plant_status

User = get_user_model()
CALIBRATION = {1: (590, 269), 2: (578, 252), 3: (577, 248), 4: (571, 216)}


def local_str(dt):
    return timezone.localtime(dt).replace(tzinfo=None, microsecond=0).isoformat()


def row(when):
    return {"time": local_str(when), "soil1": 400, "soil2": 400, "soil3": "", "soil4": "", "light": 900,
            "temp": 24, "hum": 50, "n_samples": 1, "note": ""}


@override_settings(SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, ALERT_EMAIL_ASYNC=False)
class ReleasedPlantTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        tomato = Crop.objects.get(slug="tomato")
        self.me = User.objects.create_user("8jo", email="owner@example.com", password="plant-pass-77")
        Profile.objects.create(user=self.me, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=self.me)
        self.a = Plant.objects.create(owner=self.me, slot="A", crop=tomato, name="토토")
        self.b = Plant.objects.create(owner=self.me, slot="B", crop=tomato, name="토순")
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=self.me)
        self.device.issue_key()
        DeviceChannel.objects.create(device=self.device, channel=1, plant=self.a)
        DeviceChannel.objects.create(device=self.device, channel=2, plant=self.b)
        self.client.force_login(self.me)

    def send_rows(self, hours_ago):
        now = timezone.now()
        save_rows(self.device, [(i, row(now - timedelta(hours=h))) for i, h in enumerate(hours_ago)])

    def sensors(self):
        call_command("check_sensors", stdout=StringIO())

    def open_sensor(self, plant):
        return AlertLog.objects.filter(plant=plant, kind="sensor", resolved_at__isnull=True)

    def channels(self, mapping):
        data = {f"ch{ch}": (plant.pk if plant else "") for ch, plant in mapping.items()}
        return self.client.post(f"/devices/{self.device.pk}/channels/", data)

    # 기기 보관: 채널이 지워지고 값은 남는다
    def test_archive_resolves_open_alerts_keeps_records_and_values(self):
        self.send_rows([5, 4, 3])
        self.sensors()
        self.assertEqual(AlertLog.objects.filter(kind="sensor").count(), 2)
        self.assertEqual(len(mail.outbox), 2)
        readings = SensorReading.objects.filter(plant=self.a).count()

        self.client.post(f"/devices/{self.device.pk}/archive/")
        self.assertFalse(self.open_sensor(self.a).exists())
        self.assertFalse(self.open_sensor(self.b).exists())
        self.assertEqual(AlertLog.objects.filter(kind="sensor").count(), 2)  # 기록은 남는다
        self.assertEqual(SensorReading.objects.filter(plant=self.a).count(), readings)  # 값도 남는다

        mail.outbox.clear()
        self.sensors()
        self.sensors()
        self.assertEqual(AlertLog.objects.filter(kind="sensor").count(), 2)
        self.assertEqual(len(mail.outbox), 0)

    def test_released_status_is_before_connection(self):
        self.send_rows([30])
        self.client.post(f"/devices/{self.device.pk}/archive/")
        self.assertTrue(is_released(self.a))
        status = plant_status(self.a)
        self.assertEqual(status.state, NODATA)
        self.assertTrue(status.released)
        self.assertEqual(status.message, "센서 채널 연결이 풀려 있어요")
        self.assertIsNone(status.hp)
        self.assertFalse(status.water_low)
        self.assertIsNone(check_sensor(self.a, timezone.now() + timedelta(days=3)))

    def test_released_panel_and_advisor(self):
        self.send_rows([2])
        self.client.post(f"/devices/{self.device.pk}/archive/")
        panel = self.client.get(f"/plants/{self.a.pk}/panel/")
        self.assertContains(panel, "센서 채널에 다시 연결해 주세요")
        self.assertContains(panel, "내 기기에서 연결하기")
        self.assertNotContains(panel, "센서 API 키 받기")
        text = render_context(build_context(self.a))
        self.assertIn("채널 연결이 풀려 있어", text)
        self.assertNotIn("한 번도 오지 않았다", text)

    # 기기 화면에서 연결 해제: 다시 계산하면서 그 화분의 기기 값이 빠진다
    def test_unlink_on_device_page_resolves_alert_only_for_that_plant(self):
        self.send_rows([5, 4])
        self.sensors()
        self.assertTrue(self.open_sensor(self.a).exists())
        self.channels({1: None, 2: self.b, 3: None, 4: None})
        self.assertFalse(self.open_sensor(self.a).exists())
        self.assertTrue(self.open_sensor(self.b).exists())  # 그대로 연결된 화분은 그대로
        self.assertEqual(AlertLog.objects.filter(plant=self.a, kind="sensor").count(), 1)  # 기록 유지
        self.assertEqual(plant_status(self.a).state, NODATA)
        mail.outbox.clear()
        self.sensors()
        self.assertEqual(AlertLog.objects.filter(plant=self.a, kind="sensor").count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_relink_works_normally_again(self):
        self.send_rows([5, 4])
        self.channels({1: None, 2: self.b, 3: None, 4: None})
        self.sensors()
        self.assertFalse(AlertLog.objects.filter(plant=self.a).exists())

        self.channels({1: self.a, 2: self.b, 3: None, 4: None})  # 다시 연결 → 값도 다시 계산
        self.assertEqual(SensorReading.objects.filter(plant=self.a).count(), 2)
        self.assertFalse(is_released(self.a))
        self.assertEqual(plant_status(self.a).state, OFFLINE)  # 기기 화분 기준(1시간)
        mail.outbox.clear()
        self.sensors()
        self.assertTrue(self.open_sensor(self.a).exists())
        self.assertIn("[심어스] 토토가 센서 연결을 확인해 주세요", [m.subject for m in mail.outbox])
        # 값이 다시 오면 해결·정상. 연결은 다시 연결한 때부터라, 초 단위로 보내는 행이 그보다 앞서지 않게 1초 넘게 기다린다.
        time.sleep(1.1)
        self.send_rows([0])
        self.sensors()
        self.assertFalse(self.open_sensor(self.a).exists())
        self.assertEqual(plant_status(self.a).state, OK)

    def test_unlinked_by_orm_without_rebuild(self):
        """관리자나 다른 경로로 채널만 풀려 값이 남은 경우도 같은 규칙."""
        self.send_rows([30])
        DeviceChannel.objects.filter(plant=self.a).update(plant=None)
        self.sensors()
        self.assertFalse(AlertLog.objects.filter(plant=self.a).exists())
        self.assertTrue(self.open_sensor(self.b).exists())
        DeviceChannel.objects.filter(channel=1).update(plant=self.a)
        self.sensors()
        self.assertTrue(self.open_sensor(self.a).exists())

    def test_direct_key_plant_not_affected(self):
        """화분 키로 직접 보내는 화분(기기 값 아님)은 채널이 없어도 24시간 기준 그대로."""
        c = Plant.objects.create(owner=self.me, slot="C", crop=Crop.objects.get(slug="tomato"), name="토리")
        SensorReading.objects.create(plant=c, measured_at=timezone.now() - timedelta(hours=30), moisture=50, light=10, temp=22, humidity=55)
        self.assertFalse(is_released(c))
        self.assertEqual(plant_status(c).state, OFFLINE)
        self.sensors()
        self.assertTrue(self.open_sensor(c).exists())
        self.assertEqual(DeviceReading.objects.count(), 0)
