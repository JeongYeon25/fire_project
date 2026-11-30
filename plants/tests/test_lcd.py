"""LCD 모드(?lcd=1)와 라즈베리파이 LCD 절전 화면용 API(GET /api/lcd/character)."""

import json

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import Profile
from plants.models import Crop, DeviceChannel, Plant, SensorDevice

User = get_user_model()
KEY = "test-device-key"


class LcdModeTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        self.user = User.objects.create_user("8jo", password="plant-pass-77")
        Profile.objects.create(
            user=self.user, crop=Crop.objects.get(slug="tomato"),
            onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now(),
        )
        self.client.force_login(self.user)

    def test_off_by_default(self):
        res = self.client.get("/home/")
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'class="is-lcd"')
        self.assertNotContains(res, "css/lcd.css")

    def test_lcd_1_turns_on_and_stays_on(self):
        res = self.client.get("/home/?lcd=1")
        self.assertContains(res, 'class="is-lcd"')
        self.assertContains(res, "css/lcd.css")
        # 다른 화면으로 옮겨도 이 브라우저는 계속 LCD 모드
        self.assertContains(self.client.get("/graph/"), 'class="is-lcd"')

    def test_lcd_0_turns_off(self):
        self.client.get("/home/?lcd=1")
        self.assertNotContains(self.client.get("/home/?lcd=0"), 'class="is-lcd"')
        self.assertNotContains(self.client.get("/home/"), 'class="is-lcd"')

    def login_again(self):
        res = self.client.post("/start/login/", {"nickname": "8jo", "password": "plant-pass-77"}, follow=True)
        self.assertEqual(res.redirect_chain[-1][0], "/home/")
        return res

    def test_logout_keeps_lcd_mode(self):
        """(가) ?lcd=1 → 로그아웃 → 로그인 화면·다시 로그인한 홈 모두 LCD 배치."""
        self.client.get("/home/?lcd=1")
        res = self.client.post("/logout/", follow=True)
        self.assertEqual(res.redirect_chain[-1][0], "/start/")
        self.assertContains(res, 'class="is-lcd"')
        self.assertContains(res, "css/lcd.css")
        self.assertNotIn("_auth_user_id", self.client.session)  # 로그아웃은 그대로 된다
        self.assertContains(self.login_again(), 'class="is-lcd"')

    def test_logout_keeps_lcd_off(self):
        """(나) ?lcd=0으로 끈 브라우저는 로그아웃 뒤에도 꺼진 채."""
        self.client.get("/home/?lcd=1")
        self.client.get("/home/?lcd=0")
        res = self.client.post("/logout/", follow=True)
        self.assertNotContains(res, 'class="is-lcd"')
        self.assertNotContains(self.login_again(), 'class="is-lcd"')
        # 처음부터 켜지 않은 브라우저도 마찬가지
        self.client.post("/logout/")
        self.assertNotIn("lcd_mode", self.client.session)

    def test_lcd_before_login_stays_after_login(self):
        """(다) 로그인 전에 /home/?lcd=1 → 로그인 화면으로 → 로그인 → 홈이 LCD 배치."""
        self.client.logout()
        res = self.client.get("/home/?lcd=1")
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res["Location"].startswith("/start/"))
        self.assertContains(self.client.get(res["Location"]), 'class="is-lcd"')
        self.assertContains(self.login_again(), 'class="is-lcd"')

    def test_lcd_menu_has_devices_but_no_logout(self):
        """(라) LCD 왼쪽 메뉴에 내 기기는 있고 로그아웃은 없다(로그아웃은 알림·설정 화면에서)."""
        html = self.client.get("/home/?lcd=1").content.decode()
        nav = html[html.index('<div class="nav"'):html.index('<div class="side__me"')] if '<div class="nav"' in html else None
        self.assertIsNotNone(nav, "사이드 메뉴를 찾지 못했어요")
        self.assertIn('href="/devices/"', nav)
        self.assertIn("내 기기", nav)
        self.assertNotIn("로그아웃", nav)
        self.assertNotIn("/logout/", nav)
        self.assertNotIn("nav__logout", html)
        css = open("static/css/lcd.css", encoding="utf-8").read()
        self.assertNotIn("nav__logout", css)
        self.assertNotIn(".nav a.nav__desktop { display: none", css)  # 내 기기를 숨기지 않는다
        self.assertIn('action="/logout/"', self.client.get("/alerts/").content.decode())  # 알림·설정 화면에는 있다

    def test_other_browser_not_affected(self):
        self.client.get("/home/?lcd=1")
        other = self.client_class()
        other.force_login(self.user)
        self.assertNotContains(other.get("/home/"), 'class="is-lcd"')


