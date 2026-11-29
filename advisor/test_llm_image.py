"""LLM 이미지 입력과 결제·사용 한도(quota) 오류 구분(advisor/llm.py). 네트워크는 전부 가짜(llm._send mock)."""

import base64
import json
from unittest import mock

from django.test import SimpleTestCase, override_settings

from diary import talk_diary
from diary.test_talk_diary import TalkDiaryTestCase

from . import llm, services, talk
from .tests import FAKE_KEY, LLM_ON, ChatTestCase, FakeSend, openai_reply

PIXELS = b"\xff\xd8\xff\xe0FAKE-JPEG-BYTES-SECRET\xff\xd9"
IMAGE_ON = dict(LLM_ON, LLM_TIMEOUT_SECONDS=20, LLM_IMAGE_TIMEOUT_SECONDS=40, LLM_IMAGE_DETAIL="low",
                LLM_IMAGE_MAX_BYTES=1024, LLM_IMAGE_MAX_COUNT=1)


def photo_message(text="잎이 노래요", mime="image/jpeg", data=PIXELS):
    return llm.Message("user", text, images=(llm.Image(mime, data),))


def quota_reply(code=None, type_=None, status=429):
    return status, json.dumps({"error": {"message": "BODY-SECRET You exceeded", "code": code, "type": type_}}).encode()


@override_settings(**IMAGE_ON)
class ImageRequestTests(SimpleTestCase):
    def send(self, messages, fake=None, **kwargs):
        fake = fake or FakeSend(openai_reply("잎 끝이 말라 보여요."))
        with mock.patch.object(llm, "_send", fake):
            text = llm.complete("지침", messages, **kwargs)
        return text, fake

    def test_image_message_uses_input_text_and_input_image(self):
        text, fake = self.send([photo_message()])
        self.assertEqual(text, "잎 끝이 말라 보여요.")
        content = fake.calls[0]["body"]["input"][0]
        self.assertEqual(content["role"], "user")
        text_part, image_part = content["content"]
        self.assertEqual(text_part, {"type": "input_text", "text": "잎이 노래요"})
        self.assertEqual(image_part["type"], "input_image")
        self.assertEqual(image_part["detail"], "low")
        prefix = "data:image/jpeg;base64,"
        self.assertTrue(image_part["image_url"].startswith(prefix))
        self.assertEqual(base64.b64decode(image_part["image_url"][len(prefix):]), PIXELS)
        self.assertEqual(set(image_part), {"type", "image_url", "detail"})

    def test_text_only_message_shape_unchanged(self):
        _, fake = self.send([llm.Message("assistant", "앞의 답"), llm.Message("user", "물은 언제?")])
        self.assertEqual(fake.calls[0]["body"]["input"], [
            {"role": "assistant", "content": "앞의 답"},
            {"role": "user", "content": "물은 언제?"},
        ])
        self.assertEqual(fake.calls[0]["timeout"], 20)

    def test_image_only_message_has_no_empty_text_part(self):
        _, fake = self.send([photo_message(text="")])
        self.assertEqual([p["type"] for p in fake.calls[0]["body"]["input"][0]["content"]], ["input_image"])

    def test_png_and_webp_allowed(self):
        for mime in ("image/png", "image/webp"):
            with self.subTest(mime=mime):
                _, fake = self.send([photo_message(mime=mime)])
                self.assertTrue(fake.calls[0]["body"]["input"][0]["content"][1]["image_url"].startswith(f"data:{mime};base64,"))

    def test_detail_setting(self):
        for value, expected in (("high", "high"), ("auto", "auto"), ("original", "original"), ("weird", "low"), ("", "low")):
            with self.subTest(value=value), override_settings(LLM_IMAGE_DETAIL=value):
                _, fake = self.send([photo_message()])
                self.assertEqual(fake.calls[0]["body"]["input"][0]["content"][1]["detail"], expected)

    def test_image_timeout(self):
        _, fake = self.send([llm.Message("user", "앞 질문"), photo_message()])
        self.assertEqual(fake.calls[0]["timeout"], 40)
        _, fake = self.send([photo_message()], timeout=7)
        self.assertEqual(fake.calls[0]["timeout"], 7)

    def test_bad_images_refused_before_sending(self):
        cases = [
            [photo_message(mime="image/gif")],
            [photo_message(mime="text/plain")],
            [photo_message(data=b"")],
            [photo_message(data=b"x" * 1025)],
            [llm.Message("assistant", "답", images=(llm.Image("image/jpeg", PIXELS),))],
            [llm.Message("user", "사진 두 장", images=(llm.Image("image/jpeg", PIXELS), llm.Image("image/jpeg", PIXELS)))],
            [llm.Message("user", "사진 아님", images=("data:image/jpeg;base64,AAAA",))],
        ]
        for messages in cases:
            with self.subTest(messages=messages):
                fake = FakeSend()
                with self.assertRaises(llm.LLMError) as caught, mock.patch.object(llm, "_send", fake):
                    llm.complete("지침", messages)
                self.assertEqual(caught.exception.kind, "image")
                self.assertEqual(fake.calls, [])

    def test_disabled_before_image_check(self):
        with override_settings(LLM_API_KEY=""), self.assertRaises(llm.LLMError) as caught:
            llm.complete("지침", [photo_message(mime="text/plain")])
        self.assertEqual(caught.exception.kind, "disabled")

    def test_logs_have_count_not_image(self):
        encoded = base64.b64encode(PIXELS).decode()
        for reply in (openai_reply("답"), quota_reply("credit_balance_exhausted")):
            with self.subTest(reply=reply[0]), self.assertLogs("advisor.llm", level="INFO") as logs:
                try:
                    self.send([photo_message(text="비밀-사진-질문")], fake=FakeSend(reply))
                except llm.LLMError:
                    pass
            joined = "\n".join(logs.output)
            self.assertIn("'images': 1", joined)
            for secret in (encoded, encoded[:16], "FAKE-JPEG", "비밀-사진-질문", FAKE_KEY, "BODY-SECRET", "You exceeded"):
                self.assertNotIn(secret, joined)

    def test_text_log_has_no_images_field(self):
        with self.assertLogs("advisor.llm", level="INFO") as logs:
            self.send([llm.Message("user", "글만")])
        self.assertNotIn("images", "\n".join(logs.output))


