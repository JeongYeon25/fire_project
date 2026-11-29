"""LLM 호출. 회사별 어댑터를 같은 모양(Provider)으로 두고 settings.LLM_PROVIDER로 고른다.

- 지금은 OpenAI(Responses API)만 있다. 다른 회사는 Provider를 하나 더 만들어 PROVIDERS에 넣으면 된다
  (실제 호출로 확인한 뒤에 추가한다).
- 네트워크로 나가는 길은 _send() 하나뿐이다. 테스트는 이것을 막거나 가짜로 바꾼다(config/test_runner.py).
- 키는 헤더로만 보낸다(주소에 넣지 않는다). 키·질문·답변·응답 본문은 로그와 오류 메시지에 남기지 않는다.
  로그에는 회사, 모델, HTTP 상태, 오류 종류, 이미지 개수, 걸린 시간만 남긴다(이미지 내용·크기는 남기지 않는다).
- 이미지: Message(images=(Image(...),))로 사용자 메시지에 붙인다. 이미지가 있으면 시간 제한이 LLM_IMAGE_TIMEOUT_SECONDS.
"""

import base64
import json
import logging
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from django.conf import settings

logger = logging.getLogger(__name__)


class LLMError(Exception):
    """kind: timeout / network / auth / rate_limit / quota / http / bad_response / empty / disabled / image.
    quota = 결제·사용 한도(크레딧 소진, 지출·사용 한도, insufficient_quota). 다시 보내도 풀리지 않는다.
    image = 보낼 수 없는 이미지(형식·크기). 메시지에는 응답 본문이나 키를 넣지 않는다."""

    def __init__(self, kind, status=None):
        super().__init__(kind)
        self.kind = kind
        self.status = status


IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp")  # 공식 문서의 형식 중 움직이지 않는 것만(GIF는 뺌)
IMAGE_DETAILS = ("low", "high", "auto", "original")
# 2026-11-29 공식 문서(오류 코드): 결제 관련 429는 error.code로 구분하고, error.type이 insufficient_quota일 수 있다.
QUOTA_CODES = frozenset({
    "insufficient_quota",
    "credit_balance_exhausted",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
})


@dataclass(frozen=True)
class Image:
    mime: str  # IMAGE_TYPES 중 하나
    data: bytes


@dataclass
class Message:
    role: str  # "user" / "assistant"
    content: str
    images: tuple = ()  # 사용자 메시지에만. Image 묶음


def check_images(messages):
    """보낼 수 있는 이미지인지 확인. 아니면 LLMError("image"). 이미지 개수."""
    count = 0
    for m in messages:
        for image in m.images:
            if m.role != "user" or not isinstance(image, Image) or image.mime not in IMAGE_TYPES:
                raise LLMError("image")
            if not image.data or len(image.data) > settings.LLM_IMAGE_MAX_BYTES:
                raise LLMError("image")
            count += 1
    if count > settings.LLM_IMAGE_MAX_COUNT:
        raise LLMError("image")
    return count


def image_detail():
    detail = settings.LLM_IMAGE_DETAIL
    return detail if detail in IMAGE_DETAILS else "low"


class Provider:
    """회사별 어댑터. request()는 (주소, 헤더, 본문 dict), parse()는 응답 JSON에서 답변 글을 꺼낸다."""

    name = ""

    def request(self, *, model, api_key, system, messages, max_output_tokens, reasoning_effort):
        raise NotImplementedError

    def parse(self, data):
        raise NotImplementedError


class OpenAIProvider(Provider):
    """OpenAI Responses API (POST /v1/responses). 2026-10-31 공식 문서 기준:
    instructions = 시스템 지침, input = 역할별 메시지, max_output_tokens(추론 토큰 포함, 최소 16),
    reasoning.effort(none/low/…), store=false(대화를 OpenAI 쪽에 저장하지 않음).
    이미지가 있는 메시지는 2026-11-29 공식 문서 기준 content 배열로 보낸다:
    {"type":"input_text","text":…} + {"type":"input_image","image_url":"data:<mime>;base64,…","detail":…}
    (detail은 input_image 바로 아래 칸, low/high/auto/original, 안 보내면 auto). 이미지가 없으면 예전처럼 글 그대로.
    답변 글은 output 배열에서 type="message" 항목의 content 중 type="output_text"."""

    name = "openai"
    url = "https://api.openai.com/v1/responses"

    def request(self, *, model, api_key, system, messages, max_output_tokens, reasoning_effort):
        body = {
            "model": model,
            "instructions": system,
            "input": [self.message(m) for m in messages],
            "max_output_tokens": max_output_tokens,
            "store": False,
        }
        if reasoning_effort:
            body["reasoning"] = {"effort": reasoning_effort}
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        return self.url, headers, body

    @staticmethod
    def message(m):
        if not m.images:
            return {"role": m.role, "content": m.content}
        parts = [{"type": "input_text", "text": m.content}] if m.content else []
        for image in m.images:
            url = f"data:{image.mime};base64," + base64.b64encode(image.data).decode("ascii")
            parts.append({"type": "input_image", "image_url": url, "detail": image_detail()})
        return {"role": m.role, "content": parts}

    def parse(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("output"), list):
            raise LLMError("bad_response")
        texts, refusals = [], []
        for item in data["output"]:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
                    refusals.append(part["refusal"])
        text = "\n".join(t for t in texts if t.strip()).strip() or "\n".join(refusals).strip()
        if not text:
            # 출력 한도를 추론에 다 써서 글이 없는 경우 등(status=incomplete)
            raise LLMError("empty")
        return text


