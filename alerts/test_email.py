"""이메일 알림: 가입 이메일 칸, 이메일 없는 기존 계정, 알림 설정의 이메일·테스트 메일, 알림 메일 발송, 발송 실패 시 수신 API."""

import json
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.mail.backends.base import BaseEmailBackend
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from alerts import emails
from alerts.models import AlertLog, UserSetting
from plants.models import Crop, DeviceChannel, DeviceReading, Plant, SensorDevice, SensorReading

User = get_user_model()
ADDRESS = "sprout-owner@example.com"
DEVICE_KEY = "test-device-key"
CALIBRATION = {1: (590, 269), 2: (578, 252), 3: (577, 248), 4: (571, 216)}


class BrokenBackend(BaseEmailBackend):
    """메일 서버 오류 흉내. 오류 문장에 주소를 넣어 로그에 새지 않는지 본다."""

    def send_messages(self, email_messages):
        raise OSError(f"mail server refused {email_messages[0].to[0]}")


class BrokenConnectionBackend(BaseEmailBackend):
    def __init__(self, *args, **kwargs):
        raise OSError("cannot connect")


def make_user(name, email="", **setting):
    tomato = Crop.objects.get(slug="tomato")
    user = User.objects.create_user(name, email=email, password="plant-pass-77")
    Profile.objects.create(user=user, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
    UserSetting.objects.create(user=user, **setting)
    return user


class SignupEmailTests(TestCase):
    fixtures = ["crops"]

    def signup(self, **extra):
        data = {"nickname": "새싹", "password": "plant-pass-77", "email": ADDRESS}
        data.update(extra)
        return self.client.post("/start/signup/", data)

    def test_form_shows_email_field_and_note(self):
        page = self.client.get("/start/")
        self.assertContains(page, "알림 받을 이메일")
        self.assertContains(page, "이메일은 알림에만 사용해요.")
        self.assertContains(page, 'type="email"')

    def test_email_required(self):
        res = self.signup(email="")
        self.assertContains(res, "알림 받을 이메일을 입력해 주세요.")
        self.assertFalse(User.objects.exists())

    def test_email_format(self):
        for bad in ("plant", "plant@", "@example.com", "a b@example.com"):
            res = self.signup(email=bad)
            self.assertContains(res, "이메일 형식을 확인해 주세요.")
        self.assertFalse(User.objects.exists())

    def test_saves_email(self):
        self.assertRedirects(self.signup(email="  sprout@example.com "), "/start/")
        self.assertEqual(User.objects.get(username="새싹").email, "sprout@example.com")

    def test_duplicate_email_allowed_and_not_revealed(self):
        make_user("먼저가입", email=ADDRESS)
        res = self.signup()
        self.assertRedirects(res, "/start/")
        self.assertEqual(User.objects.filter(email=ADDRESS).count(), 2)


class ExistingAccountTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        self.user = make_user("예전계정")  # 이메일 칸이 생기기 전 계정
        Plant.objects.create(owner=self.user, slot="A", crop=Crop.objects.get(slug="tomato"), name="토토")

    def test_login_without_email(self):
        res = self.client.post("/start/login/", {"nickname": "예전계정", "password": "plant-pass-77"})
        self.assertRedirects(res, "/start/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/home/").status_code, 200)

    def test_prompt_on_home_and_settings(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/home/"), "알림을 받으려면 이메일을 입력해 주세요.")
        self.assertContains(self.client.get("/alerts/"), "알림을 받으려면 이메일을 입력해 주세요.")

    def test_later_hides_only_home_for_this_session(self):
        self.client.force_login(self.user)
        res = self.client.post("/alerts/email/later/")
        self.assertRedirects(res, "/home/")
        self.assertNotContains(self.client.get("/home/"), "알림을 받으려면 이메일을 입력해 주세요.")
        self.assertContains(self.client.get("/alerts/"), "알림을 받으려면 이메일을 입력해 주세요.")
        # 다시 로그인하면(새 세션) 다시 보인다
        self.client.logout()
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/home/"), "알림을 받으려면 이메일을 입력해 주세요.")

    def test_save_email_on_settings(self):
        self.client.force_login(self.user)
        res = self.client.post("/alerts/email/", {"email": "nope"})
        self.assertContains(res, "이메일 형식을 확인해 주세요.")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "")

        res = self.client.post("/alerts/email/", {"email": ADDRESS}, follow=True)
        self.assertContains(res, "알림 받을 이메일을 저장했어요.")
        self.assertNotContains(res, "알림을 받으려면 이메일을 입력해 주세요.")
        self.assertContains(res, f'value="{ADDRESS}"')
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, ADDRESS)
        self.assertNotContains(self.client.get("/home/"), "알림을 받으려면 이메일을 입력해 주세요.")

    def test_save_email_changes_only_my_account(self):
        other = make_user("친구", email="friend@example.com")
        self.client.force_login(self.user)
        self.client.post("/alerts/email/", {"email": ADDRESS, "user": other.pk})
        other.refresh_from_db()
        self.assertEqual(other.email, "friend@example.com")

    def test_email_pages_need_login(self):
        for url in ("/alerts/email/", "/alerts/test-email/", "/alerts/email/later/"):
            res = self.client.post(url, {"email": ADDRESS})
            self.assertEqual(res.status_code, 302)
            self.assertNotIn("/home/", res.url)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "")

    def test_settings_page_has_no_channel_radio(self):
        self.client.force_login(self.user)
        page = self.client.get("/alerts/")
        self.assertNotContains(page, 'name="channel"')
        self.assertNotContains(page, "텔레그램")
        self.assertNotContains(page, "카카오톡")
        self.assertNotContains(page, "챗봇")


