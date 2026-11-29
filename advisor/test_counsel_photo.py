"""식물 상담소 사진 질문(기능 2+3): 업로드 검사·저장, LLM에 보내는 모양, 한도, 지우기, 사진첩, 로그, 계정 삭제 때 파일 정리.
LLM은 전부 가짜(llm._send mock, 실제 호출은 test_runner가 막음). 사진 파일은 임시 MEDIA_ROOT에만 쓴다."""

import base64
import io
import json
import os
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image, ImageOps

from plants import photos as photo_utils
from plants.models import PlantPhoto
from plants.services import NODATA, OFFLINE

from . import llm, services
from .context import render_photo_moment
from .models import ChatMessage, ChatUsage
from .prompts import PAST_PHOTO_NOTE, PHOTO_DEFAULT_QUESTION, PHOTO_NOTE, PHOTO_RULES
from .tests import FAKE_KEY, ChatTestCase, FakeSend

User = get_user_model()
MEDIA = tempfile.mkdtemp()
ANSWER = "오늘은 물을 주세요.\n사진에서는 아래 잎이 조금 처져 보여요.\n근거: 흙 촉촉함 20%가 기준 30%보다 낮고, 사진에서 잎이 처져 보여요."
PHOTO_ON = dict(CHAT_PHOTO_DAILY_LIMIT=5, CHAT_PHOTO_GLOBAL_DAILY_LIMIT=50, CHAT_PHOTO_LLM_SIDE=1024,
                LLM_IMAGE_DETAIL="low", LLM_IMAGE_TIMEOUT_SECONDS=40, LLM_TIMEOUT_SECONDS=20, MEDIA_ROOT=MEDIA)


def reply(text=ANSWER, usage=None):
    data = {
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}],
    }
    if usage is not None:
        data["usage"] = usage
    return 200, json.dumps(data).encode()


def image_file(fmt="JPEG", size=(2400, 1800), mode="RGB", name=None, frames=1, exif_orientation=None):
    buf = io.BytesIO()
    color = (60, 160, 60, 128) if mode == "RGBA" else (60, 160, 60)
    img = Image.new(mode, size, color)
    kwargs = {}
    if exif_orientation:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        exif[0x8827] = 100  # 다른 EXIF 칸(다시 저장하면 빠져야 함)
        kwargs["exif"] = exif
    if frames > 1:
        more = [Image.new(mode, size, (i * 40, 100, 60)) for i in range(1, frames)]
        img.save(buf, fmt, save_all=True, append_images=more, duration=200, loop=0)
    else:
        img.save(buf, fmt, **kwargs)
    ext = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp"}[fmt]
    return SimpleUploadedFile(name or f"leaf.{ext}", buf.getvalue(), content_type=f"image/{ext}")


def decode_sent_image(body):
    part = body["input"][-1]["content"][-1]
    prefix = "data:image/jpeg;base64,"
    assert part["image_url"].startswith(prefix), part["image_url"][:30]
    return part, Image.open(io.BytesIO(base64.b64decode(part["image_url"][len(prefix):])))


def media_files():
    found = []
    for root, _dirs, files in os.walk(MEDIA):
        found += [os.path.join(root, f) for f in files]
    return found


