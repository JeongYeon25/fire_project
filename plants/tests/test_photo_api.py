"""라즈베리파이 카메라 사진 수신: POST /api/photos (기기 키, 하루 1장 + 성장 GIF)."""

import io
import os
import shutil
import tempfile
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from accounts.models import Profile
from plants.models import Crop, DeviceChannel, Plant, PlantPhoto, SensorDevice

User = get_user_model()
KEY = "test-device-key"
MEDIA = tempfile.mkdtemp()


def jpg(color=(60, 160, 60), size=(2000, 1500)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return SimpleUploadedFile("photo.jpg", buf.getvalue(), content_type="image/jpeg")


def gif(frames=3):
    buf = io.BytesIO()
    ims = [Image.new("RGB", (640, 480), (i * 60, 120, 60)) for i in range(frames)]
    ims[0].save(buf, "GIF", save_all=True, append_images=ims[1:], duration=500, loop=0)
    return SimpleUploadedFile("growth.gif", buf.getvalue(), content_type="image/gif")


@override_settings(MEDIA_ROOT=MEDIA)
class DevicePhotoApiTests(TestCase):
    fixtures = ["crops"]

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.owner = User.objects.create_user("8jo", password="plant-pass-77")
        tomato = Crop.objects.get(slug="tomato")
        Profile.objects.create(user=self.owner, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=self.owner)
        self.device.set_key(KEY)
        self.plants = {}
        for ch, slot in zip(range(1, 5), "ABCD"):
            plant = Plant.objects.create(owner=self.owner, slot=slot, crop=tomato)
            DeviceChannel.objects.create(device=self.device, channel=ch, plant=plant)
            self.plants[slot] = plant

    def post(self, image, kind="daily", channel="4", taken_at="2026-11-23T12:00:00", key=KEY):
        data = {"image": image, "kind": kind}
        if channel is not None:
            data["channel"] = channel
        if taken_at is not None:
            data["taken_at"] = taken_at
        headers = {"HTTP_X_API_KEY": key} if key is not None else {}
        return self.client.post("/api/photos", data, **headers)

    def test_needs_device_key(self):
        self.assertEqual(self.post(jpg(), key=None).status_code, 401)
        self.assertEqual(self.post(jpg(), key="wrong").status_code, 401)
        self.assertEqual(PlantPhoto.objects.count(), 0)

    def test_daily_saved_to_channel_plant_and_resized(self):
        res = self.post(jpg())
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["plant"], "D")
        photo = PlantPhoto.objects.get()
        self.assertEqual((photo.plant, photo.source), (self.plants["D"], "pi_daily"))
        with Image.open(photo.image.path) as img:
            self.assertLessEqual(max(img.size), 1600)

    def test_daily_same_day_replaces(self):
        self.post(jpg())
        res = self.post(jpg((10, 10, 10)), taken_at="2026-11-23T12:30:00")
        self.assertTrue(res.json()["replaced"])
        self.assertEqual(PlantPhoto.objects.filter(source="pi_daily").count(), 1)
        self.post(jpg(), taken_at="2026-11-24T12:00:00")
        self.assertEqual(PlantPhoto.objects.filter(source="pi_daily").count(), 2)

    def test_daily_does_not_touch_manual_photos(self):
        PlantPhoto.objects.create(plant=self.plants["D"], image="photos/x.jpg", taken_at=timezone.now())
        self.post(jpg())
        self.assertEqual(PlantPhoto.objects.filter(plant=self.plants["D"]).count(), 2)

    def test_growth_gif_kept_animated_and_only_latest(self):
        self.assertEqual(self.post(gif(3), kind="growth", taken_at=None).status_code, 201)
        res = self.post(gif(4), kind="growth", taken_at=None)
        self.assertTrue(res.json()["replaced"])
        photo = PlantPhoto.objects.get(source="pi_growth")
        with Image.open(photo.image.path) as img:
            self.assertEqual((img.format, img.n_frames), ("GIF", 4))

    def test_growth_must_be_gif(self):
        self.assertEqual(self.post(jpg(), kind="growth").status_code, 400)

    def test_bad_kind_channel_time(self):
        self.assertEqual(self.post(jpg(), kind="other").status_code, 400)
        self.assertEqual(self.post(jpg(), channel="9").status_code, 400)
        self.assertEqual(self.post(jpg(), channel=None).status_code, 400)  # 화분 4개 → channel 필요
        self.assertEqual(self.post(jpg(), taken_at="어제").status_code, 400)

    def test_single_linked_channel_needs_no_channel(self):
        DeviceChannel.objects.exclude(channel=4).update(plant=None)
        res = self.post(jpg(), channel=None)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["plant"], "D")

    def test_backlog_photos_follow_channel_period(self):
        """센서를 D에서 A로 옮겨 꽂은 뒤 밀린 사진을 한꺼번에 보내도 찍은 때의 화분에 붙는다."""
        from plants.devices import parse_time, split_channel

        DeviceChannel.objects.filter(channel=1).update(plant=None)  # 서버처럼 A는 ch1에서 빠지고 ch4로
        split_channel(self.device, 4, self.plants["A"], parse_time("2026-11-21T06:00:00"))
        before = self.post(jpg(), taken_at="2026-11-20T12:00:00")
        after = self.post(jpg(), taken_at="2026-11-21T12:00:00")
        edge = self.post(jpg(), taken_at="2026-11-21T06:00:00")
        self.assertEqual((before.json()["plant"], after.json()["plant"], edge.json()["plant"]), ("D", "A", "A"))
        d_photo = PlantPhoto.objects.get(plant=self.plants["D"])
        self.assertIn(f"photos/{self.owner.pk}/D/", d_photo.image.name)

    def test_no_period_uses_current_link(self):
        res = self.post(jpg(), taken_at="2026-01-01T12:00:00")  # 연결 기록이 없으면 지금 연결(예전 동작)
        self.assertEqual(res.json()["plant"], "D")

    def test_unlinked_time_refused(self):
        """찍은 시각에 그 채널에 연결된 화분이 없으면 400(다른 화분에 잘못 붙이지 않음)."""
        self.client.force_login(self.owner)
        data = {f"ch{ch}": self.plants[s].pk for ch, s in zip(range(1, 4), "ABC")}
        self.client.post(f"/devices/{self.device.pk}/channels/", {**data, "ch4": ""})  # 지금부터 ch4 연결 풀기
        self.client.logout()
        res = self.post(jpg(), taken_at=(timezone.localtime() + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S"))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.post(jpg(), taken_at="2026-01-01T12:00:00").json()["plant"], "D")  # 푼 전 시각은 D

    # 하루 GIF: 그날 대표 사진에 붙고, 목록은 대표 사진·패널은 GIF
    def test_daily_gif_needs_daily_photo_first(self):
        res = self.post(gif(), kind="daily_gif")
        self.assertEqual(res.status_code, 400)

    def test_daily_gif_attached_to_that_days_photo(self):
        self.post(jpg(), taken_at="2026-11-23T12:00:00")
        self.post(jpg(), taken_at="2026-11-24T12:00:00")
        res = self.post(gif(5), kind="daily_gif", taken_at="2026-11-24T12:00:00")
        self.assertEqual(res.status_code, 201)
        self.assertFalse(res.json()["replaced"])
        photos = {timezone.localtime(p.taken_at).day: p for p in PlantPhoto.objects.filter(source="pi_daily")}
        self.assertFalse(photos[23].animation)
        self.assertTrue(photos[24].animation.name.startswith(f"photos/{self.owner.pk}/D/"))
        with Image.open(photos[24].animation.path) as img:
            self.assertEqual((img.format, img.n_frames), ("GIF", 5))
        # 다시 보내면 바꿔 넣음
        self.assertTrue(self.post(gif(2), kind="daily_gif", taken_at="2026-11-24T12:00:00").json()["replaced"])
        self.assertEqual(PlantPhoto.objects.filter(source="pi_daily").count(), 2)

    def test_daily_gif_must_be_gif(self):
        self.post(jpg())
        self.assertEqual(self.post(jpg(), kind="daily_gif").status_code, 400)

    def test_list_shows_photo_panel_shows_gif(self):
        self.post(jpg())
        self.post(gif(), kind="daily_gif")
        photo = PlantPhoto.objects.get(source="pi_daily")
        self.client.force_login(self.owner)
        page = self.client.get("/photos/")
        self.assertContains(page, f"/photos/{photo.pk}/file/")
        self.assertContains(page, "photo-thumb__badge")
        panel = self.client.get(f"/photos/{photo.pk}/panel/")
        self.assertContains(panel, f"/photos/{photo.pk}/gif/")
        self.assertContains(panel, "대표 사진 크게 보기")
        res = self.client.get(f"/photos/{photo.pk}/gif/")
        self.assertEqual((res.status_code, res["Content-Type"]), (200, "image/gif"))
        res.close()
        # 다른 사람은 볼 수 없다
        other = User.objects.create_user("other", password="plant-pass-77")
        Profile.objects.create(user=other, crop=Crop.objects.get(slug="tomato"), onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        self.client.force_login(other)
        self.assertEqual(self.client.get(f"/photos/{photo.pk}/gif/").status_code, 404)

    def test_photo_without_gif_unchanged(self):
        self.post(jpg())
        photo = PlantPhoto.objects.get()
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get("/photos/"), "photo-thumb__badge")
        self.assertNotContains(self.client.get(f"/photos/{photo.pk}/panel/"), "/gif/")
        self.assertEqual(self.client.get(f"/photos/{photo.pk}/gif/").status_code, 404)

    def test_deleting_photo_removes_gif_file(self):
        self.post(jpg())
        self.post(gif(), kind="daily_gif")
        photo = PlantPhoto.objects.get(source="pi_daily")
        path = photo.animation.path
        self.client.force_login(self.owner)
        self.client.post(f"/photos/{photo.pk}/delete/")
        self.assertFalse(PlantPhoto.objects.filter(pk=photo.pk).exists())
        self.assertFalse(os.path.exists(path))

    def test_replaced_gif_and_replaced_daily_files_deleted_after_commit(self):
        self.post(jpg())
        self.post(gif(), kind="daily_gif")
        first = PlantPhoto.objects.get().animation.path
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.post(gif(2), kind="daily_gif")
        self.assertTrue(os.path.exists(first))  # 확정되기 전에는 남아 있다
        for callback in callbacks:
            callback()
        self.assertFalse(os.path.exists(first))  # 바꿔 넣은 예전 GIF
        second = PlantPhoto.objects.get().animation.path
        self.assertTrue(os.path.exists(second))
        with self.captureOnCommitCallbacks(execute=True):
            self.post(jpg((10, 10, 10)), taken_at="2026-11-23T12:30:00")  # 같은 날 대표 사진을 다시 보내면
        self.assertFalse(os.path.exists(second))  # 그 사진에 붙어 있던 GIF도 함께 지움
        self.assertFalse(PlantPhoto.objects.get().animation)

    def test_replaced_file_deleted_only_after_commit(self):
        self.post(jpg())
        old = PlantPhoto.objects.get()
        path = old.image.path
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.post(jpg((10, 10, 10)), taken_at="2026-11-23T12:30:00")
        self.assertTrue(os.path.exists(path))  # 저장이 확정되기 전에는 파일이 남아 있다
        for callback in callbacks:
            callback()
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(PlantPhoto.objects.get().image.path))