@override_settings(EMAIL_HOST="smtp.example.com")  # 메일 서버 설정이 있는 경우(테스트 백엔드는 locmem)
class TestEmailTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        cache.clear()
        self.user = make_user("새싹", email=ADDRESS)
        self.client.force_login(self.user)

    def tearDown(self):
        cache.clear()

    def test_sends_to_my_address(self):
        res = self.client.post("/alerts/test-email/", follow=True)
        self.assertContains(res, "테스트 메일을 보냈어요.")
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, [ADDRESS])
        self.assertEqual(sent.subject, "[심어스] 테스트 메일이에요")
        self.assertTrue(sent.from_email.startswith("심어스 <"))

    @override_settings(EMAIL_HOST="")
    def test_not_configured_says_so_without_success(self):
        res = self.client.post("/alerts/test-email/", follow=True)
        self.assertContains(res, "메일 발송이 아직 설정되지 않았어요")
        self.assertNotContains(res, "테스트 메일을 보냈어요")
        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(emails.test_email_block_reason(self.user))  # 횟수에도 세지 않음

    def test_button_only_with_email(self):
        self.assertContains(self.client.get("/alerts/"), "테스트 메일 보내기")
        self.user.email = ""
        self.user.save()
        self.assertNotContains(self.client.get("/alerts/"), "테스트 메일 보내기")
        res = self.client.post("/alerts/test-email/", follow=True)
        self.assertContains(res, "알림 받을 이메일을 먼저 저장해 주세요.")
        self.assertEqual(len(mail.outbox), 0)

    def test_once_per_minute(self):
        self.client.post("/alerts/test-email/")
        res = self.client.post("/alerts/test-email/", follow=True)
        self.assertContains(res, "1분에 한 번")
        self.assertEqual(len(mail.outbox), 1)

    def test_daily_limit_5(self):
        start = timezone.now().replace(hour=3, minute=0)  # 서울 같은 날 안에서
        for i in range(5):
            now = start + timedelta(minutes=2 * i)
            self.assertIsNone(emails.test_email_block_reason(self.user, now))
            self.assertTrue(emails.send_test_email(self.user, now))
        later = start + timedelta(minutes=30)
        self.assertIn("하루 5통", emails.test_email_block_reason(self.user, later))
        self.assertEqual(len(mail.outbox), 5)
        tomorrow = start + timedelta(days=1)
        self.assertIsNone(emails.test_email_block_reason(self.user, tomorrow))

    @override_settings(EMAIL_BACKEND="alerts.test_email.BrokenBackend")
    def test_failure_message_counts_and_no_address_in_log(self):
        with self.assertLogs("alerts.email", "WARNING") as logs:
            res = self.client.post("/alerts/test-email/", follow=True)
        self.assertContains(res, "메일을 보내지 못했어요.")
        self.assertNotIn(ADDRESS, "\n".join(logs.output))
        res = self.client.post("/alerts/test-email/", follow=True)
        self.assertContains(res, "1분에 한 번")  # 실패도 횟수에 센다