@override_settings(**PHOTO_ON)
class PhotoTestCase(ChatTestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        super().setUp()
        shutil.rmtree(MEDIA, ignore_errors=True)
        os.makedirs(MEDIA, exist_ok=True)

    def ask_photo(self, question="잎이 처졌어요", photo=None, plant=None, fake=None, **extra):
        fake = fake or FakeSend(reply())
        data = {"question": question}
        if photo is not False:
            data["photo"] = photo or image_file()
        with mock.patch.object(llm, "_send", fake):
            res = self.client.post(f"/plants/{(plant or self.plant).pk}/chat/", data=data, **extra)
        return res, fake


class PhotoQuestionTests(PhotoTestCase):
    def test_photo_question_saved_sent_and_answered(self):
        self.reading(moisture=20.0)
        res, fake = self.ask_photo()
        self.assertEqual(res.status_code, 200)
        data = res.json()
        photo = PlantPhoto.objects.get()
        self.assertEqual((photo.plant, photo.source), (self.plant, "counsel"))
        self.assertEqual(photo.diagnosis, ANSWER)  # 정상 답은 사진 진단 칸에도
        question = ChatMessage.objects.get(role="user")
        self.assertEqual((question.photo, question.content), (photo, "잎이 처졌어요"))
        self.assertEqual(data["question"]["photo"], f"/photos/{photo.pk}/file/")
        self.assertNotIn("photo", data["answer"])
        self.assertEqual(data["answer"]["content"], ANSWER)
        self.assertEqual(data["photo_remaining"], 4)
        self.assertEqual(data["photo_count"], 1)
        # 저장은 긴 변 1600px
        with Image.open(photo.image.path) as stored:
            self.assertEqual(max(stored.size), 1600)
        self.assertTrue(photo.image.name.startswith(f"photos/{self.user.pk}/A/"))
        # LLM에는 1024px JPEG, detail=low, 40초
        call = fake.calls[0]
        self.assertEqual(call["timeout"], 40)
        part, sent = decode_sent_image(call["body"])
        self.assertEqual(part["detail"], "low")
        self.assertEqual((sent.format, max(sent.size)), ("JPEG", 1024))
        text_part = call["body"]["input"][-1]["content"][0]
        self.assertEqual(text_part, {"type": "input_text", "text": f"<질문>\n잎이 처졌어요\n</질문>\n{PHOTO_NOTE}"})
        system = call["body"]["instructions"]
        self.assertIn(PHOTO_RULES, system)
        self.assertIn("[사진 시점]", system)
        self.assertIn("중앙값(물 판정에 쓴 값) 20%", system)
        # 한도는 사진만 셌다
        usage = ChatUsage.objects.get(owner=self.user)
        self.assertEqual((usage.count, usage.photo_count), (0, 1))
        # 주인은 사진을 볼 수 있다
        served = self.client.get(data["question"]["photo"])
        self.assertEqual(served.status_code, 200)
        served.close()  # 파일 핸들을 닫아야 윈도에서 임시 폴더를 지울 수 있다

    def test_text_question_unchanged(self):
        res, fake = self.ask()
        self.assertEqual(res.status_code, 200)
        body = fake.calls[0]["body"]
        self.assertIsInstance(body["input"][-1]["content"], str)
        self.assertNotIn(PHOTO_RULES, body["instructions"])
        self.assertNotIn("[사진 시점]", body["instructions"])
        self.assertEqual(fake.calls[0]["timeout"], 20)
        self.assertFalse(PlantPhoto.objects.exists())
        self.assertNotIn("photo", res.json()["question"])
        usage = ChatUsage.objects.get(owner=self.user)
        self.assertEqual((usage.count, usage.photo_count), (1, 0))

    def test_photo_only_uses_default_question(self):
        res, fake = self.ask_photo(question="   ")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(ChatMessage.objects.get(role="user").content, PHOTO_DEFAULT_QUESTION)
        self.assertIn(PHOTO_DEFAULT_QUESTION, fake.calls[0]["body"]["input"][-1]["content"][0]["text"])

    def test_too_long_question_with_photo_refused(self):
        res, fake = self.ask_photo(question="가" * 201)
        self.assertEqual(res.status_code, 400)
        self.assertEqual((fake.calls, media_files()), ([], []))

    def test_gif_and_png_sent_as_jpeg(self):
        for upload, stored_ext in ((image_file("GIF", (800, 600), frames=3), "jpg"),
                                   (image_file("PNG", (900, 700), mode="RGBA"), "png"),
                                   (image_file("WEBP", (500, 400)), "jpg")):
            with self.subTest(name=upload.name):
                res, fake = self.ask_photo(photo=upload)
                self.assertEqual(res.status_code, 200, res.content)
                photo = PlantPhoto.objects.latest("id")
                self.assertTrue(photo.image.name.endswith("." + stored_ext))
                _part, sent = decode_sent_image(fake.calls[0]["body"])
                self.assertEqual((sent.format, sent.mode), ("JPEG", "RGB"))
                self.assertLessEqual(max(sent.size), 1024)

    def test_bad_files_refused_without_counting(self):
        fake_jpg = SimpleUploadedFile("leaf.jpg", b"not an image at all", content_type="image/jpeg")
        big = SimpleUploadedFile("big.jpg", b"\xff" * (5 * 1024 * 1024 + 1), content_type="image/jpeg")
        bmp = io.BytesIO()
        Image.new("RGB", (40, 40)).save(bmp, "BMP")
        bmp_file = SimpleUploadedFile("leaf.jpg", bmp.getvalue(), content_type="image/jpeg")
        for upload, text in ((fake_jpg, "사진 파일을 열 수 없어요"), (big, "5MB 이하"), (bmp_file, "JPG, PNG, WebP, GIF")):
            with self.subTest(name=upload.name):
                res, fake = self.ask_photo(photo=upload)
                self.assertEqual(res.status_code, 400)
                self.assertIn(text, res.json()["error"])
                self.assertEqual(fake.calls, [])
        self.assertFalse(PlantPhoto.objects.exists())
        self.assertFalse(ChatMessage.objects.exists())
        self.assertFalse(ChatUsage.objects.exists())
        self.assertEqual(media_files(), [])

    def test_decompression_bomb_refused(self):
        with mock.patch.object(Image, "MAX_IMAGE_PIXELS", 1000):
            res, fake = self.ask_photo(photo=image_file(size=(200, 200)))
        self.assertEqual(res.status_code, 400)
        self.assertEqual((fake.calls, media_files()), ([], []))

    def test_huge_request_refused_before_reading(self):
        res, fake = self.ask_photo(CONTENT_LENGTH=str(7 * 1024 * 1024))
        self.assertEqual(res.status_code, 400)
        self.assertIn("5MB 이하", res.json()["error"])
        self.assertEqual((fake.calls, media_files()), ([], []))

    def test_other_users_plant_404_nothing_saved(self):
        res, fake = self.ask_photo(plant=self.other_plant)
        self.assertEqual(res.status_code, 404)
        self.assertEqual((fake.calls, media_files()), ([], []))
        self.assertFalse(PlantPhoto.objects.exists())

    def test_login_and_csrf_required(self):
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        res = client.post(f"/plants/{self.plant.pk}/chat/", data={"question": "q", "photo": image_file()})
        self.assertEqual(res.status_code, 403)
        self.client.logout()
        res, fake = self.ask_photo()
        self.assertEqual(res.status_code, 302)
        self.assertEqual((fake.calls, media_files()), ([], []))

    def test_disabled_saves_nothing(self):
        with override_settings(LLM_API_KEY=""):
            res, fake = self.ask_photo()
        self.assertEqual(res.status_code, 503)
        self.assertEqual((fake.calls, media_files()), ([], []))


class PhotoLimitTests(PhotoTestCase):
    def test_user_photo_limit_separate_from_text(self):
        with override_settings(CHAT_PHOTO_DAILY_LIMIT=2, CHAT_DAILY_LIMIT=30):
            self.assertEqual(self.ask_photo()[0].status_code, 200)
            self.assertEqual(self.ask_photo(fake=FakeSend(llm.LLMError("timeout")))[0].status_code, 200)  # 실패도 센다
            res, fake = self.ask_photo()
            self.assertEqual(res.status_code, 429)
            self.assertEqual(res.json()["error"], services.PHOTO_USER_LIMIT_TEXT)
            self.assertEqual(res.json()["photo_remaining"], 0)
            self.assertEqual(fake.calls, [])
            self.assertEqual(PlantPhoto.objects.count(), 2)  # 거절된 사진은 저장하지 않음
            self.assertEqual(len(media_files()), 2)
            res, _ = self.ask("글 질문은 돼요?")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["remaining"], 29)

    def test_global_photo_limit(self):
        with override_settings(CHAT_PHOTO_GLOBAL_DAILY_LIMIT=1):
            ChatUsage.objects.create(owner=self.other, date=timezone.localdate(), photo_count=1, count=7)
            res, fake = self.ask_photo()
            self.assertEqual(res.status_code, 429)
            self.assertEqual(res.json()["error"], services.PHOTO_GLOBAL_LIMIT_TEXT)
            self.assertEqual(self.ask()[0].status_code, 200)

    def test_text_limit_does_not_block_photo(self):
        with override_settings(CHAT_DAILY_LIMIT=1):
            self.ask()
            self.assertEqual(self.ask()[0].status_code, 429)
            self.assertEqual(self.ask_photo()[0].status_code, 200)

    def test_failure_keeps_photo_without_diagnosis(self):
        res, _ = self.ask_photo(fake=FakeSend(llm.LLMError("timeout")))
        answer = res.json()["answer"]
        self.assertTrue(answer["is_error"])
        self.assertEqual(answer["content"], services.PHOTO_ERROR_TEXTS["timeout"])
        photo = PlantPhoto.objects.get()
        self.assertEqual(photo.diagnosis, "")
        quota = (429, b'{"error": {"code": "credit_balance_exhausted", "message": "BODY-SECRET"}}')
        with self.assertLogs("advisor.llm", level="WARNING"):
            res, _ = self.ask_photo(fake=FakeSend(quota))
        self.assertEqual(res.json()["answer"]["content"], services.ERROR_TEXTS["quota"])

    def test_unreadable_stored_photo_becomes_image_error(self):
        with mock.patch("advisor.services.small_jpeg", side_effect=OSError("broken")):
            res, fake = self.ask_photo()
        self.assertEqual(res.json()["answer"]["content"], services.PHOTO_ERROR_TEXTS["image"])
        self.assertEqual(fake.calls, [])
        self.assertEqual(ChatUsage.objects.get().photo_count, 1)

    def test_files_removed_when_saving_question_fails(self):
        with mock.patch.object(ChatMessage.objects, "create", side_effect=RuntimeError("db")):
            with self.assertRaises(RuntimeError):
                self.ask_photo()
        self.assertEqual(media_files(), [])
        self.assertFalse(PlantPhoto.objects.exists())
        self.assertFalse(ChatUsage.objects.exists())  # 같은 트랜잭션이라 되돌려짐