class LcdCharacterApiTests(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        self.owner = User.objects.create_user("8jo", password="plant-pass-77")
        self.profile = Profile.objects.create(
            user=self.owner, crop=Crop.objects.get(slug="strawberry"),
            onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now(),
        )
        SensorDevice.objects.create(device_id="pi-01", owner=self.owner).set_key(KEY)

    def get(self, key=KEY):
        headers = {"HTTP_X_API_KEY": key} if key is not None else {}
        return self.client.get("/api/lcd/character", **headers)

    def test_needs_device_key(self):
        self.assertEqual(self.get(key=None).status_code, 401)
        self.assertEqual(self.get(key="wrong").status_code, 401)

    def test_returns_owner_crop_and_images(self):
        res = self.get()
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["crop"], "strawberry")
        self.assertEqual(data["crop_name"], "딸기")
        for state in ("happy", "dark", "angry", "ok"):
            self.assertIn(state, data["images"])
            self.assertTrue(data["images"][state].startswith("http://testserver/static/characters/strawberry_"))

    def test_follows_crop_change_on_web(self):
        self.profile.crop = Crop.objects.get(slug="basil")
        self.profile.save()
        self.assertEqual(self.get().json()["crop"], "basil")

    def test_slash_also_works(self):
        res = self.client.get("/api/lcd/character/", HTTP_X_API_KEY=KEY)
        self.assertEqual(res.status_code, 200)


class PiUploadUnaffectedTests(TestCase):
    """LCD 미들웨어가 모든 요청에서 세션을 읽어도 Pi 전송은 그대로: 200, 세션 쿠키(Set-Cookie) 없음."""

    fixtures = ["crops"]

    def setUp(self):
        owner = User.objects.create_user("8jo", password="plant-pass-77")
        tomato = Crop.objects.get(slug="tomato")
        Profile.objects.create(user=owner, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        self.device = SensorDevice.objects.create(device_id="pi-01", owner=owner)
        self.device.set_key(KEY)
        plant = Plant.objects.create(owner=owner, slot="A", crop=tomato)
        DeviceChannel.objects.create(device=self.device, channel=1, plant=plant)
        self.now = timezone.localtime().strftime("%Y-%m-%dT%H:%M:%S")

    def post(self, path, body):
        return Client().post(path, data=json.dumps(body), content_type="application/json", HTTP_X_API_KEY=KEY)

    def assert_no_cookie(self, res):
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("Set-Cookie", res.headers)
        self.assertEqual(len(res.cookies), 0)

    def test_readings_200_without_cookie(self):
        row = {"time": self.now, "soil1": 400, "soil2": "", "soil3": "", "soil4": "", "light": 900,
               "temp": 24, "hum": 50, "n_samples": 1, "note": ""}
        res = self.post("/api/readings", {"device_id": "pi-01", "readings": [row]})
        self.assert_no_cookie(res)
        self.assertEqual(res.json()["saved"], 1)

    def test_visits_200_without_cookie(self):
        res = self.post("/api/visits", {"device_id": "pi-01", "visits": [{"time": self.now}]})
        self.assert_no_cookie(res)
        self.assertEqual(res.json()["saved"], 1)