@override_settings(**IMAGE_ON)
class QuotaKindTests(SimpleTestCase):
    def kind_for(self, reply):
        with mock.patch.object(llm, "_send", FakeSend(reply)), self.assertRaises(llm.LLMError) as caught:
            with self.assertLogs("advisor.llm", level="WARNING"):
                llm.complete("지침", [llm.Message("user", "질문")])
        return caught.exception.kind, caught.exception.status

    def test_billing_codes_are_quota(self):
        for code in ("credit_balance_exhausted", "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
                     "organization_usage_limit_exceeded", "insufficient_quota"):
            with self.subTest(code=code):
                self.assertEqual(self.kind_for(quota_reply(code=code)), ("quota", 429))

    def test_insufficient_quota_type_without_code(self):
        self.assertEqual(self.kind_for(quota_reply(type_="insufficient_quota")), ("quota", 429))
        self.assertEqual(self.kind_for(quota_reply(code="something_new", type_="insufficient_quota")), ("quota", 429))

    def test_speed_limits_stay_rate_limit(self):
        self.assertEqual(self.kind_for(quota_reply(code="rate_limit_exceeded", type_="requests")), ("rate_limit", 429))
        self.assertEqual(self.kind_for(quota_reply(code="slow_down", type_="rate_limit_error")), ("rate_limit", 429))
        self.assertEqual(self.kind_for((429, b"not json")), ("rate_limit", 429))
        self.assertEqual(self.kind_for((429, b'{"error": "text"}')), ("rate_limit", 429))

    def test_other_statuses(self):
        self.assertEqual(self.kind_for(quota_reply(code="invalid_api_key", status=401)), ("auth", 401))
        self.assertEqual(self.kind_for(quota_reply(code="insufficient_quota", status=401)), ("auth", 401))
        self.assertEqual(self.kind_for(quota_reply(code="server_error", status=500)), ("http", 500))

    def test_log_names_kind_and_code_only(self):
        with mock.patch.object(llm, "_send", FakeSend(quota_reply(code="credit_balance_exhausted"))), \
                self.assertLogs("advisor.llm", level="WARNING") as logs, self.assertRaises(llm.LLMError):
            llm.complete("지침", [llm.Message("user", "질문")])
        joined = "\n".join(logs.output)
        self.assertIn("kind=quota", joined)
        self.assertIn("code=credit_balance_exhausted", joined)
        self.assertNotIn("You exceeded", joined)


class QuotaTextTests(ChatTestCase):
    def test_counsel_shows_quota_text(self):
        with self.assertLogs("advisor.llm", level="WARNING"):
            res, _ = self.ask(fake=FakeSend(quota_reply(code="credit_balance_exhausted")))
        answer = res.json()["answer"]
        self.assertTrue(answer["is_error"])
        self.assertEqual(answer["content"], services.ERROR_TEXTS["quota"])
        self.assertNotEqual(services.ERROR_TEXTS["quota"], services.ERROR_TEXTS["rate_limit"])

    def test_talk_has_quota_text(self):
        self.assertIn("quota", talk.ERROR_TEXTS)
        self.assertNotIn("AI 상담", talk.ERROR_TEXTS["quota"] + services.ERROR_TEXTS["quota"])


class TalkDiaryQuotaTests(TalkDiaryTestCase):
    def test_quota_message_and_old_diary_kept(self):
        self.talk("안녕?", "안녕하세요 주인님~")
        with self.assertLogs("advisor.llm", level="WARNING"), self.assertLogs("diary.talk_diary", level="WARNING"):
            res, fake = self.make(fake=FakeSend(quota_reply(type_="insufficient_quota")))
        self.assertContains(res, "대화 일기의 이번 사용량이 모두 찼어요.")
        self.assertEqual(len(fake.calls), 1)  # 한도 오류는 다시 보내지 않는다

    def test_result_error_kinds(self):
        self.talk("안녕?", "안녕하세요 주인님~")
        with mock.patch.object(llm, "_send", FakeSend(llm.LLMError("timeout"))), self.assertLogs("diary.talk_diary", level="WARNING"),                 self.assertLogs("advisor.llm", level="WARNING"):
            self.assertEqual(talk_diary.write_talk_diary(self.user, self.plant).error, "timeout")
        with mock.patch.object(llm, "_send", FakeSend(openai_reply("짧음"))), self.assertLogs("diary.talk_diary", level="WARNING"):
            result = talk_diary.write_talk_diary(self.user, self.plant)
        self.assertEqual((result.status, result.error), (talk_diary.FAILED, "invalid"))