class FollowUpTests(PhotoTestCase):
    def test_past_photo_not_resent(self):
        self.ask_photo()
        res, fake = self.ask("그럼 물은 얼마나 줘요?")
        inputs = fake.calls[0]["body"]["input"]
        self.assertTrue(all(isinstance(m["content"], str) for m in inputs))
        self.assertIn(PAST_PHOTO_NOTE, inputs[0]["content"])
        self.assertEqual(inputs[1], {"role": "assistant", "content": ANSWER})
        self.assertEqual(fake.calls[0]["timeout"], 20)


class ClearAndAlbumTests(PhotoTestCase):
    def test_clear_removes_counsel_photos_only(self):
        self.ask_photo()
        self.ask_photo()
        direct = PlantPhoto(plant=self.plant)
        direct.image.save("direct.jpg", photo_utils.resize_image(image_file())[0], save=False)
        direct.save()
        second = self.plant.__class__.objects.create(owner=self.user, slot="B", name="토순", crop=self.tomato)
        self.ask_photo(plant=second)
        self.assertEqual(len(media_files()), 4)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"/plants/{self.plant.pk}/chat/clear/", HTTP_ACCEPT="application/json")
        self.assertEqual(res.json(), {"cleared": 4, "photos": 2})
        self.assertEqual(set(PlantPhoto.objects.values_list("source", "plant__slot")), {("", "A"), ("counsel", "B")})
        self.assertEqual(len(media_files()), 2)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"/plants/{second.pk}/chat/clear/", follow=True)
        self.assertContains(res, "상담소 사진 1장도 함께 지웠어요.")
        self.assertEqual(len(media_files()), 1)

    def test_clear_without_photos_keeps_old_response(self):
        self.ask()
        res = self.client.post(f"/plants/{self.plant.pk}/chat/clear/", HTTP_ACCEPT="application/json")
        self.assertEqual(res.json(), {"cleared": 2})

    def test_album_badge_and_panel(self):
        self.ask_photo()
        photo = PlantPhoto.objects.get()
        res = self.client.get("/photos/")
        self.assertContains(res, "photo-thumb__badge--counsel")
        self.assertContains(res, ">상담소</span>")
        res = self.client.get(f"/photos/{photo.pk}/panel/")
        self.assertContains(res, "식물 상담소 답변")
        self.assertContains(res, "사진에서는 아래 잎이 조금 처져 보여요.")
        self.assertContains(res, "상담소 대화를 지우면 함께 지워져요")

    def test_deleting_from_album_keeps_chat(self):
        self.ask_photo()
        photo = PlantPhoto.objects.get()
        self.client.post(f"/photos/{photo.pk}/delete/")
        self.assertFalse(PlantPhoto.objects.exists())
        self.assertIsNone(ChatMessage.objects.get(role="user").photo)
        data = self.client.get(f"/plants/{self.plant.pk}/chat/history/").json()
        self.assertEqual(len(data["messages"]), 2)
        self.assertNotIn("photo", data["messages"][0])
        self.assertEqual(data["photo_count"], 0)

    def test_history_and_home_show_photo(self):
        self.ask_photo()
        photo = PlantPhoto.objects.get()
        data = self.client.get(f"/plants/{self.plant.pk}/chat/history/").json()
        self.assertEqual(data["messages"][0]["photo"], f"/photos/{photo.pk}/file/")
        self.assertEqual((data["photo_count"], data["photo_remaining"]), (1, 4))
        res = self.client.get(f"/home/?ask={self.plant.pk}")
        self.assertContains(res, f'src="/photos/{photo.pk}/file/"')
        self.assertContains(res, 'data-photo-count="1"')
        self.assertContains(res, "오늘 남은 사진 질문 4회")
        self.assertContains(res, "질문, 올린 사진, 이 화분의 센서 요약이 OpenAI로 전송돼요.")
        self.assertContains(res, "사진은 상담 기록과 사진첩에 저장되고, 대화를 지우면 함께 지워져요.")

    def test_other_user_cannot_see_counsel_photo(self):
        self.ask_photo()
        photo = PlantPhoto.objects.get()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"/photos/{photo.pk}/file/").status_code, 404)

    def test_plant_delete_removes_counsel_photo_files(self):
        self.ask_photo()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/plants/{self.plant.pk}/delete/")
        self.assertEqual(media_files(), [])
        self.assertFalse(ChatMessage.objects.filter(plant_id=self.plant.pk).exists())

    def test_lcd_hides_photo_controls(self):
        css = open(os.path.join("static", "css", "lcd.css"), encoding="utf-8").read()
        self.assertIn(".is-lcd [data-chat-photo] { display: none !important; }", css)
        res = self.client.get(f"/home/?lcd=1&ask={self.plant.pk}")
        self.assertContains(res, "data-chat-photo-input")
        self.assertContains(res, "lcd.css")


