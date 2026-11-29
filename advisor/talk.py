"""식물과 대화(홈 화면): 말 하나 처리(검사 → 한도 → 저장 → AI 호출 → 저장)와 화면용 데이터.

식물 말투 놀이라 관리 조언은 식물 상담소(services.py)로 안내한다. 횟수(TalkUsage)·기록(TalkMessage)은 상담소와 따로 둔다.
사용자 말·답 원문은 로그에 남기지 않는다(llm.complete도 남기지 않음).
"""

import re
from dataclasses import dataclass

from django.conf import settings
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from plants.services import DARK, NODATA, OFFLINE, OK, SICK, THIRSTY, plant_status

from . import llm
from .models import TalkMessage, TalkUsage
from .services import ChatRefused
from .talk_context import MOOD_GLAD, MOOD_SAD, MOOD_VERY_SAD, build_talk_context, last_visit, render_talk_context, visit_mood
from .talk_prompts import build_talk_system, wrap_talk

DISABLED_TEXT = "식물과 대화는 준비 중이에요."
USER_LIMIT_TEXT = "오늘 대화는 여기까지예요. 내일 다시 말을 걸어 주세요."
GLOBAL_LIMIT_TEXT = "오늘은 대화가 많아 여기까지 받을게요. 내일 다시 말을 걸어 주세요."
ERROR_TEXTS = {
    "timeout": "식물이 대답하는 데 너무 오래 걸렸어요. 잠시 후 다시 말을 걸어 주세요.",
    "rate_limit": "지금 대화 요청이 많아요. 잠시 후 다시 말을 걸어 주세요.",
    "auth": "식물과 대화 연결 설정을 확인해야 해요. 관리자에게 알려 주세요.",
    "quota": "식물과 대화의 이번 사용량이 모두 찼어요. 관리자에게 알려 주세요.",
}
DEFAULT_ERROR_TEXT = "식물이 대답하지 못했어요. 잠시 후 다시 말을 걸어 주세요."

SUGGESTIONS = ["오늘 기분 어때?", "목말라?", "뭐 하고 있었어?"]
WAITING_NOTES = {
    NODATA: "센서를 연결하기 전이라 식물이 자기 몸 상태를 아직 잘 몰라요.",
    OFFLINE: "센서 값이 끊겨서 식물이 요즘 몸 상태를 잘 몰라요.",
}


# 첫 인사(대화가 비었을 때 칩 위 한 줄). LLM 없이 규칙으로 만든다. 상태·기분은 규칙 판정·방문 기록 그대로.
GREETING_OPEN = {
    MOOD_GLAD: "안녕하세요, 주인님! 와아, 반가워요~",
    MOOD_SAD: "주인님~ 조금 보고 싶었어요.",
    MOOD_VERY_SAD: "흥, 주인님 오랜만이에요… 헤헤, 그래도 반가워요!",
    None: "안녕하세요, 주인님!",
}
GREETING_STATE = {
    OK: "오늘은 쑥쑥 잘 크고 있어요~",
    THIRSTY: "오늘은 목이 말라요~ 꼬르륵.",
    DARK: "오늘은 햇빛이 그리워요~",
    SICK: "오늘은 목도 마르고 햇빛도 그리워요~",
    NODATA: "아직 센서가 없어서 제 상태는 잘 모르겠지만, 말 걸어 줘서 반가워요!",
    OFFLINE: "센서가 잠깐 쉬고 있어서 요즘 제 상태는 잘 모르겠어요~",
}
# 화면 글꼴에서 깨지는 이모지·그림 문자는 답에서 뺀다(지침으로도 막지만 한 번 더).
EMOJI_RE = re.compile("[🀀-🫿☀-➿⬀-⯿️‍]")


def provider_label():
    """안내 문구에 쓰는 AI 회사 이름(대화 일기 안내). diary.talk_diary.provider_label과 같은 값."""
    from diary.talk_diary import provider_label as label

    return label()


def greeting(plant, status, now=None):
    """첫 인사 한 줄. 센서 연결 전·끊김이면 기분(방문) 대신 상태 문장만."""
    now = now or timezone.now()
    state_line = GREETING_STATE.get(status.state, GREETING_STATE[OK])
    if status.state in (NODATA, OFFLINE):
        return f"{GREETING_OPEN[None]} {state_line}"
    visit = last_visit(plant, now)
    mood = visit_mood((now - visit).total_seconds() / 3600) if visit else None
    return f"{GREETING_OPEN[mood]} {state_line}"


@dataclass
class TalkResult:
    said: TalkMessage
    reply: TalkMessage


def clean_text(text):
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        raise ChatRefused("할 말을 적어 주세요.", 400)
    if len(text) > settings.TALK_INPUT_MAX:
        raise ChatRefused(f"말은 {settings.TALK_INPUT_MAX}자까지 적을 수 있어요.", 400)
    return text


