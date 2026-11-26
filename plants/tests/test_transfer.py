"""화분 + 기기를 다른 계정으로 옮기기(transfer_plant)와 비교용 지문(transfer_fingerprint)."""

import json
import os
import shutil
import tempfile
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Profile
from advisor.models import ChatMessage, ChatUsage, TalkMessage
from alerts.models import AlertLog, UserSetting
from companion.models import DeviceDiary
from diary.models import DiaryEntry
from plants import transfer as transfer_module
from plants.devices import rebuild_device, save_rows, split_channel
from plants.models import ChannelPeriod, Crop, DeviceChannel, Plant, PlantPhoto, SensorDevice, SensorReading, Task, TodoCheck

User = get_user_model()
CALIBRATION = {1: (590, 269), 2: (578, 252), 3: (577, 248), 4: (571, 216)}
MEDIA = tempfile.mkdtemp(prefix="fire_transfer_media_")


def row(when, soil1=400, soil4=400):
    return {"time": timezone.localtime(when).strftime("%Y-%m-%dT%H:%M:%S"), "soil1": soil1, "soil2": 410, "soil3": 420,
            "soil4": soil4, "light": 900, "temp": 24, "hum": 50, "n_samples": 1, "note": ""}


def values(plant):
    return list(SensorReading.objects.filter(plant=plant).order_by("measured_at").values_list("measured_at", "moisture", "light", "temp", "humidity"))


