"""화분 완전 삭제: 주인만, POST·CSRF, 함께 지워지는 기록, 기기 채널 해제, 사진 파일 삭제."""

import shutil
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db.models.deletion import Collector
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from advisor.models import ChatMessage, ChatUsage
from alerts.models import AlertLog, UserSetting
from diary.models import DiaryEntry
from plants.devices import save_rows
from plants.models import (
    Crop, DeviceChannel, DeviceReading, Plant, PlantPhoto, SensorDevice, SensorReading, Task, TodoCheck,
)
from plants.removal import plant_delete_counts
from plants.services import OFFLINE, plant_status

User = get_user_model()
MEDIA = tempfile.mkdtemp(prefix="fire_media_delete_")
CALIBRATION = {1: (590, 269), 2: (578, 252), 3: (577, 248), 4: (571, 216)}


def local_str(dt):
    return timezone.localtime(dt).replace(tzinfo=None, microsecond=0).isoformat()


def device_row(when):
    return {"time": local_str(when), "soil1": 400, "soil2": 400, "soil3": "", "soil4": "", "light": 900,
            "temp": 24, "hum": 50, "n_samples": 1, "note": ""}


@override_settings(MEDIA_ROOT=MEDIA, SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, ALERT_EMAIL_ASYNC=False)
class PlantDeleteTests(TestCase):
    fixtures = ["crops"]

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(MEDIA, ignore_errors=True)  # 테스트마다 사용자 번호가 다시 쓰여 사진 폴더가 겹치지 않게
        self.tomato = Crop.objects.get(slug="tomato")
        self.me = self.make_user("8jo")
        self.other = self.make_user("이웃")
        self.a = Plant.objects.create(owner=self.me, slot="A", crop=self.tomato, name="토토")
        self.b = Plant.objects.create(owner=self.me, slot="B", crop=self.tomato, name="토순")
        self.theirs = Plant.objects.create(owner=self.other, slot="A", crop=self.tomato, name="남의토토")
        self.client.force_login(self.me)

    def make_user(self, name):
        user = User.objects.create_user(name, email=f"{len(name)}@example.com", password="plant-pass-77")
        Profile.objects.create(user=user, crop=self.tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        UserSetting.objects.create(user=user)
        return user

    def fill(self, plant, photo=True):
        """화분 하나에 기록을 종류별로 넣는다."""
        owner = plant.owner
        now = timezone.now()
        for h in (2, 1):
            SensorReading.objects.create(plant=plant, measured_at=now - timedelta(hours=h), moisture=50, light=10, temp=22, humidity=55)
        DiaryEntry.objects.create(owner=owner, plant=plant, content="물을 줬다")
        DiaryEntry.objects.create(owner=owner, plant=plant, content="자동 기록", is_auto=True)
        AlertLog.objects.create(plant=plant, kind="water", message="목이 말라요")
        Task.objects.create(owner=owner, plant=plant, title="분갈이", due_date=timezone.localdate())
        ChatMessage.objects.create(owner=owner, plant=plant, role="user", content="물 줘도 돼?")
        ChatMessage.objects.create(owner=owner, plant=plant, role="assistant", content="네")
        TodoCheck.objects.create(owner=owner, date=timezone.localdate(), key=f"water:{plant.slot}")
        if photo:
            p = PlantPhoto(plant=plant)
            p.image.save("leaf.jpg", ContentFile(b"jpeg-bytes"), save=True)
            return p

    def delete(self, plant, client=None):
        with self.captureOnCommitCallbacks(execute=True):
            return (client or self.client).post(f"/plants/{plant.pk}/delete/")

    # 권한
    def test_owner_deletes_and_goes_home_with_message(self):
        response = self.delete(self.a)
        self.assertRedirects(response, "/home/", fetch_redirect_response=False)
        self.assertFalse(Plant.objects.filter(pk=self.a.pk).exists())
        page = self.client.get("/home/")
        self.assertContains(page, "토토와 기록을 모두 지웠어요.")

    def test_other_users_plant_404_and_kept(self):
        self.fill(self.theirs, photo=False)
        response = self.delete(self.theirs)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Plant.objects.filter(pk=self.theirs.pk).exists())
        self.assertEqual(plant_delete_counts(self.theirs)["readings"], 2)
        self.assertEqual(self.client.post("/plants/999999/delete/").status_code, 404)

    def test_get_not_allowed_and_logged_out_redirect(self):
        self.assertEqual(self.client.get(f"/plants/{self.a.pk}/delete/").status_code, 405)
        self.client.logout()
        response = self.client.post(f"/plants/{self.a.pk}/delete/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/start/"))
        self.assertTrue(Plant.objects.filter(pk=self.a.pk).exists())

    def test_csrf_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.me)
        self.assertEqual(client.post(f"/plants/{self.a.pk}/delete/").status_code, 403)
        self.assertTrue(Plant.objects.filter(pk=self.a.pk).exists())

    # 함께 지워지는 기록
    def test_cascade_deletes_everything_of_that_plant_only(self):
        self.fill(self.a)
        self.fill(self.b)
        self.fill(self.theirs, photo=False)
        ChatUsage.objects.create(owner=self.me, date=timezone.localdate(), count=3)
        before_b = plant_delete_counts(self.b)

        self.delete(self.a)

        self.assertEqual(SensorReading.objects.filter(plant_id=self.a.pk).count(), 0)
        self.assertEqual(AlertLog.objects.filter(plant_id=self.a.pk).count(), 0)
        self.assertEqual(PlantPhoto.objects.filter(plant_id=self.a.pk).count(), 0)
        self.assertEqual(ChatMessage.objects.filter(plant_id=self.a.pk).count(), 0)
        # SET_NULL이라 저절로 남을 뻔한 일기·할 일도 지운다(화분 없는 기록이 남지 않는다)
        self.assertEqual(DiaryEntry.objects.filter(owner=self.me).count(), 2)
        self.assertFalse(DiaryEntry.objects.filter(plant__isnull=True).exists())
        self.assertEqual(Task.objects.filter(owner=self.me).count(), 1)
        self.assertFalse(Task.objects.filter(plant__isnull=True).exists())
        self.assertEqual(set(TodoCheck.objects.filter(owner=self.me).values_list("key", flat=True)), {"water:B"})
        # 다른 화분·다른 사람·하루 질문 수는 그대로
        self.assertEqual(plant_delete_counts(self.b), before_b)
        self.assertEqual(plant_delete_counts(self.theirs)["diary"], 2)
        self.assertTrue(TodoCheck.objects.filter(owner=self.other, key="water:A").exists())
        self.assertEqual(ChatUsage.objects.get(owner=self.me).count, 3)

    def test_counts_match_what_is_actually_deleted(self):
        self.fill(self.a)
        from advisor.models import TalkMessage

        TalkMessage.objects.create(owner=self.me, plant=self.a, role="user", content="오늘 기분 어때?")
        counts = plant_delete_counts(self.a)
        self.assertEqual(counts, {"readings": 2, "diary": 2, "alerts": 1, "photos": 1, "tasks": 1, "chats": 2, "talks": 1, "plant_diaries": 0})
        collector = Collector(using="default")
        collector.collect([self.a])
        cascaded = {model._meta.label: len(objs) for model, objs in collector.data.items()}
        for qs in collector.fast_deletes:  # 시그널 없는 CASCADE는 바로 지우는 쿼리로 모인다
            cascaded[qs.model._meta.label] = cascaded.get(qs.model._meta.label, 0) + qs.count()
        self.assertEqual(cascaded["plants.SensorReading"], counts["readings"])
        self.assertEqual(cascaded["plants.PlantPhoto"], counts["photos"])
        self.assertEqual(cascaded["alerts.AlertLog"], counts["alerts"])
        self.assertEqual(cascaded["advisor.ChatMessage"], counts["chats"])
        self.assertEqual(cascaded["advisor.TalkMessage"], counts["talks"])
        totals = {m: m.objects.count() for m in (SensorReading, DiaryEntry, AlertLog, PlantPhoto, Task, ChatMessage, TalkMessage)}
        self.delete(self.a)
        gone = {m.__name__: totals[m] - m.objects.count() for m in totals}
        self.assertEqual(gone, {"SensorReading": 2, "DiaryEntry": 2, "AlertLog": 1, "PlantPhoto": 1, "Task": 1, "ChatMessage": 2, "TalkMessage": 1})

    def test_panel_shows_counts_and_warning(self):
        self.fill(self.a)
        for i in range(1200):
            SensorReading.objects.create(plant=self.a, measured_at=timezone.now() - timedelta(days=3, minutes=i), moisture=50)
        panel = self.client.get(f"/plants/{self.a.pk}/panel/")
        self.assertContains(panel, "화분 삭제")
        self.assertContains(panel, "센서 기록 <b>1,202</b>개", html=False)
        self.assertContains(panel, "일기 <b>2</b>개")
        self.assertContains(panel, "알림 <b>1</b>개")
        self.assertContains(panel, "사진 <b>1</b>장")
        self.assertContains(panel, "할 일 <b>1</b>개")
        self.assertContains(panel, "상담 기록 <b>2</b>개")
        self.assertContains(panel, "지운 데이터는 되돌릴 수 없어요")
        self.assertContains(panel, f'action="/plants/{self.a.pk}/delete/"')
        self.assertContains(panel, "토토를 정말 지울까요?")
        self.assertContains(panel, "csrfmiddlewaretoken")

    # 사진 파일
    def test_photo_files_removed_with_empty_folder(self):
        photo = self.fill(self.a)
        path = Path(photo.image.path)
        self.assertTrue(path.exists())
        self.delete(self.a)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())  # media/photos/<사용자>/A/ 빈 폴더도 정리
        other = self.fill(self.b)
        self.assertTrue(Path(other.image.path).exists())  # 다른 화분 사진은 그대로

    def test_daily_gif_file_removed_with_plant(self):
        photo = self.fill(self.a)
        photo.source = "pi_daily"
        photo.animation.save("day.gif", ContentFile(b"gif-bytes"), save=True)
        gif_path = Path(photo.animation.path)
        self.assertTrue(gif_path.exists())
        self.delete(self.a)
        self.assertFalse(gif_path.exists())
        self.assertFalse(Path(photo.image.path).exists())
        self.assertFalse(gif_path.parent.exists())

    def test_missing_photo_file_does_not_break_delete(self):
        photo = self.fill(self.a)
        Path(photo.image.path).unlink()
        response = self.delete(self.a)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Plant.objects.filter(pk=self.a.pk).exists())

    def test_files_kept_if_delete_rolls_back(self):
        """DB 삭제가 확정되지 않으면 파일도 지우지 않는다(on_commit)."""
        photo = self.fill(self.a)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.client.post(f"/plants/{self.a.pk}/delete/")
        self.assertEqual(len(callbacks), 1)
        self.assertTrue(Path(photo.image.path).exists())

    # 마지막 화분
    def test_delete_last_plant_home_still_works(self):
        self.delete(self.a)
        self.delete(self.b)
        self.assertFalse(Plant.objects.filter(owner=self.me).exists())
        for url in ("/home/", "/plants/", "/graph/", "/photos/", "/diary/", "/alerts/", "/devices/", "/tasks/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_new_plant_in_same_slot_starts_clean(self):
        self.fill(self.a, photo=False)
        self.delete(self.a)
        self.client.post("/plants/add/", {"crop": self.tomato.pk, "name": "새토토"})
        new = Plant.objects.get(owner=self.me, slot="A")
        self.assertEqual(plant_delete_counts(new), {k: 0 for k in plant_delete_counts(new)})
        self.assertFalse(TodoCheck.objects.filter(owner=self.me, key="water:A").exists())


@override_settings(SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None, ALERT_EMAIL_ASYNC=False)
class PlantDeleteDeviceTests(TestCase):
    """기기 채널에 연결된 화분 삭제: 연결만 풀리고, 원시값은 남고, 다른 화분은 그대로."""

    fixtures = ["crops"]

    def setUp(self):
        tomato = Crop.objects.get(slug="tomato")
        self.tomato = tomato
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
        now = timezone.now()
        save_rows(self.device, [(i, device_row(now - timedelta(hours=h))) for i, h in enumerate([5, 4, 3])])
        call_command("check_sensors", stdout=StringIO())  # A·B 센서 점검 알림이 열린 상태

    def test_panel_mentions_channel(self):
        panel = self.client.get(f"/plants/{self.a.pk}/panel/")
        self.assertContains(panel, "soil1")
        self.assertContains(panel, "연결이 풀려요")

    def test_delete_unlinks_channel_keeps_raw_and_other_plant(self):
        raw = DeviceReading.objects.count()
        b_readings = SensorReading.objects.filter(plant=self.b).count()
        b_alert = AlertLog.objects.get(plant=self.b, kind="sensor", resolved_at__isnull=True)
        self.assertEqual(SensorReading.objects.filter(plant=self.a).count(), 3)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/plants/{self.a.pk}/delete/")

        ch1 = DeviceChannel.objects.get(device=self.device, channel=1)
        self.assertIsNone(ch1.plant_id)  # 채널 행은 남고 연결만 풀림
        self.assertEqual(DeviceReading.objects.count(), raw)  # 기기 원시값은 그대로
        self.assertEqual(SensorReading.objects.filter(plant=self.b).count(), b_readings)
        self.assertEqual(DeviceChannel.objects.get(channel=2).plant_id, self.b.pk)
        b_alert.refresh_from_db()
        self.assertIsNone(b_alert.resolved_at)
        self.assertEqual(plant_status(self.b).state, OFFLINE)

        # 이후 센서 점검·기기 수신이 지운 화분 때문에 깨지거나 알림을 만들지 않는다
        alerts = AlertLog.objects.count()
        call_command("check_sensors", stdout=StringIO())
        self.assertEqual(AlertLog.objects.count(), alerts)
        save_rows(self.device, [(0, device_row(timezone.now()))])
        self.assertEqual(SensorReading.objects.filter(plant_id=self.a.pk).count(), 0)
        self.assertEqual(DeviceReading.objects.count(), raw + 1)

    def test_link_new_plant_to_freed_channel(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/plants/{self.a.pk}/delete/")
        c = Plant.objects.create(owner=self.me, slot="C", crop=self.tomato, name="토리")
        self.client.post(f"/devices/{self.device.pk}/channels/", {"ch1": c.pk, "ch2": self.b.pk, "ch3": "", "ch4": ""})
        self.assertEqual(DeviceChannel.objects.get(channel=1).plant_id, c.pk)
        # 지운 화분 시절 값은 새 화분으로 넘어가지 않는다(연결 기록). 연결한 뒤 값부터 들어감.
        self.assertEqual(SensorReading.objects.filter(plant=c).count(), 0)
        save_rows(self.device, [(0, device_row(timezone.now() + timedelta(minutes=1)))])
        self.assertEqual(SensorReading.objects.filter(plant=c).count(), 1)