@override_settings(ALERT_EMAIL_ASYNC=False, PUBLIC_BASE_URL="")
class AlertEmailTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        self.tomato = Crop.objects.get(slug="tomato")
        self.user = make_user("새싹", email=ADDRESS)
        self.plant = Plant.objects.create(owner=self.user, slot="A", crop=self.tomato, name="토토")

    def post(self, plant=None, **values):
        plant = plant or self.plant
        body = {"moisture": 50, "light": 10, "temp": 22, "humidity": 55, **values}
        return self.client.post(
            "/api/readings/", data=json.dumps(body), content_type="application/json", HTTP_X_API_KEY=plant.api_key
        )

    def test_water_alert_mail(self):
        res = self.post(moisture=12)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, [ADDRESS])
        self.assertEqual(sent.subject, "[심어스] 토토가 목이 말라요")
        alert = AlertLog.objects.get(kind="water")
        self.assertEqual(sent.body, f"{alert.message}\n\n알림 설정에서 끌 수 있어요.")

    @override_settings(PUBLIC_BASE_URL="https://plant.example.com")
    def test_body_links_when_public_url(self):
        self.post(moisture=12)
        body = mail.outbox[0].body
        self.assertIn("내 화분 보기: https://plant.example.com/home/", body)
        self.assertIn("알림 설정에서 끌 수 있어요: https://plant.example.com/alerts/", body)

    def test_subject_josa_and_unnamed_plant(self):
        b = Plant.objects.create(owner=self.user, slot="B", crop=self.tomato, name="바질콩")
        self.post(plant=b, moisture=12)
        self.assertEqual(mail.outbox[0].subject, "[심어스] 바질콩이 목이 말라요")
        c = Plant.objects.create(owner=self.user, slot="C", crop=self.tomato)
        self.post(plant=c, moisture=12)
        self.assertEqual(mail.outbox[1].subject, "[심어스] C 화분이 목이 말라요")

    def test_open_alert_not_mailed_again(self):
        self.post(moisture=12)
        self.post(moisture=10)
        self.assertEqual(len(mail.outbox), 1)
        self.post(moisture=60)
        self.post(moisture=60)  # 30분 중앙값이 해제 기준을 넘어 해결
        self.assertIsNotNone(AlertLog.objects.get(kind="water").resolved_at)
        self.post(moisture=11)
        self.post(moisture=11)
        self.post(moisture=11)  # 다시 부족 → 6시간 안이라 같은 알림을 다시 열고 메일은 다시 안 보냄
        self.assertEqual(AlertLog.objects.filter(kind="water").count(), 1)
        self.assertIsNone(AlertLog.objects.get(kind="water").resolved_at)
        self.assertEqual(len(mail.outbox), 1)

    def test_setting_off_no_mail(self):
        UserSetting.objects.filter(user=self.user).update(notify_water=False)
        self.post(moisture=12)
        self.assertEqual(len(mail.outbox), 0)

    def test_no_email_no_mail_but_alert_kept(self):
        self.user.email = ""
        self.user.save()
        self.post(moisture=12)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(AlertLog.objects.filter(kind="water").exists())

    def test_demo_plant_no_mail(self):
        self.plant.is_demo = True
        self.plant.save()
        self.post(moisture=12)
        self.assertEqual(len(mail.outbox), 0)

    def test_light_alert_mail(self):
        day = timezone.localtime(timezone.now()).replace(hour=13, minute=0, second=0, microsecond=0) - timedelta(days=1)
        SensorReading.objects.create(plant=self.plant, measured_at=day, moisture=50, light=2, temp=22, humidity=55)
        reading = SensorReading.objects.create(
            plant=self.plant, measured_at=day.replace(hour=18, minute=5), moisture=50, light=0, temp=22, humidity=55
        )
        from alerts.services import process_reading

        emails.send_alert_emails(process_reading(reading))
        self.assertEqual(mail.outbox[0].subject, "[심어스] 토토가 햇빛이 부족해요")
        self.assertIn("lux", mail.outbox[0].body)

    def test_sensor_alert_mail_from_other_plant_on_api(self):
        b = Plant.objects.create(owner=self.user, slot="B", crop=self.tomato, name="토순")
        SensorReading.objects.create(
            plant=b, measured_at=timezone.now() - timedelta(hours=26), moisture=50, light=10, temp=22, humidity=55
        )
        self.post()
        self.assertEqual([m.subject for m in mail.outbox], ["[심어스] 토순이 센서 연결을 확인해 주세요"])

    def test_check_sensors_command_mails(self):
        SensorReading.objects.create(
            plant=self.plant, measured_at=timezone.now() - timedelta(hours=30), moisture=50, light=10, temp=22, humidity=55
        )
        with override_settings(ALERT_EMAIL_ASYNC=True):  # 명령은 설정과 관계없이 바로 보낸다
            call_command("check_sensors", stdout=StringIO())
        self.assertEqual([m.subject for m in mail.outbox], ["[심어스] 토토가 센서 연결을 확인해 주세요"])

    def test_seed_style_process_reading_alone_does_not_mail(self):
        """메일은 수신 API·check_sensors에서만. 알림을 만드는 함수만 부르면(seed_demo 등) 보내지 않는다."""
        from alerts.services import process_reading

        reading = SensorReading.objects.create(plant=self.plant, measured_at=timezone.now(), moisture=10, light=10, temp=22, humidity=55)
        self.assertTrue(process_reading(reading))
        self.assertEqual(len(mail.outbox), 0)

    def test_background_uses_thread(self):
        with mock.patch("alerts.emails.threading.Thread") as thread:
            with override_settings(ALERT_EMAIL_ASYNC=True):
                self.post(moisture=12)
        thread.assert_called_once()
        self.assertIs(thread.call_args.kwargs["target"], emails.deliver)
        self.assertTrue(thread.call_args.kwargs["daemon"])
        thread.return_value.start.assert_called_once()
        self.assertEqual(len(mail.outbox), 0)  # 실제 전송은 스레드에서

    def test_background_thread_really_sends(self):
        with override_settings(ALERT_EMAIL_ASYNC=True):
            emails.dispatch([emails.Outgoing(to=ADDRESS, subject="s", body="b", ref="t")])
        import threading

        for t in threading.enumerate():
            if t.name == "alert-email":
                t.join(5)
        self.assertEqual(len(mail.outbox), 1)