class UsageLogTests(PhotoTestCase):
    def test_usage_numbers_only(self):
        encoded = None
        usage = {"input_tokens": 1834, "output_tokens": 212, "total_tokens": 2046}
        with self.assertLogs("advisor.usage", level="INFO") as logs:
            res, fake = self.ask_photo(question="비밀질문-사진-잎", fake=FakeSend(reply(usage=usage)))
        encoded = fake.calls[0]["body"]["input"][-1]["content"][-1]["image_url"].split(",", 1)[1]
        joined = "\n".join(logs.output)
        self.assertIn("input_tokens=1834", joined)
        self.assertIn("output_tokens=212", joined)
        self.assertIn("detail=low", joined)
        for secret in ("비밀질문-사진-잎", "사진에서는", encoded[:24], FAKE_KEY, MEDIA):
            self.assertNotIn(secret, joined)

    def test_missing_usage_logged_as_none_and_text_question_not_logged(self):
        with self.assertLogs("advisor.usage", level="INFO") as logs:
            self.ask_photo()
            self.ask()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("input_tokens=None output_tokens=None", logs.output[0])

    def test_usage_logger_is_info_in_settings(self):
        from django.conf import settings

        conf = settings.LOGGING["loggers"]["advisor.usage"]
        self.assertEqual((conf["level"], conf["propagate"]), ("INFO", False))
        self.assertEqual(settings.LOGGING["loggers"]["advisor"]["level"], "WARNING")

    def test_parse_usage(self):
        self.assertEqual(llm.parse_usage({"usage": {"input_tokens": 5, "output_tokens": 7}}), llm.Usage(5, 7))
        self.assertEqual(llm.parse_usage({"usage": {"input_tokens": "5", "output_tokens": True}}), llm.Usage())
        self.assertEqual(llm.parse_usage({"usage": "x"}), llm.Usage())
        self.assertEqual(llm.parse_usage({}), llm.Usage())


