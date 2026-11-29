"""기기 연결 코드: 파이 start → 웹에서 코드+화분 입력 → 파이 poll → 파이가 만든 키로 바로 전송.

하드웨어 담당 변경안(261128)의 테스트 9개를 현재 코드에 맞게 옮기고, 채널 연결이 '내 기기' 연결과 같게 동작하는지와
보안 보강(시작 횟수·대기 코드 상한·IP별 틀린 코드 제한·만료 정리·로그)을 더 확인한다.
"""

import hashlib
import json
import logging
import secrets
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import Profile
from plants.devices import set_soil_calibration, soil_percent
from plants.models import ChannelPeriod, Crop, DeviceChannel, PairingCode, Plant, SensorDevice, SensorReading
from plants.removal import delete_plant
from plants.transfer import transfer_plant

User = get_user_model()


def new_pi(channel=4, name="raspberrypi"):
    """파이가 하는 일 흉내: 키·token을 스스로 만든다."""
    key = secrets.token_urlsafe(32)
    token = secrets.token_urlsafe(24)
    body = {"key_hash": hashlib.sha256(key.encode()).hexdigest(), "key_prefix": key[:6],
            "token": token, "channel": channel, "name": name}
    return key, token, body


def row(at, soil4=400, soil1=None):
    return {"time": timezone.localtime(at).replace(tzinfo=None, microsecond=0).isoformat(),
            "soil1": soil1, "soil2": None, "soil3": None, "soil4": soil4, "light": 900.0,
            "temp": 24.0, "hum": 50.0, "n_samples": 1, "note": ""}