@override_settings(ALERT_EMAIL_ASYNC=False, PUBLIC_BASE_URL="")
class MailFailureDoesNotBreakApiTests(TestCase):
    """메일이 실패해도 수신 API는 저장하고 성공 응답(Pi는 200이 아니면 같은 값을 다시 보낸다)."""

    fixtures = ["crops"]

    def setUp(self):
        self.tomato = Crop.objects.get(slug="tomato")
        self.user = make_user("8jo", email=ADDRESS)
        self.plant = Plant.objects.create(owner=self.user, slot="A", crop=self.tomato, name="토토")

    def plant_post(self):
        body = {"moisture": 12, "light": 10, "temp": 22, "humidity": 55}
        return self.client.post(
            "/api/readings/", data=json.dumps(body), content_type="application/json", HTTP_X_API_KEY=self.plant.api_key
        )

    def device_post(self):
        device = SensorDevice.objects.create(device_id="pi-01", owner=self.user)
        device.set_key(DEVICE_KEY)
        DeviceChannel.objects.create(device=device, channel=1, plant=self.plant)
        now = timezone.localtime(timezone.now() - timedelta(minutes=1)).replace(tzinfo=None, microsecond=0).isoformat()
        row = {"time": now, "soil1": 590, "soil2": 450, "soil3": 450, "soil4": 450, "light": 900, "temp": 24.0, "hum": 50.0, "n_samples": 1}
        return self.client.post(
            "/api/readings", data=json.dumps({"device_id": "pi-01", "readings": [row]}),
            content_type="application/json", HTTP_X_API_KEY=DEVICE_KEY,
        )

    def check_logs(self, logs):
        text = "\n".join(logs.output)
        self.assertNotIn(ADDRESS, text)
        self.assertNotIn("흙이 많이 말랐어요", text)

    @override_settings(EMAIL_BACKEND="alerts.test_email.BrokenBackend")
    def test_plant_key_api_201_when_mail_fails(self):
        with self.assertLogs("alerts.email", "WARNING") as logs:
            res = self.plant_post()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(SensorReading.objects.count(), 1)
        self.assertTrue(AlertLog.objects.filter(kind="water").exists())
        self.assertIn("OSError", logs.output[0])
        self.check_logs(logs)

    @override_settings(EMAIL_BACKEND="alerts.test_email.BrokenBackend", SOIL_CALIBRATION=CALIBRATION, LIGHT_LUX_SINCE=None)
    def test_device_api_200_when_mail_fails(self):
        with self.assertLogs("alerts.email", "WARNING") as logs:
            res = self.device_post()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"saved": 1, "skipped": []})
        self.assertEqual(DeviceReading.objects.count(), 1)
        self.assertEqual(SensorReading.objects.get().moisture, 0)
        self.assertTrue(AlertLog.objects.filter(kind="water").exists())
        self.check_logs(logs)

    @override_settings(EMAIL_BACKEND="alerts.test_email.BrokenConnectionBackend")
    def test_connection_setup_failure(self):
        with self.assertLogs("alerts.email", "WARNING"):
            res = self.plant_post()
        self.assertEqual(res.status_code, 201)

    def test_unexpected_error_while_preparing(self):
        with mock.patch("alerts.emails.outgoing_for", side_effect=RuntimeError("boom")):
            with self.assertLogs("alerts.email", "WARNING"):
                res = self.plant_post()
        self.assertEqual(res.status_code, 201)
        with mock.patch("alerts.emails.dispatch", side_effect=RuntimeError("boom")):
            with self.assertLogs("alerts.email", "WARNING"):
                res = self.plant_post()  # 이미 열린 알림이라 새 알림은 없지만 호출 경로는 같다
        self.assertEqual(res.status_code, 201)