class PhotoMomentTests(SimpleTestCase):
    def ctx(self, state="ok", median=24.5, last_at_minutes=3, light="ok", released=False):
        now = timezone.make_aware(timezone.datetime(2026, 11, 29, 14, 3))
        last_at = now - timedelta(minutes=last_at_minutes)
        summary = lambda v: {"count": 3, "min": v, "max": v, "avg": v, "last": v, "last_at": last_at}  # noqa: E731
        metrics = {"moisture": summary(22.0), "light": summary(3421.0) if light == "ok" else ("unverified" if light == "unverified" else None),
                   "temp": summary(21.5), "humidity": None}
        return {
            "now": now,
            "crop": {"water_minutes": 30},
            "status": {"state": state, "released": released, "moisture_median": median},
            "last_reading_at": last_at,
            "windows": {"24h": {"count": 3, "metrics": metrics}},
        }

    def test_normal(self):
        text = render_photo_moment(self.ctx())
        self.assertIn("사진을 올린 시각 2026-11-29 14:03 (서울)", text)
        self.assertIn("최근 30분 중앙값(물 판정에 쓴 값) 24.5%", text)
        self.assertIn("흙 촉촉함 22% (3분 전)", text)
        self.assertIn("3,421 lux (3분 전)", text)
        self.assertIn("온도 21.5°C (3분 전)", text)
        self.assertNotIn("공기 촉촉함", text)

    def test_light_unverified_left_out(self):
        text = render_photo_moment(self.ctx(light="unverified"))
        self.assertNotIn("lux", text)

    def test_nodata_and_released(self):
        for ctx in (self.ctx(state=NODATA, median=None), self.ctx(released=True)):
            text = render_photo_moment(ctx)
            self.assertIn("센서 값 없음", text)
            self.assertNotIn("%", text)

    def test_offline(self):
        text = render_photo_moment(self.ctx(state=OFFLINE, median=None, last_at_minutes=26 * 60))
        self.assertIn("마지막 값이 26시간 전이라 지금 상태가 아니다", text)
        self.assertNotIn("중앙값", text)