@override_settings(SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, SENSOR_IGNORE_BEFORE=None, ALERT_EMAIL_ASYNC=False, MEDIA_ROOT=MEDIA)
class TransferPlantTests(TestCase):
    fixtures = ["crops"]

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(MEDIA, ignore_errors=True)
        os.makedirs(MEDIA, exist_ok=True)
        tomato = Crop.objects.get(slug="tomato")
        self.tomato = tomato
        self.old = User.objects.create_user("8jo", email="old@example.com", password="plant-pass-77")
        self.new = User.objects.create_user("8jo2", email="new@example.com", password="plant-pass-77")
        self.changed_at = timezone.now() - timedelta(days=5)
        Profile.objects.create(user=self.old, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now(),
                               condition_changed_at=self.changed_at)
        Profile.objects.create(user=self.new, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=self.old)
        UserSetting.objects.create(user=self.new)
        self.a = Plant.objects.create(owner=self.old, slot="A", crop=tomato, name="민주마토")
        self.d = Plant.objects.create(owner=self.old, slot="D", crop=tomato, name="토토", condition="물+빛 줄임")
        self.new_a = Plant.objects.create(owner=self.new, slot="A", crop=tomato, name="새싹")

        self.now = timezone.now().replace(second=0, microsecond=0)
        self.at = self.now - timedelta(hours=10)
        # pi-01 ch4: 30~11시간 전은 토토(D), 10시간 전부터 민주마토(A)
        self.pi01 = SensorDevice.objects.create(device_id="pi-01", owner=self.old)
        DeviceChannel.objects.create(device=self.pi01, channel=4, plant=self.d)
        save_rows(self.pi01, [(i, row(self.now - timedelta(hours=h), soil4=400 if h > 10 else 300)) for i, h in enumerate(range(30, 0, -1))])
        split_channel(self.pi01, 4, self.a, self.at)
        # pi-02 ch1: 토토, 10시간 전부터
        self.pi02 = SensorDevice.objects.create(device_id="pi-02-0b07", owner=self.old, diary_plant=self.d)
        self.raw_key = self.pi02.issue_key()
        DeviceChannel.objects.create(device=self.pi02, channel=1, plant=self.d)
        save_rows(self.pi02, [(i, row(self.now - timedelta(hours=h), soil1=350)) for i, h in enumerate(range(10, 0, -1))])

        AlertLog.objects.create(plant=self.d, kind="water", message="물", sent_at=self.now - timedelta(hours=2))
        DiaryEntry.objects.create(owner=self.old, plant=self.d, content="토토 일기")
        DiaryEntry.objects.create(owner=self.old, plant=self.a, content="민주마토 일기")
        Task.objects.create(owner=self.old, plant=self.d, title="토토 분갈이", due_date=timezone.localdate())
        ChatMessage.objects.create(owner=self.old, plant=self.d, role="user", content="잎끝이노래졌어요")
        TalkMessage.objects.create(owner=self.old, plant=self.d, role="user", content="토토야반가워")
        ChatUsage.objects.create(owner=self.old, date=timezone.localdate(), count=3)
        today = timezone.localdate()
        TodoCheck.objects.create(owner=self.old, date=today, key="water:D")
        TodoCheck.objects.create(owner=self.old, date=today, key="water:A")
        self.lcd_old = DeviceDiary.objects.create(device=self.pi01, plant=self.d, date=today - timedelta(days=3), diary="pi-01이 쓴 토토 일기")
        self.lcd_new = DeviceDiary.objects.create(device=self.pi02, plant=self.d, date=today, diary="pi-02가 쓴 일기")
        photo = PlantPhoto(plant=self.d, taken_at=self.now - timedelta(hours=3))
        photo.image.save("day1.jpg", ContentFile(b"photo-bytes"), save=True)
        self.photo = photo

        self.d_values = values(self.d)
        self.a_values = values(self.a)

    def run_cmd(self, *extra, to_slot=None, name="토토"):
        out = StringIO()
        args = ["--from", "8jo", "--slot", "D", "--device", "pi-02-0b07", "--to", "8jo2", "--copy-condition-time"]
        if name is not None:
            args += ["--expect-name", name]
        if to_slot:
            args += ["--to-slot", to_slot]
        with self.captureOnCommitCallbacks(execute=True):
            call_command("transfer_plant", *args, *extra, stdout=out)
        return out.getvalue()

    def snapshot(self):
        return {
            "plants": list(Plant.objects.order_by("pk").values_list("pk", "owner_id", "slot")),
            "devices": list(SensorDevice.objects.order_by("pk").values_list("pk", "owner_id", "diary_plant_id")),
            "readings": list(SensorReading.objects.order_by("pk").values_list("pk", "plant_id", "device_reading_id")),
            "periods": list(ChannelPeriod.objects.order_by("pk").values_list("pk", "plant_id")),
            "owners": [list(m.objects.order_by("pk").values_list("pk", "owner_id")) for m in (DiaryEntry, Task, ChatMessage, TalkMessage)],
            "todo": list(TodoCheck.objects.order_by("pk").values_list("pk", "owner_id", "key")),
            "profile": Profile.objects.get(user=self.new).condition_changed_at,
            "photos": list(PlantPhoto.objects.values_list("pk", "image")),
            "files": sorted(os.path.relpath(os.path.join(r, f), MEDIA) for r, _, fs in os.walk(MEDIA) for f in fs),
        }

    def test_dry_run_changes_nothing_and_prints_counts_only(self):
        before = self.snapshot()
        out = self.run_cmd("--dry-run")
        self.assertEqual(self.snapshot(), before)
        self.assertIn("미리 보기", out)
        self.assertIn("분리할 과거 값(pi-01에서 온 값, 값은 그대로): 20행", out)
        self.assertIn("새 폴더로 옮길 사진 파일: 1장", out)
        for secret in ("토토 일기", "잎끝이노래졌어요", "토토야반가워", self.raw_key, "old@example.com", "new@example.com", "350"):
            self.assertNotIn(secret, out)

    def test_moves_plant_device_and_records(self):
        out = self.run_cmd()
        self.assertIn("[적용했어요]", out)
        self.d.refresh_from_db()
        self.pi02.refresh_from_db()
        self.assertEqual((self.d.owner, self.d.slot), (self.new, "D"))
        self.assertEqual(self.pi02.owner, self.new)
        self.assertEqual(self.pi02.diary_plant, self.d)
        self.assertTrue(DeviceChannel.objects.filter(device=self.pi02, channel=1, plant=self.d).exists())

        # 값은 그대로, pi-01에서 온 값은 분리(출처만 비움), pi-02 값은 출처 유지
        self.assertEqual(values(self.d), self.d_values)
        self.assertEqual(values(self.a), self.a_values)
        self.assertFalse(SensorReading.objects.filter(plant=self.d, device_reading__device=self.pi01).exists())
        self.assertEqual(SensorReading.objects.filter(plant=self.d, device_reading__isnull=True).count(), 20)
        self.assertEqual(SensorReading.objects.filter(plant=self.d, device_reading__device=self.pi02).count(), 10)
        self.assertFalse(ChannelPeriod.objects.filter(plant=self.d).exists())
        self.assertTrue(ChannelPeriod.objects.filter(device=self.pi01, channel=4, plant__isnull=True, ends_at=self.at).exists())

        for model in (DiaryEntry, Task, ChatMessage, TalkMessage):
            self.assertEqual(set(model.objects.filter(plant=self.d).values_list("owner_id", flat=True)), {self.new.pk})
        self.assertEqual(DiaryEntry.objects.get(plant=self.a).owner, self.old)
        self.assertTrue(TodoCheck.objects.filter(owner=self.new, key="water:D").exists())
        self.assertTrue(TodoCheck.objects.filter(owner=self.old, key="water:A").exists())
        self.assertFalse(TodoCheck.objects.filter(owner=self.old, key="water:D").exists())
        self.assertEqual(ChatUsage.objects.get(date=timezone.localdate()).owner, self.old)
        self.assertEqual(Profile.objects.get(user=self.new).condition_changed_at, self.changed_at)
        self.assertEqual(AlertLog.objects.get(plant=self.d).plant.owner, self.new)

        # LCD 일기: pi-01이 쓴 것은 옛 주인(기기)에 그대로, pi-02 것은 기기를 따라감
        self.lcd_old.refresh_from_db()
        self.assertEqual((self.lcd_old.device, self.lcd_old.plant), (self.pi01, self.d))
        self.assertIn("옛 주인에게 남는 LCD 일기(다른 기기가 쓴 것): 1개", out)

        # 사진 파일: 새 폴더로, 옛 파일은 지움
        self.photo.refresh_from_db()
        self.assertTrue(self.photo.image.name.startswith(f"photos/{self.new.pk}/D/"))
        with self.photo.image.open("rb") as f:
            self.assertEqual(f.read(), b"photo-bytes")
        self.assertFalse(os.path.exists(os.path.join(MEDIA, "photos", str(self.old.pk), "D")))

        # 민주마토와 pi-01은 그대로
        self.a.refresh_from_db()
        self.pi01.refresh_from_db()
        self.assertEqual((self.a.owner, self.pi01.owner), (self.old, self.old))

    def test_rebuild_after_transfer_keeps_values(self):
        self.run_cmd()
        rebuild_device(self.pi01)
        rebuild_device(self.pi02)
        self.assertEqual(values(self.d), self.d_values)
        self.assertEqual(values(self.a), self.a_values)
        # pi-01을 지워도 토토의 과거 값은 남는다
        self.pi01.delete()
        self.assertEqual(SensorReading.objects.filter(plant=self.d).count(), len(self.d_values))

    def test_second_run_changes_nothing(self):
        self.run_cmd()
        before = self.snapshot()
        out = self.run_cmd()
        self.assertIn("[확인했어요]", out)
        self.assertIn("이미 옮겨져 있어요", out)
        self.assertEqual(self.snapshot(), before)

    def test_second_run_ignores_new_plant_in_old_slot(self):
        self.run_cmd()
        Plant.objects.create(owner=self.old, slot="D", crop=self.tomato, name="토토")
        TodoCheck.objects.create(owner=self.old, date=timezone.localdate(), key="light:D")
        out = self.run_cmd()
        self.assertIn("이미 옮겨져 있어요", out)
        self.assertTrue(TodoCheck.objects.filter(owner=self.old, key="light:D").exists())

    def test_to_slot_moves_into_free_slot(self):
        self.run_cmd(to_slot="c")
        self.d.refresh_from_db()
        self.photo.refresh_from_db()
        self.assertEqual((self.d.owner, self.d.slot), (self.new, "C"))
        self.assertTrue(TodoCheck.objects.filter(owner=self.new, key="water:C").exists())
        self.assertTrue(self.photo.image.name.startswith(f"photos/{self.new.pk}/C/"))

    def assert_stops(self, message, **kwargs):
        before = self.snapshot()
        with self.assertRaisesMessage(CommandError, message):
            self.run_cmd(**kwargs)
        self.assertEqual(self.snapshot(), before)

    def test_stops_when_slot_taken(self):
        Plant.objects.create(owner=self.new, slot="D", crop=self.tomato)
        self.assert_stops("이미 D 화분이 있어요")

    def test_stops_on_name_mismatch(self):
        self.assert_stops("--expect-name과 달라요", name="토리")

    def test_stops_when_plant_on_another_channel(self):
        DeviceChannel.objects.filter(device=self.pi01, channel=4).update(plant=None)
        DeviceChannel.objects.create(device=self.pi01, channel=3, plant=self.d)
        self.assert_stops("pi-01의 soil3에도 연결돼 있어요")

    def test_stops_when_device_has_other_plant(self):
        b = Plant.objects.create(owner=self.old, slot="B", crop=self.tomato)
        DeviceChannel.objects.create(device=self.pi02, channel=2, plant=b)
        self.assert_stops("다른 화분도 연결돼 있어요")

    def test_stops_when_device_history_has_other_plant(self):
        ChannelPeriod.objects.create(device=self.pi02, channel=1, plant=self.a, starts_at=None, ends_at=self.at - timedelta(hours=20))
        self.assert_stops("채널 연결 기록에 다른 화분이 있어요")

    def test_stops_when_condition_time_differs(self):
        Profile.objects.filter(user=self.new).update(condition_changed_at=self.now)
        self.assert_stops("다른 실험 조건 변경 시각")

    def test_stops_when_not_linked(self):
        DeviceChannel.objects.filter(device=self.pi02).update(plant=None)
        self.assert_stops("연결된 D 화분을 찾지 못했어요")

    def test_failure_rolls_back_db_and_copied_files(self):
        before = self.snapshot()
        real = transfer_module._move_photo

        def move_then_fail(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError("중간 실패")

        with mock.patch.object(transfer_module, "_move_photo", move_then_fail), self.assertRaises(RuntimeError):
            self.run_cmd()
        self.assertEqual(self.snapshot(), before)

    def test_screens_follow_new_owner(self):
        self.run_cmd()
        self.client.force_login(self.old)
        self.assertEqual(self.client.get(reverse("plants:device", args=[self.pi02.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("plants:photo_file", args=[self.photo.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("plants:device", args=[self.pi01.pk])).status_code, 200)
        self.client.force_login(self.new)
        self.assertEqual(self.client.get(reverse("plants:device", args=[self.pi02.pk])).status_code, 200)
        res = self.client.get(reverse("plants:photo_file", args=[self.photo.pk]))
        self.assertEqual(res.status_code, 200)
        res.close()

    def test_device_api_still_accepts_key(self):
        self.run_cmd()
        body = {"device_id": "pi-02-0b07", "readings": [row(self.now, soil1=360)]}
        res = self.client.post("/api/readings", data=json.dumps(body), content_type="application/json", HTTP_X_API_KEY=self.raw_key)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(SensorReading.objects.filter(plant=self.d, measured_at=self.now).count(), 1)

    def test_fingerprint_compare(self):
        path = os.path.join(MEDIA, "fp.json")
        call_command("transfer_fingerprint", "--user", "8jo", "--user", "8jo2", "--save", path, stdout=StringIO())
        self.run_cmd()
        out = StringIO()
        call_command("transfer_fingerprint", "--user", "8jo", "--user", "8jo2", "--compare", path, stdout=out)
        text = out.getvalue()
        lines = text.splitlines()
        d_block = lines[lines.index(f"  화분 #{self.d.pk} (8jo2 D)") + 1:][:9]
        self.assertTrue(d_block[0].startswith("    센서 값:") and d_block[0].endswith("[같음]"), d_block[0])
        self.assertIn("[개수 다름: 30→10]", d_block[1])
        for line in d_block[2:]:
            self.assertTrue(line.endswith("[같음]"), line)
        self.assertIn("    기기 값이 다른 주인 화분에: 0건 (전 0)", text)
        self.assertIn("    일기 화분이 다른 주인 화분: 0건", text)
        self.assertIn("    LCD 일기가 다른 주인 화분 이름으로(남겨 두기로 한 것): 1건 (전 0)", text)
        for secret in ("토토 일기", "잎끝이노래졌어요", "토토야반가워", self.raw_key, "old@example.com"):
            self.assertNotIn(secret, text)
