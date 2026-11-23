"""센서를 다른 화분으로 옮겨 꽂았을 때 채널 값을 시각으로 나누기(split_channel)와 채널 연결 기록(ChannelPeriod)."""

from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from alerts.models import AlertLog, UserSetting
from companion.models import DeviceDiary
from plants.devices import rebuild_device, save_rows
from plants.models import ChannelPeriod, Crop, DeviceChannel, Plant, SensorDevice, SensorReading
from plants.services import is_released

User = get_user_model()
CALIBRATION = {1: (590, 269), 2: (578, 252), 3: (577, 248), 4: (571, 216)}


def row(when, soil4=400):
    return {"time": timezone.localtime(when).strftime("%Y-%m-%dT%H:%M:%S"), "soil1": 400, "soil2": 410, "soil3": 420,
            "soil4": soil4, "light": 900, "temp": 24, "hum": 50, "n_samples": 1, "note": ""}


@override_settings(SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, SENSOR_IGNORE_BEFORE=None, ALERT_EMAIL_ASYNC=False)
class SplitChannelTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        tomato = Crop.objects.get(slug="tomato")
        self.tomato = tomato
        self.me = User.objects.create_user("8jo", email="owner@example.com", password="plant-pass-77")
        Profile.objects.create(user=self.me, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=self.me)
        self.plants = {s: Plant.objects.create(owner=self.me, slot=s, crop=tomato, name=f"토{s}") for s in "ABCD"}
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=self.me)
        self.raw_key = self.device.issue_key()
        for ch, s in enumerate("ABCD", start=1):
            DeviceChannel.objects.create(device=self.device, channel=ch, plant=self.plants[s])
        self.now = timezone.now().replace(second=0, microsecond=0)
        # 30시간 전 ~ 1시간 전, 1시간 간격. 10시간 전에 soil4 센서를 E 화분으로 옮김(값이 달라짐).
        self.at = self.now - timedelta(hours=10)
        rows = [(i, row(self.now - timedelta(hours=h), soil4=400 if h > 10 else 300)) for i, h in enumerate(range(30, 0, -1))]
        save_rows(self.device, rows)
        self.e = Plant.objects.create(owner=self.me, slot="E", crop=tomato, name="토이")
        d = self.plants["D"]
        self.device.diary_plant = d
        self.device.save(update_fields=["diary_plant"])
        self.alerts = [
            AlertLog.objects.create(plant=d, kind="water", message="물", sent_at=self.now - timedelta(hours=20)),
            AlertLog.objects.create(plant=d, kind="sensor", message="센서", sent_at=self.now - timedelta(hours=2)),
            AlertLog.objects.create(plant=d, kind="light", message="빛", sent_at=self.now - timedelta(days=3), resolved_at=self.now - timedelta(days=2)),
        ]
        AlertLog.objects.create(plant=self.plants["A"], kind="water", message="물", sent_at=self.now - timedelta(hours=3))
        self.old_diary = DeviceDiary.objects.create(device=self.device, plant=d, date=timezone.localdate(self.at) - timedelta(days=1), diary="어제")
        self.new_diary = DeviceDiary.objects.create(device=self.device, plant=d, date=timezone.localdate(self.at), diary="오늘")

    def run_split(self, *extra, at=None):
        out = StringIO()
        at = at or timezone.localtime(self.at).strftime("%Y-%m-%dT%H:%M")
        call_command("split_channel", "--device", "pi-01", "--channel", "4", "--to-slot", "e", "--at", at, *extra, stdout=out)
        return out.getvalue()

    def counts(self):
        return {s: SensorReading.objects.filter(plant=p).count() for s, p in {**self.plants, "E": self.e}.items()}

    def latest(self, plant):
        sr = SensorReading.objects.filter(plant=plant).order_by("-measured_at").first()
        return (sr.measured_at, sr.moisture) if sr else None

    def test_dry_run_changes_nothing_and_prints_counts_only(self):
        before = self.counts()
        alerts_open = AlertLog.objects.filter(resolved_at__isnull=True).count()
        out = self.run_split("--dry-run")
        self.assertIn("미리 보기", out)
        self.assertIn("D 화분 → E 화분", out)
        self.assertIn("E 화분 기기 값: 0행 → 10행", out)
        self.assertIn("이후 값: 10행 → 0행", out)
        self.assertIn("이전 값(그대로 남음): 20행", out)
        self.assertIn("열린 알림: 2개", out)
        self.assertNotIn(self.raw_key, out)
        self.assertNotIn(self.raw_key[:6], out)
        self.assertNotIn("%", out)  # 측정값을 출력하지 않는다
        self.assertEqual(self.counts(), before)
        self.assertEqual(AlertLog.objects.filter(resolved_at__isnull=True).count(), alerts_open)
        self.assertEqual(DeviceChannel.objects.get(channel=4).plant, self.plants["D"])
        self.assertFalse(ChannelPeriod.objects.exists())
        self.device.refresh_from_db()
        self.assertEqual(self.device.diary_plant, self.plants["D"])

    def test_split_moves_values_after_at_only(self):
        before = self.counts()
        others = {s: self.latest(self.plants[s]) for s in "ABC"}
        d_before_at = list(SensorReading.objects.filter(plant=self.plants["D"], measured_at__lt=self.at).values_list("measured_at", "moisture"))
        alert_count = AlertLog.objects.count()

        out = self.run_split()
        self.assertIn("적용했어요", out)
        after = self.counts()
        for s in "ABC":
            self.assertEqual(after[s], before[s])
            self.assertEqual(self.latest(self.plants[s]), others[s])
        self.assertEqual(after["D"], 20)
        self.assertEqual(after["E"], 10)
        self.assertEqual(
            list(SensorReading.objects.filter(plant=self.plants["D"]).values_list("measured_at", "moisture").order_by("-measured_at")),
            sorted(d_before_at, reverse=True),
        )
        self.assertFalse(SensorReading.objects.filter(plant=self.plants["D"], measured_at__gte=self.at).exists())
        self.assertFalse(SensorReading.objects.filter(plant=self.e, measured_at__lt=self.at).exists())
        self.assertEqual(set(SensorReading.objects.filter(plant=self.e).values_list("moisture", flat=True)), {round((571 - 300) / (571 - 216) * 100, 1)})

        self.assertEqual(DeviceChannel.objects.get(channel=4).plant, self.e)
        self.device.refresh_from_db()
        self.assertEqual(self.device.diary_plant, self.e)
        self.old_diary.refresh_from_db()
        self.new_diary.refresh_from_db()
        self.assertEqual(self.old_diary.plant, self.plants["D"])
        self.assertEqual(self.new_diary.plant, self.e)

        # 알림: D 기록으로 남고 열린 것만 해결. 새 알림·메일 없음. 다른 화분 알림은 그대로.
        self.assertEqual(AlertLog.objects.count(), alert_count)
        for alert in self.alerts:
            alert.refresh_from_db()
            self.assertEqual(alert.plant, self.plants["D"])
            self.assertIsNotNone(alert.resolved_at)
        self.assertEqual(self.alerts[2].resolved_at, self.now - timedelta(days=2))  # 이미 해결된 것은 그대로
        self.assertTrue(AlertLog.objects.filter(plant=self.plants["A"], resolved_at__isnull=True).exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(is_released(self.plants["D"]))

    def test_idempotent(self):
        self.run_split()
        counts = self.counts()
        ids = set(SensorReading.objects.values_list("id", flat=True))
        out = self.run_split()
        self.assertIn("이미 같은 시각으로 나눠져 있어요", out)
        self.assertIn("열린 알림: 0개", out)
        self.assertEqual(self.counts(), counts)
        self.assertEqual(set(SensorReading.objects.values_list("id", flat=True)), ids)
        self.assertEqual(ChannelPeriod.objects.count(), 1)
        self.assertIn("이미 같은 시각으로", self.run_split("--dry-run"))

    def test_rebuild_and_new_readings_keep_split(self):
        self.run_split()
        counts = self.counts()
        rebuild_device(self.device)  # 환산식을 바꾼 뒤 다시 계산해도 나눈 대로
        self.assertEqual(self.counts(), counts)
        save_rows(self.device, [(0, row(self.now))])
        self.assertEqual(SensorReading.objects.filter(plant=self.e).count(), 11)
        self.assertEqual(SensorReading.objects.filter(plant=self.plants["D"]).count(), 20)
        # 지난 시각(옮기기 전)의 값이 늦게 와도 D로
        save_rows(self.device, [(0, row(self.at - timedelta(minutes=30)))])
        self.assertEqual(SensorReading.objects.filter(plant=self.plants["D"]).count(), 21)

    def test_site_link_first_then_split_moves_boundary(self):
        self.client.force_login(self.me)
        p = self.plants
        self.client.post(f"/devices/{self.device.pk}/channels/", {"ch1": p["A"].pk, "ch2": p["B"].pk, "ch3": p["C"].pk, "ch4": self.e.pk})
        # 화면에서 연결한 때부터라 지난 값은 아직 D에
        self.assertEqual(SensorReading.objects.filter(plant=self.e).count(), 0)
        self.assertEqual(SensorReading.objects.filter(plant=p["D"]).count(), 30)
        self.run_split()
        self.assertEqual(self.counts()["D"], 20)
        self.assertEqual(self.counts()["E"], 10)
        self.assertEqual(ChannelPeriod.objects.get().ends_at, self.at)
        self.assertIn("이미 같은 시각으로", self.run_split())

    def test_refusals(self):
        with self.assertRaisesMessage(CommandError, "Z 화분이 없어요"):
            call_command("split_channel", "--device", "pi-01", "--channel", "4", "--to-slot", "Z", "--at", "2026-11-21T06:00", stdout=StringIO())
        future = timezone.localtime(self.now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        with self.assertRaisesMessage(CommandError, "아직 오지 않았어요"):
            self.run_split(at=future)
        DeviceChannel.objects.filter(channel=3).update(plant=self.e)
        with self.assertRaisesMessage(CommandError, "이미 pi-01의 soil3에 연결돼 있어요"):
            self.run_split()
        self.assertEqual(self.counts()["D"], 30)

    def test_other_owner_plant_refused(self):
        other = User.objects.create_user("남", password="plant-pass-77")
        theirs = SensorDevice.objects.create(device_id="pi-77", owner=other)
        DeviceChannel.objects.create(device=theirs, channel=4)
        with self.assertRaisesMessage(CommandError, "E 화분이 없어요"):
            call_command("split_channel", "--device", "pi-77", "--channel", "4", "--to-slot", "E", "--at", "2026-11-21T06:00", stdout=StringIO())


@override_settings(SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, SENSOR_IGNORE_BEFORE=None)
class ChannelPeriodTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        tomato = Crop.objects.get(slug="tomato")
        self.me = User.objects.create_user("8jo", password="plant-pass-77")
        self.a = Plant.objects.create(owner=self.me, slot="A", crop=tomato)
        self.b = Plant.objects.create(owner=self.me, slot="B", crop=tomato)
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=self.me)
        self.now = timezone.now()

    def test_first_link_gets_earlier_values(self):
        """기기를 먼저 켜고 나중에 처음 연결하면 그전 값도 들어간다(예전 동작)."""
        save_rows(self.device, [(0, row(self.now - timedelta(hours=2)))])
        DeviceChannel.objects.create(device=self.device, channel=1, plant=self.a)
        rebuild_device(self.device)
        self.assertEqual(SensorReading.objects.filter(plant=self.a).count(), 1)

    def test_admin_change_records_period(self):
        admin = User.objects.create_superuser("root", password="plant-pass-77")
        DeviceChannel.objects.create(device=self.device, channel=1, plant=self.a)
        save_rows(self.device, [(0, row(self.now - timedelta(hours=2)))])
        self.client.force_login(admin)
        url = f"/admin/plants/sensordevice/{self.device.pk}/change/"
        link = DeviceChannel.objects.get()
        data = {
            "device_id": "pi-01", "name": "", "owner": self.me.pk,
            "channels-TOTAL_FORMS": "1", "channels-INITIAL_FORMS": "1", "channels-MIN_NUM_FORMS": "0", "channels-MAX_NUM_FORMS": "4",
            "channels-0-id": link.pk, "channels-0-device": self.device.pk, "channels-0-channel": "1", "channels-0-plant": self.b.pk,
        }
        res = self.client.post(url, data)
        self.assertEqual(res.status_code, 302)
        self.assertEqual(ChannelPeriod.objects.get().plant, self.a)
        self.assertEqual(SensorReading.objects.filter(plant=self.a).count(), 1)
        self.assertEqual(SensorReading.objects.filter(plant=self.b).count(), 0)