class ResizeOrderTests(SimpleTestCase):
    def test_shrink_before_rotate_and_exif_removed(self):
        seen = []
        real = ImageOps.exif_transpose

        def spy(img, *a, **kw):
            seen.append(img.size)
            return real(img, *a, **kw)

        upload = image_file(size=(3000, 2000), exif_orientation=6)  # 옆으로 누운 세로 사진
        with mock.patch("plants.photos.ImageOps.exif_transpose", side_effect=spy):
            content, ext = photo_utils.resize_image(upload)
        self.assertEqual(ext, "jpg")
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(max(seen[0]), 1600)  # 회전할 때는 이미 줄인 그림
        with Image.open(io.BytesIO(content.read())) as out:
            self.assertEqual(out.size, (1067, 1600))  # 돌려서 세로로
            self.assertFalse(out.getexif())

    def test_small_jpeg(self):
        stored = SimpleUploadedFile("a.png", image_file("PNG", (1600, 800), mode="RGBA").read())
        data = photo_utils.small_jpeg(stored, 1024)
        with Image.open(io.BytesIO(data)) as out:
            self.assertEqual((out.format, out.mode, out.size), ("JPEG", "RGB", (1024, 512)))
            self.assertEqual(out.getpixel((10, 10))[:1][0] > 100, True)  # 투명한 곳은 흰 바탕과 섞임
        with self.assertRaises(OSError):
            photo_utils.small_jpeg(SimpleUploadedFile("x.jpg", b"nope"), 1024)