def clean_reply(text):
    """답을 한 줄 글로 정리하고 TALK_REPLY_MAX자를 넘으면 그 안의 마지막 문장 끝에서 자른다."""
    text = " ".join(EMOJI_RE.sub("", text or "").split())
    limit = settings.TALK_REPLY_MAX
    if len(text) <= limit:
        return text
    cut = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.!?…~요다]\s", cut + " ")]
    return cut[: ends[-1]].strip() if ends else cut.rstrip() + "…"


def today(now=None):
    return timezone.localdate(now or timezone.now())


def used_today(user, now=None):
    return TalkUsage.objects.filter(owner=user, date=today(now)).values_list("count", flat=True).first() or 0


def remaining(user, now=None):
    """오늘 남은 대화 수. 사용자 한도가 꺼져 있으면(0) None."""
    limit = settings.TALK_DAILY_LIMIT
    if limit <= 0:
        return None
    return max(0, limit - used_today(user, now))


def check_limits(user, now=None):
    if settings.TALK_DAILY_LIMIT > 0 and used_today(user, now) >= settings.TALK_DAILY_LIMIT:
        raise ChatRefused(USER_LIMIT_TEXT, 429)
    if settings.TALK_GLOBAL_DAILY_LIMIT > 0:
        total = TalkUsage.objects.filter(date=today(now)).aggregate(n=Sum("count"))["n"] or 0
        if total >= settings.TALK_GLOBAL_DAILY_LIMIT:
            raise ChatRefused(GLOBAL_LIMIT_TEXT, 429)


def count_talk(user, now=None):
    """AI를 부르기 전에 센다(실패한 말도 한도에 들어간다)."""
    usage, _ = TalkUsage.objects.get_or_create(owner=user, date=today(now))
    TalkUsage.objects.filter(pk=usage.pk).update(count=F("count") + 1)


def recent_pairs(plant, before_id, pairs=None):
    """직전 대화(말 + 정상 답) 쌍. 오류 안내 답은 뺀다. [Message, …] 오래된 순."""
    pairs = settings.TALK_HISTORY_PAIRS if pairs is None else pairs
    if pairs <= 0:
        return []
    rows = list(TalkMessage.objects.filter(plant=plant, id__lt=before_id).order_by("-created_at", "-id")[: pairs * 4])
    rows.reverse()
    found = []
    for prev, cur in zip(rows, rows[1:]):
        if prev.role == TalkMessage.USER and cur.role == TalkMessage.PLANT and not cur.is_error:
            found.append([llm.Message("user", wrap_talk(prev.content)), llm.Message("assistant", cur.content)])
    return [m for pair in found[-pairs:] for m in pair]


def talk(user, plant, text, now=None):
    """말 하나 처리. 다른 사람 화분은 뷰에서 404로 막는다(여기서도 확인)."""
    if plant.owner_id != user.pk:
        raise ChatRefused("화분을 찾을 수 없어요.", 404)
    said_text = clean_text(text)
    if not llm.is_enabled():
        raise ChatRefused(DISABLED_TEXT, 503)
    with transaction.atomic():
        check_limits(user, now)
        count_talk(user, now)
        said = TalkMessage.objects.create(owner=user, plant=plant, role=TalkMessage.USER, content=said_text)

    system = build_talk_system(render_talk_context(build_talk_context(plant, now)))
    messages = recent_pairs(plant, said.id) + [llm.Message("user", wrap_talk(said_text))]
    try:
        content, is_error = clean_reply(llm.complete(system, messages, max_output_tokens=settings.TALK_MAX_OUTPUT_TOKENS)), False
        if not content:
            content, is_error = DEFAULT_ERROR_TEXT, True
    except llm.LLMError as exc:
        content, is_error = ERROR_TEXTS.get(exc.kind, DEFAULT_ERROR_TEXT), True
    reply = TalkMessage.objects.create(owner=user, plant=plant, role=TalkMessage.PLANT, content=content, is_error=is_error)
    return TalkResult(said, reply)


def clear(user, plant):
    return TalkMessage.objects.filter(owner=user, plant=plant).delete()[0]


def panel_context(user, plant, status=None):
    """식물과 대화에서 고른 화분의 기록·추천 말·안내."""
    status = status or plant_status(plant)
    shown = list(TalkMessage.objects.filter(owner=user, plant=plant).order_by("-created_at", "-id")[: settings.TALK_HISTORY_SHOWN])
    shown.reverse()
    return {
        "enabled": llm.is_enabled(),
        "messages": shown,
        "remaining": remaining(user),
        "suggestions": SUGGESTIONS,
        "note": WAITING_NOTES.get(status.state, ""),
        "greeting": greeting(plant, status),
        "max_len": settings.TALK_INPUT_MAX,
        "disabled_text": DISABLED_TEXT,
        "ai_company": provider_label(),
    }
