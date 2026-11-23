"""기간별 토양수분 환산식(SoilCalibration, set_soil_calibration)과 측정값 지문(reading_fingerprint)."""

import os
import tempfile
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from alerts.models import AlertLog, UserSetting
from plants.devices import archive_device, rebuild_device, save_rows, soil_percent, split_channel
from plants.models import Crop, DeviceChannel, Plant, SensorDevice, SensorReading, SoilCalibration

User = get_user_model()
CALIBRATION = {1: (590, 269), 2: (578, 252), 3: (577, 248), 4: (571, 216)}


def row(when, soil4=400):
    return {"time": timezone.localtime(when).strftime("%Y-%m-%dT%H:%M:%S"), "soil1": 400, "soil2": 410, "soil3": 420,
            "soil4": soil4, "light": 900, "temp": 24, "hum": 50, "n_samples": 1, "note": ""}


def new_percent(raw):
    return round(max(0.0, min(100.0, (445 - raw) / 232 * 100)), 1)


def old_percent(raw):
    return round(max(0.0, min(100.0, (571 - raw) / 355 * 100)), 1)


@override_settings(SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, SENSOR_IGNORE_BEFORE=None, ALERT_EMAIL_ASYNC=False)
class SoilCalibrationTests(TestCase):
    """서버와 같은 모양: ch4는 D(토토) → 06:00에 A(민주마토)로 옮겨 꽂음, ch2는 B, ch1·ch3은 연결 없음."""

    fixtures = ["crops"]

    def setUp(self):
        tomato = Crop.objects.get(slug="tomato")
        self.me = User.objects.create_user("8jo", password="plant-pass-77")
        Profile.objects.create(user=self.me, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=self.me)
        self.plants = {s: Plant.objects.create(owner=self.me, slot=s, crop=tomato, name=f"토{s}") for s in "ABCD"}
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=self.me)
        DeviceChannel.objects.create(device=self.device, channel=2, plant=self.plants["B"])
        DeviceChannel.objects.create(device=self.device, channel=4, plant=self.plants["D"])
        self.now = timezone.now().replace(second=0, microsecond=0)
        self.at = self.now - timedelta(hours=10)
        save_rows(self.device, [(i, row(self.now - timedelta(hours=h), soil4=500 if h > 10 else 330)) for i, h in enumerate(range(30, 0, -1))])
        split_channel(self.device, 4, self.plants["A"], self.at)
        self.at_text = timezone.localtime(self.at).strftime("%Y-%m-%dT%H:%M")

    def calibrate(self, *extra, air="445", water="213"):
        out = StringIO()
        args = ["--device", "pi-01", "--channel", "4", "--since", self.at_text]
        if air is not None:
            args += ["--air", air, "--water", water]
        call_command("set_soil_calibration", *args, *extra, stdout=out)
        return out.getvalue()

    def values(self, plant, **filters):
        return list(SensorReading.objects.filter(plant=plant, **filters).order_by("measured_at").values_list("measured_at", "moisture", "light", "temp", "humidity"))

    def snapshot(self):
        return {s: (self.values(p, measured_at__lt=self.at), self.values(p, measured_at__gte=self.at)) for s, p in self.plants.items()}

    def test_soil_percent_with_calibration(self):
        self.assertEqual(soil_percent(4, 445, (445, 213)), 0.0)
        self.assertEqual(soil_percent(4, 213, (445, 213)), 100.0)
        self.assertEqual(soil_percent(4, 375, (445, 213)), 30.2)
        self.assertEqual(soil_percent(4, 375), old_percent(375))  # 없으면 채널 기본값

    def test_only_a_after_since_changes(self):
        before = self.snapshot()
        out = self.calibrate()
        after = self.snapshot()
        self.assertIn("새 환산식을 넣었어요", out)
        self.assertEqual(after["D"], before["D"])  # D(토토) 기간은 그대로
        self.assertEqual(after["B"], before["B"])
        self.assertEqual(after["C"], before["C"])
        self.assertEqual(after["A"][0], before["A"][0])  # A의 06:00 이전(없음)
        self.assertEqual(len(after["A"][1]), len(before["A"][1]))
        self.assertEqual(len(after["A"][1]), 10)
        self.assertNotEqual(after["A"][1], before["A"][1])
        self.assertEqual({v[1] for v in after["A"][1]}, {new_percent(330)})
        self.assertEqual({v[1] for v in before["A"][1]}, {old_percent(330)})
        self.assertEqual({v[1] for v in after["D"][0]}, {old_percent(500)})
        self.assertNotIn("330", out)  # 측정값은 출력하지 않는다

    def test_rebuild_and_new_rows_keep_calibration(self):
        self.calibrate()
        snap = self.snapshot()
        rebuild_device(self.device)
        self.assertEqual(self.snapshot(), snap)
        save_rows(self.device, [(0, row(self.now, soil4=300))])
        self.assertEqual(SensorReading.objects.filter(plant=self.plants["A"]).latest("measured_at").moisture, new_percent(300))
        # 옮기기 전 시각의 값이 늦게 와도 D·예전 환산식
        save_rows(self.device, [(0, row(self.at - timedelta(minutes=30), soil4=500))])
        late = SensorReading.objects.get(plant=self.plants["D"], measured_at=self.at - timedelta(minutes=30))
        self.assertEqual(late.moisture, old_percent(500))

    def test_dry_run_idempotent_and_remove(self):
        snap = self.snapshot()
        self.assertIn("미리 보기", self.calibrate("--dry-run"))
        self.assertFalse(SoilCalibration.objects.exists())
        self.assertEqual(self.snapshot(), snap)
        self.calibrate()
        changed = self.snapshot()
        self.assertIn("이미 같은 값이에요", self.calibrate())
        self.assertEqual(self.snapshot(), changed)
        self.assertIn("환산식 값을 바꿨어요", self.calibrate(air="450", water="213"))
        self.assertIn("환산식을 지웠어요", self.calibrate("--remove", air=None))
        self.assertEqual(self.snapshot(), snap)  # 지우면 원래대로
        self.assertIn("바꿀 것이 없어요", self.calibrate("--remove", air=None))

    def test_no_alerts_created(self):
        alerts = AlertLog.objects.count()
        self.calibrate()
        self.assertEqual(AlertLog.objects.count(), alerts)

    def test_refusals(self):
        with self.assertRaisesMessage(CommandError, "마른 흙 값이 물 준 직후 값보다 커야 해요"):
            self.calibrate(air="200", water="213")
        with self.assertRaisesMessage(CommandError, "--air와 --water가 필요해요"):
            self.calibrate(air=None)
        archive_device(self.device)
        with self.assertRaisesMessage(CommandError, "보관한 기기"):
            self.calibrate()

    def test_graph_marker_only_for_moisture_and_linked_plant(self):
        self.calibrate()
        self.client.force_login(self.me)
        data = self.client.get("/api/graph/", {"metric": "moisture", "range": "7d"}).json()
        self.assertEqual([c["label"] for c in data["calibration_changes"]], ["환산식 변경(토A)"])
        self.assertEqual(self.client.get("/api/graph/", {"metric": "light", "range": "7d"}).json()["calibration_changes"], [])
        only_b = self.client.get("/api/graph/", {"metric": "moisture", "range": "7d", "plants": "B"}).json()
        self.assertEqual(only_b["calibration_changes"], [])
        today = self.client.get("/api/graph/", {"metric": "moisture", "range": "today"}).json()
        if timezone.localtime(self.at).date() != timezone.localdate():
            self.assertEqual(today["calibration_changes"], [])

    def test_fingerprint_compare(self):
        path = os.path.join(tempfile.mkdtemp(), "fp.json")
        call_command("reading_fingerprint", "--device", "pi-01", "--at", self.at_text, "--save", path, stdout=StringIO())
        self.calibrate()
        out = StringIO()
        call_command("reading_fingerprint", "--device", "pi-01", "--at", self.at_text, "--compare", path, stdout=out)
        lines = {line.split(" 화분")[0].strip(): line for line in out.getvalue().splitlines() if " 화분:" in line}
        self.assertIn("이전 20행", lines["D"])
        self.assertEqual(lines["D"].count("[같음]"), 2)
        self.assertEqual(lines["B"].count("[같음]"), 2)
        self.assertEqual(lines["C"].count("[같음]"), 2)
        self.assertIn("이전 0행", lines["A"])
        self.assertIn("이후 10행", lines["A"])
        self.assertIn("[개수 같음·해시 다름]", lines["A"])
        self.assertNotIn("330", out.getvalue())