PROVIDERS = {p.name: p for p in [OpenAIProvider()]}


def is_enabled():
    return settings.LLM_PROVIDER in PROVIDERS and bool(settings.LLM_API_KEY) and bool(settings.LLM_MODEL)


def _send(url, headers, body, timeout):
    """실제 HTTP 요청. (상태 코드, 응답 바이트). 연결 실패·시간 초과는 LLMError."""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        finally:
            exc.close()
    except (TimeoutError, socket.timeout):
        raise LLMError("timeout") from None
    except urllib.error.URLError as exc:
        kind = "timeout" if isinstance(exc.reason, (TimeoutError, socket.timeout)) else "network"
        raise LLMError(kind) from None
    except OSError:
        raise LLMError("network") from None


def _error_fields(raw):
    """OpenAI 오류 응답에서 (code, type)만(메시지 본문은 쓰지 않는다). 각각 40자까지."""
    try:
        err = json.loads(raw.decode("utf-8")).get("error") or {}
        if not isinstance(err, dict):
            return "", ""
        return str(err.get("code") or "")[:40], str(err.get("type") or "")[:40]
    except (ValueError, AttributeError, UnicodeDecodeError):
        return "", ""


def _error_kind(status, code, type_):
    if status in (401, 403):
        return "auth"
    if code in QUOTA_CODES or type_ in QUOTA_CODES:
        return "quota"
    if status == 429:
        return "rate_limit"
    return "http"


@dataclass(frozen=True)
class Usage:
    """응답의 사용 토큰 수. 응답에 없거나 숫자가 아니면 None."""

    input_tokens: int | None = None
    output_tokens: int | None = None


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def parse_usage(data):
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return Usage()
    return Usage(_count(usage.get("input_tokens")), _count(usage.get("output_tokens")))


def complete(system, messages, max_output_tokens=None, timeout=None):
    """시스템 지침 + 메시지 → 답변 글. 실패하면 LLMError. max_output_tokens를 주지 않으면 settings.LLM_MAX_OUTPUT_TOKENS.
    timeout을 주지 않으면 이미지가 있을 때 LLM_IMAGE_TIMEOUT_SECONDS, 없으면 LLM_TIMEOUT_SECONDS."""
    return complete_with_usage(system, messages, max_output_tokens, timeout)[0]


def complete_with_usage(system, messages, max_output_tokens=None, timeout=None):
    """complete와 같고 (답변 글, Usage)를 돌려준다."""
    if not is_enabled():
        raise LLMError("disabled")
    images = check_images(messages)
    if timeout is None:
        timeout = settings.LLM_IMAGE_TIMEOUT_SECONDS if images else settings.LLM_TIMEOUT_SECONDS
    provider = PROVIDERS[settings.LLM_PROVIDER]
    url, headers, body = provider.request(
        model=settings.LLM_MODEL,
        api_key=settings.LLM_API_KEY,
        system=system,
        messages=messages,
        max_output_tokens=max_output_tokens or settings.LLM_MAX_OUTPUT_TOKENS,
        reasoning_effort=settings.LLM_REASONING_EFFORT,
    )
    started = time.monotonic()
    log = {"provider": provider.name, "model": settings.LLM_MODEL}
    if images:
        log["images"] = images
    try:
        status, raw = _send(url, headers, body, timeout)
    except LLMError as exc:
        logger.warning("LLM 호출 실패 %s kind=%s %.1fs", log, exc.kind, time.monotonic() - started)
        raise
    elapsed = time.monotonic() - started
    if status != 200:
        code, type_ = _error_fields(raw)
        kind = _error_kind(status, code, type_)
        logger.warning("LLM 호출 실패 %s status=%s kind=%s code=%s %.1fs", log, status, kind, code or type_, elapsed)
        raise LLMError(kind, status)
    try:
        data = json.loads(raw.decode("utf-8"))
        text = provider.parse(data)
    except LLMError as exc:
        logger.warning("LLM 응답 처리 실패 %s kind=%s %.1fs", log, exc.kind, elapsed)
        raise
    except (ValueError, UnicodeDecodeError):
        logger.warning("LLM 응답 처리 실패 %s kind=bad_response %.1fs", log, elapsed)
        raise LLMError("bad_response") from None
    logger.info("LLM 호출 %s status=200 %.1fs", log, elapsed)
    return text, parse_usage(data)