@override_settings(MEDIA_ROOT=MEDIA)
class AdminAccountDeleteTests(TestCase):
    fixtures = ["crops"]

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        from accounts.models import Profile
        from plants.models import Crop, Plant

        shutil.rmtree(MEDIA, ignore_errors=True)
        tomato = Crop.objects.get(slug="tomato")
        self.admin = User.objects.create_superuser("관리자", password="admin-pass-77")
        self.users = []
        for name in ("떠날계정", "남을계정", "또떠날계정"):
            user = User.objects.create_user(name, password="plant-pass-77")
            Profile.objects.create(user=user, crop=tomato, onboarding_step=Profile.STEP_DONE, intro_seen_at=timezone.now())
            plant = Plant.objects.create(owner=user, slot="A", crop=tomato)
            for source in ("", "counsel"):
                photo = PlantPhoto(plant=plant, source=source)
                photo.image.save("p.jpg", photo_utils.resize_image(image_file(size=(300, 200)))[0], save=False)
                photo.save()
            self.users.append(user)
        self.client.force_login(self.admin)

    def user_dir(self, user):
        return os.path.join(MEDIA, "photos", str(user.pk))

    def test_delete_one_account_removes_its_files(self):
        gone, kept, _ = self.users
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"/admin/auth/user/{gone.pk}/delete/", {"post": "yes"})
        self.assertEqual(res.status_code, 302)
        self.assertFalse(User.objects.filter(pk=gone.pk).exists())
        self.assertFalse(os.path.exists(self.user_dir(gone)))
        self.assertEqual(len(os.listdir(os.path.join(self.user_dir(kept), "A"))), 2)

    def test_bulk_delete_removes_files(self):
        gone, kept, gone2 = self.users
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post("/admin/auth/user/", {"action": "delete_selected", "_selected_action": [gone.pk, gone2.pk], "post": "yes"})
        self.assertFalse(User.objects.filter(pk__in=[gone.pk, gone2.pk]).exists())
        self.assertFalse(os.path.exists(self.user_dir(gone)))
        self.assertFalse(os.path.exists(self.user_dir(gone2)))
        self.assertTrue(os.path.exists(self.user_dir(kept)))

    def test_files_kept_if_delete_rolled_back(self):
        gone = self.users[0]
        from django.db import transaction

        from plants.removal import delete_owner_photo_files_on_commit

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            with transaction.atomic():
                delete_owner_photo_files_on_commit([gone.pk])
                transaction.set_rollback(True)
        self.assertEqual(callbacks, [])
        self.assertEqual(len(os.listdir(os.path.join(self.user_dir(gone), "A"))), 2)