@override_settings(LIGHT_LUX_SINCE=None, CLIENT_IP_HEADER="")
class PairingBase(TestCase):
    fixtures = ["crops"]

    def setUp(self):
        cache.clear()
        self.tomato = Crop.objects.get(slug="tomato")
        self.user = self.make_user("8jo")
        self.plant = Plant.objects.create(owner=self.user, slot="A", crop=self.tomato, name="민주마토")

    def make_user(self, name):
        user = User.objects.create_user(name, password="plant-pass-77")
        Profile.objects.create(user=user, crop=self.tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
        return user

    def start(self, body, ip="127.0.0.1"):
        return self.client.post("/api/pair/start", json.dumps(body), content_type="application/json", REMOTE_ADDR=ip)

    def poll(self, token):
        return self.client.post("/api/pair/poll", json.dumps({"token": token}), content_type="application/json")

    def claim(self, code, plant=None, client=None, ip="127.0.0.1"):
        c = client or self.client
        return c.post("/devices/pair/", {"code": code, "plant": (plant or self.plant).pk}, REMOTE_ADDR=ip, follow=True)

    def login(self, user):
        client = self.client_class()
        client.force_login(user)
        return client

    def pair(self, channel=4, plant=None, name="raspberrypi"):
        """처음부터 끝까지 연결하고 (키, token, 기기)."""
        key, token, body = new_pi(channel=channel, name=name)
        code = self.start(body).json()["code"]
        self.claim(code, plant=plant, client=self.login(self.user))
        return key, token, SensorDevice.objects.get(key_hash=body["key_hash"])

    def send(self, device, key, rows):
        return self.client.post("/api/readings", json.dumps({"device_id": device.device_id, "readings": rows}),
                                content_type="application/json", HTTP_X_API_KEY=key)


class PairingTests(PairingBase):
    """변경안의 테스트 9개."""

    def test_full_flow(self):
        key, token, body = new_pi(channel=4)
        res = self.start(body)
        self.assertEqual(res.status_code, 201)
        code = res.json()["code"]
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(self.poll(token).json()["status"], "pending")

        self.client.force_login(self.user)
        page = self.claim(code[:3] + " " + code[3:])  # 띄어 써도 됨
        self.assertContains(page, "민주마토 화분에 연결했어요")

        done = self.poll(token).json()
        self.assertEqual(done["status"], "done")
        self.assertEqual((done["crop"], done["crop_name"], done["plant"]), ("tomato", "토마토", "민주마토"))
        device = SensorDevice.objects.get(device_id=done["device_id"])
        self.assertEqual(device.owner, self.user)
        self.assertEqual(SensorDevice.for_key(key), device)  # 파이가 만든 키가 그대로 기기 키
        link = DeviceChannel.objects.get(device=device, plant__isnull=False)
        self.assertEqual((link.channel, link.plant), (4, self.plant))

        # 키로 바로 일한다: LCD 캐릭터, 센서 전송
        self.assertEqual(self.client.get("/api/lcd/character", HTTP_X_API_KEY=key).json()["crop"], "tomato")
        res = self.send(device, key, [row(timezone.now())])
        self.assertEqual(res.json()["saved"], 1)
        self.assertEqual(SensorReading.objects.filter(plant=self.plant).count(), 1)

    def test_server_never_stores_raw_key(self):
        key, token, body = new_pi()
        self.start(body)
        pairing = PairingCode.objects.get()
        stored = json.dumps([pairing.key_hash, pairing.token_hash, pairing.code, pairing.hint_name, str(pairing)])
        self.assertNotIn(key, stored)
        self.assertNotIn(token, stored)
        self.assertNotIn(pairing.code, str(pairing))  # 관리자·로그 문자열에도 코드 없음

    def test_wrong_code_and_rate_limit(self):
        _, _, body = new_pi()
        code = self.start(body).json()["code"]
        wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
        self.client.force_login(self.user)
        for _ in range(10):
            self.claim(wrong)
        page = self.claim(code)  # 10번 틀린 뒤에는 맞는 코드도 막힘
        self.assertContains(page, "코드를 너무 많이 틀렸어요")
        self.assertEqual(SensorDevice.objects.count(), 0)
        cache.clear()
        self.claim(code)
        self.assertEqual(SensorDevice.objects.count(), 1)

    def test_expired_code(self):
        _, token, body = new_pi()
        code = self.start(body).json()["code"]
        PairingCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.client.force_login(self.user)
        self.assertContains(self.claim(code), "코드가 맞지 않거나 시간이 지났어요")
        self.assertEqual(SensorDevice.objects.count(), 0)
        self.assertEqual(self.poll(token).status_code, 410)

    def test_code_used_once(self):
        _, _, body = new_pi()
        code = self.start(body).json()["code"]
        self.client.force_login(self.user)
        self.claim(code)
        other = self.make_user("other")
        other_plant = Plant.objects.create(owner=other, slot="A", crop=Crop.objects.get(slug="basil"))
        self.claim(code, plant=other_plant, client=self.login(other))
        self.assertEqual(SensorDevice.objects.filter(owner=other).count(), 0)
        self.assertEqual(SensorDevice.objects.count(), 1)

    def test_plant_already_linked(self):
        old = SensorDevice.objects.create(device_id="pi-01", owner=self.user)
        DeviceChannel.objects.create(device=old, channel=4, plant=self.plant)
        _, token, body = new_pi()
        code = self.start(body).json()["code"]
        self.client.force_login(self.user)
        page = self.claim(code)
        self.assertContains(page, "이미 pi-01의 soil4에 연결돼 있어요")  # '내 기기' 채널 연결과 같은 문장
        self.assertEqual(SensorDevice.objects.count(), 1)
        self.assertEqual(self.poll(token).json()["status"], "pending")  # 코드는 쓰지 않은 채로 남는다

    def test_cannot_pick_someone_elses_plant(self):
        other = self.make_user("other")
        other_plant = Plant.objects.create(owner=other, slot="A", crop=Crop.objects.get(slug="basil"))
        _, _, body = new_pi()
        code = self.start(body).json()["code"]
        self.client.force_login(self.user)
        self.assertContains(self.claim(code, plant=other_plant), "내 화분 중에서 골라 주세요")
        self.assertEqual(SensorDevice.objects.count(), 0)

    def test_bad_start_requests(self):
        _, _, body = new_pi()
        self.assertEqual(self.start({**body, "key_hash": "xyz"}).status_code, 400)
        self.assertEqual(self.start({**body, "token": "short"}).status_code, 400)
        self.assertEqual(self.start({**body, "channel": 9}).status_code, 400)
        self.assertEqual(self.start({**body, "channel": True}).status_code, 400)
        self.assertEqual(self.client.post("/api/pair/start", "[]", content_type="application/json").status_code, 400)
        self.assertEqual(self.start(body).status_code, 201)
        self.assertEqual(self.start(body).status_code, 400)  # 같은 token 다시
        self.assertEqual(self.poll("nope-token").status_code, 404)
        self.assertEqual(self.client.get("/api/pair/start").status_code, 405)

    def test_devices_page_shows_pair_form(self):
        self.client.force_login(self.user)
        page = self.client.get("/devices/")
        self.assertContains(page, "연결 코드로 기기 연결")
        self.assertContains(page, 'name="code"')
        self.assertContains(page, "직접 등록 (키를 손으로 넣을 때)")
        self.assertContains(page, 'action="/devices/add/"')  # 기존 직접 등록 폼 그대로


class SameAsDeviceScreenTests(PairingBase):
    """채널 연결이 '내 기기' 화면 연결(DeviceChannelForm)과 같게 동작한다."""

    def test_period_recorded_like_device_screen(self):
        key, _, device = self.pair(channel=4)
        # 처음 연결은 기존 첫 연결과 같이 구간을 남기지 않는다(그 전 값도 이 화분 몫)
        self.assertFalse(ChannelPeriod.objects.filter(device=device).exists())
        self.send(device, key, [row(timezone.now() - timedelta(minutes=5))])

        # 내 기기 화면에서 다른 화분으로 바꾸면 연결 기록(ChannelPeriod)에 페어링한 화분 구간이 남는다
        other = Plant.objects.create(owner=self.user, slot="B", crop=self.tomato, name="토순")
        self.client.force_login(self.user)
        self.client.post(f"/devices/{device.pk}/channels/", {"ch4": other.pk})
        period = ChannelPeriod.objects.get(device=device, channel=4)
        self.assertEqual((period.plant, period.starts_at), (self.plant, None))
        self.assertEqual(SensorReading.objects.filter(plant=self.plant).count(), 1)  # 지난 값은 그대로
        self.send(device, key, [row(timezone.now() + timedelta(minutes=1))])
        self.assertEqual(SensorReading.objects.filter(plant=other).count(), 1)

    def test_values_before_first_link_follow_like_device_screen(self):
        """연결 직후 파이가 밀린 값(연결 전 시각)을 보내도 처음 연결한 화분이 받는다 — 직접 등록 + 채널 연결과 같은 결과."""
        before = [row(timezone.now() - timedelta(hours=h)) for h in (3, 2, 1)]

        key, _, paired = self.pair(channel=4)
        self.send(paired, key, before)
        paired_values = list(SensorReading.objects.filter(plant=self.plant).order_by("measured_at").values_list("moisture", flat=True))

        # 같은 일을 기존 방식(직접 등록 + 채널 연결)으로
        plant_b = Plant.objects.create(owner=self.user, slot="B", crop=self.tomato, name="토순")
        manual = SensorDevice.objects.create(owner=self.user, device_id="manual-0001", name="직접")
        manual_key = manual.issue_key()
        self.client.force_login(self.user)
        self.client.post(f"/devices/{manual.pk}/channels/", {"ch4": plant_b.pk})
        self.send(manual, manual_key, before)
        manual_values = list(SensorReading.objects.filter(plant=plant_b).order_by("measured_at").values_list("moisture", flat=True))

        self.assertEqual(len(paired_values), 3)
        self.assertEqual(paired_values, manual_values)
        self.assertEqual(paired_values[0], soil_percent(4, 400))  # 채널 기본 환산식
        self.assertEqual(ChannelPeriod.objects.filter(device=paired).count(), ChannelPeriod.objects.filter(device=manual).count())

    def test_soil_calibration_applies(self):
        key, _, device = self.pair(channel=4)
        at = timezone.now() - timedelta(minutes=10)
        self.send(device, key, [row(at)])
        set_soil_calibration(device, 4, at - timedelta(minutes=1), air=445, water=213)
        self.assertEqual(SensorReading.objects.get(plant=self.plant).moisture, soil_percent(4, 400, (445, 213)))

    def test_device_id_and_name_like_direct_add(self):
        _, _, device = self.pair(name="창가 Pi 2")
        self.assertEqual(device.name, "창가 Pi 2")
        self.assertRegex(device.device_id, r"^pi-2-[0-9a-f]{4}$")
        _, _, device2 = self.pair(name="", plant=Plant.objects.create(owner=self.user, slot="B", crop=self.tomato, name="토순"))
        self.assertEqual(device2.name, "식물 기기")
        self.assertRegex(device2.device_id, r"^dev-[0-9a-f]{4}$")  # 영문·숫자 없는 이름이면 dev-

    @override_settings(DEVICE_LIMIT_PER_USER=1)
    def test_device_limit_same_as_direct_add(self):
        SensorDevice.objects.create(owner=self.user, device_id="pi-01")
        _, token, body = new_pi()
        code = self.start(body).json()["code"]
        self.client.force_login(self.user)
        self.assertContains(self.claim(code), "기기는 1대까지예요")
        self.assertEqual(self.poll(token).json()["status"], "pending")  # 보관하고 다시 입력할 수 있게 코드는 남김
        self.assertNotContains(self.client.get("/devices/"), 'action="/devices/pair/"')

    def test_plant_linked_to_other_device_refused_then_works_after_unlink(self):
        old = SensorDevice.objects.create(device_id="pi-02-0b07", owner=self.user)
        old_key = old.issue_key()
        self.client.force_login(self.user)
        self.client.post(f"/devices/{old.pk}/channels/", {"ch1": self.plant.pk})
        _, token, body = new_pi(channel=4)
        code = self.start(body).json()["code"]
        self.assertContains(self.claim(code), "이미 pi-02-0b07의 soil1에 연결돼 있어요")
        self.assertEqual(SensorDevice.objects.count(), 1)
        self.assertEqual(DeviceChannel.objects.get(device=old, channel=1).plant, self.plant)  # 기존 기기 연결 그대로
        self.assertEqual(SensorDevice.for_key(old_key), old)

        self.client.post(f"/devices/{old.pk}/channels/", {})  # 연결을 풀면
        self.claim(code)
        self.assertEqual(self.poll(token).json()["status"], "done")


@override_settings(PAIR_START_PER_IP_PER_HOUR=3)
class StartLimitTests(PairingBase):
    def test_start_limit_per_ip(self):
        for _ in range(3):
            self.assertEqual(self.start(new_pi()[2], ip="10.0.0.1").status_code, 201)
        res = self.start(new_pi()[2], ip="10.0.0.1")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(self.start(new_pi()[2], ip="10.0.0.2").status_code, 201)  # 다른 IP는 따로
        self.assertEqual(self.start({}, ip="10.0.0.3").status_code, 400)
        for _ in range(2):
            self.start({}, ip="10.0.0.3")
        self.assertEqual(self.start(new_pi()[2], ip="10.0.0.3").status_code, 429)  # 잘못된 요청도 센다

    @override_settings(CLIENT_IP_HEADER="HTTP_CF_CONNECTING_IP")
    def test_client_ip_header(self):
        for n in range(3):
            self.client.post("/api/pair/start", json.dumps(new_pi()[2]), content_type="application/json",
                             HTTP_CF_CONNECTING_IP="203.0.113.7", REMOTE_ADDR=f"172.17.0.{n}")
        res = self.client.post("/api/pair/start", json.dumps(new_pi()[2]), content_type="application/json",
                               HTTP_CF_CONNECTING_IP="203.0.113.7", REMOTE_ADDR="172.17.0.9")
        self.assertEqual(res.status_code, 429)
        res = self.client.post("/api/pair/start", json.dumps(new_pi()[2]), content_type="application/json",
                               HTTP_CF_CONNECTING_IP="203.0.113.8", REMOTE_ADDR="172.17.0.1")
        self.assertEqual(res.status_code, 201)


@override_settings(PAIR_MAX_ACTIVE_CODES=2)
class ActiveCapTests(PairingBase):
    def test_active_code_cap(self):
        self.assertEqual(self.start(new_pi()[2], ip="10.0.0.1").status_code, 201)
        self.assertEqual(self.start(new_pi()[2], ip="10.0.0.2").status_code, 201)
        self.assertEqual(self.start(new_pi()[2], ip="10.0.0.3").status_code, 503)
        PairingCode.objects.filter(pk=PairingCode.objects.order_by("pk").first().pk).update(
            expires_at=timezone.now() - timedelta(seconds=1))  # 만료된 코드는 세지 않는다
        self.assertEqual(self.start(new_pi()[2], ip="10.0.0.4").status_code, 201)

    def test_default_limits(self):
        from config import settings as defaults
        self.assertEqual((defaults.PAIR_MAX_ACTIVE_CODES, defaults.PAIR_START_PER_IP_PER_HOUR,
                          defaults.PAIR_CLAIM_FAIL_PER_USER, defaults.PAIR_CLAIM_FAIL_PER_IP), (50, 10, 10, 10))


class ClaimIpLimitTests(PairingBase):
    @override_settings(PAIR_CLAIM_FAIL_PER_IP=6, PAIR_CLAIM_FAIL_PER_USER=10)
    def test_wrong_codes_counted_per_ip_across_accounts(self):
        _, token, body = new_pi()
        code = self.start(body).json()["code"]
        wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
        users = [self.make_user(f"guess{n}") for n in range(3)]
        for user in users[:2]:
            client = self.login(user)
            for _ in range(3):
                self.claim(wrong, plant=Plant.objects.create(owner=user, slot=f"{'ABC'[_]}", crop=self.tomato), client=client, ip="10.9.9.9")
        third = self.login(users[2])
        third_plant = Plant.objects.create(owner=users[2], slot="A", crop=self.tomato)
        page = self.claim(code, plant=third_plant, client=third, ip="10.9.9.9")  # 계정을 바꿔도 같은 IP는 막힘
        self.assertContains(page, "코드를 너무 많이 틀렸어요")
        self.assertEqual(self.poll(token).json()["status"], "pending")
        self.claim(code, plant=third_plant, client=third, ip="10.9.9.10")  # 다른 IP는 된다
        self.assertEqual(self.poll(token).json()["status"], "done")

    def test_badly_formed_code_not_counted(self):
        self.client.force_login(self.user)
        for _ in range(12):
            page = self.claim("12")
        self.assertContains(page, "숫자 6자리를 적어 주세요")
        _, _, body = new_pi()
        self.claim(self.start(body).json()["code"])
        self.assertEqual(SensorDevice.objects.count(), 1)


class PurgeAndPollTests(PairingBase):
    def test_purge_command_and_start_cleanup(self):
        _, token, body = new_pi()
        self.start(body)
        PairingCode.objects.update(expires_at=timezone.now() - timedelta(hours=23))
        out = StringIO()
        call_command("purge_pairing_codes", stdout=out)
        self.assertEqual(out.getvalue().strip(), "지운 연결 코드 0개")  # 하루 안은 남겨 poll에 '만료'로 답함
        self.assertEqual(self.poll(token).status_code, 410)
        PairingCode.objects.update(expires_at=timezone.now() - timedelta(days=1, minutes=1))
        call_command("purge_pairing_codes", stdout=out)
        self.assertIn("지운 연결 코드 1개", out.getvalue())
        self.assertEqual(self.poll(token).status_code, 404)

        _, _, body2 = new_pi()
        self.start(body2)
        PairingCode.objects.update(expires_at=timezone.now() - timedelta(days=2))
        self.start(new_pi()[2])  # 시작 요청 때도 정리
        self.assertEqual(PairingCode.objects.count(), 1)

    def test_scheduler_runs_purge(self):
        with open("docker-compose.yml", encoding="utf-8") as f:
            self.assertIn("python manage.py purge_pairing_codes", f.read())

    def test_poll_after_archive_or_reissue_is_expired(self):
        _, token, device = self.pair()
        self.assertEqual(self.poll(token).json()["status"], "done")
        device.issue_key()
        self.assertEqual(self.poll(token).status_code, 410)

        _, token2, device2 = self.pair(plant=Plant.objects.create(owner=self.user, slot="B", crop=self.tomato))
        self.client.force_login(self.user)
        self.client.post(f"/devices/{device2.pk}/archive/")
        self.assertEqual(self.poll(token2).status_code, 410)

    def test_same_key_twice_refused(self):
        key, token, body = new_pi()
        code1 = self.start(body).json()["code"]
        code2 = self.start({**body, "token": secrets.token_urlsafe(24)}, ip="10.0.0.2").json()["code"]
        self.client.force_login(self.user)
        self.claim(code1)
        other_plant = Plant.objects.create(owner=self.user, slot="B", crop=self.tomato)
        self.assertContains(self.claim(code2, plant=other_plant), "이 기기는 이미 연결돼 있어요")
        self.assertEqual(SensorDevice.objects.count(), 1)
        self.assertEqual(self.start({**body, "token": secrets.token_urlsafe(24)}).status_code, 400)  # 쓰이는 키로 다시 시작 불가

    def test_login_required_for_claim(self):
        _, _, body = new_pi()
        code = self.start(body).json()["code"]
        res = self.client.post("/devices/pair/", {"code": code, "plant": self.plant.pk})
        self.assertEqual(res.status_code, 302)
        self.assertEqual(SensorDevice.objects.count(), 0)


class SecretsNotLoggedTests(PairingBase):
    def test_no_key_token_or_code_in_logs(self):
        records = []
        original = logging.Logger.handle

        def capture(logger, record):
            records.append(record.getMessage() + " " + " ".join(map(str, record.args or ())))
            return original(logger, record)

        with mock.patch.object(logging.Logger, "isEnabledFor", return_value=True), \
                mock.patch.object(logging.Logger, "handle", capture), \
                mock.patch.object(logging.StreamHandler, "emit", lambda *a: None):
            key, token, body = new_pi()
            code = self.start(body).json()["code"]
            self.poll(token)
            self.poll("wrong-token-value-123456")
            self.client.force_login(self.user)
            self.claim(f"{(int(code) + 1) % 10 ** 6:06d}")
            self.claim(code)
            self.poll(token)
            self.start({**body, "token": token})  # 400
        text = "\n".join(records)
        self.assertIn("/api/pair/", text)  # 4xx 경고 로그는 남지만 주소만
        for secret in (key, token, code, body["key_hash"]):
            self.assertNotIn(secret, text)


class OtherToolsTests(PairingBase):
    """화분 삭제·화분 이동·기기 삭제와 연결 코드."""

    def test_delete_plant_keeps_pairing_harmless(self):
        _, token, device = self.pair()
        delete_plant(self.plant)
        self.assertTrue(PairingCode.objects.filter(device=device).exists())
        done = self.poll(token).json()
        self.assertEqual((done["status"], done["plant"]), ("done", ""))

    def test_delete_device_sets_null(self):
        _, token, device = self.pair()
        device.delete()
        self.assertIsNone(PairingCode.objects.get().device)
        self.assertEqual(self.poll(token).status_code, 410)

    def test_delete_account(self):
        _, token, device = self.pair()
        self.user.delete()
        self.assertEqual(PairingCode.objects.count(), 1)
        self.assertIsNone(PairingCode.objects.get().device)
        self.assertEqual(self.poll(token).status_code, 410)

    def test_transfer_paired_plant_and_device(self):
        key, token, device = self.pair()
        to = self.make_user("8jo2")
        transfer_plant(self.plant, device, self.user, to)
        device.refresh_from_db()
        self.assertEqual(device.owner, to)
        self.assertEqual(PairingCode.objects.get().device, device)  # 연결 코드는 기기만 가리켜 함께 따라감
        self.assertEqual(SensorDevice.for_key(key), device)
        self.assertEqual(self.poll(token).json()["status"], "done")
