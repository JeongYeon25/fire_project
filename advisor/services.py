"""식물 상담: 질문 하나 처리(검사 → 한도 → 저장 → AI 호출 → 저장)와 상세 팝업용 데이터.

사진 질문(질문 1개에 사진 1장):
- 사진첩과 같은 검사(이미지만, 5MB 이하)를 하고 긴 변 1600px로 줄여 PlantPhoto(source="counsel")로 저장한다.
- LLM에는 저장한 사진을 긴 변 CHAT_PHOTO_LLM_SIDE(1024px) JPEG로 줄여 보낸다(GIF는 첫 장면, 투명한 곳은 흰 바탕).
- 한도는 글 질문과 따로 센다(ChatUsage.photo_count). 실패도 센다. 사진 검사에서 거절되면 세지 않는다.
- 정상 답은 그 사진의 diagnosis에도 넣는다(사진 팝업에 보임). 상담소 대화를 지우면 그 화분의 상담소 사진도 지운다.
- 사용 토큰 수는 advisor.usage 로그에 숫자만 남긴다(사진·질문·답 원문은 남기지 않음).
"""

import logging
import uuid
from dataclasses import dataclass

from django import forms
from django.conf import settings
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from plants.models import PlantPhoto
from plants.photos import MAX_UPLOAD_BYTES, resize_image, small_jpeg
from plants.removal import _delete_files, delete_photo_rows
from plants.services import NODATA, OFFLINE, plant_status

from . import llm
from .context import build_context, render_context, render_photo_moment
from .models import ChatMessage, ChatUsage
from .prompts import PAST_PHOTO_NOTE, PHOTO_DEFAULT_QUESTION, PHOTO_NOTE, build_system, wrap_question

usage_logger = logging.getLogger("advisor.usage")

DISABLED_TEXT = "식물 상담소는 준비 중이에요."
USER_LIMIT_TEXT = "오늘 질문은 여기까지예요. 내일 다시 물어봐 주세요."
GLOBAL_LIMIT_TEXT = "오늘은 식물 상담소 질문이 많아 여기까지 받을게요. 내일 다시 물어봐 주세요."
ERROR_TEXTS = {
    "timeout": "AI가 답하는 데 너무 오래 걸렸어요. 잠시 후 다시 물어봐 주세요.",
    "rate_limit": "지금 식물 상담소 요청이 많아요. 잠시 후 다시 물어봐 주세요.",
    "auth": "식물 상담소 연결 설정을 확인해야 해요. 관리자에게 알려 주세요.",
    "quota": "식물 상담소의 이번 사용량이 모두 찼어요. 관리자에게 알려 주세요.",
}
DEFAULT_ERROR_TEXT = "AI 답변을 받지 못했어요. 잠시 후 다시 물어봐 주세요."
PHOTO_USER_LIMIT_TEXT = "오늘 사진 질문은 여기까지예요. 글로 묻는 건 계속할 수 있어요."
PHOTO_GLOBAL_LIMIT_TEXT = "오늘은 사진 질문이 많아 여기까지 받을게요. 글로 묻는 건 계속할 수 있어요."
PHOTO_TOO_BIG_TEXT = f"사진은 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB 이하만 올릴 수 있어요."
PHOTO_ERROR_TEXTS = {  # 사진 질문일 때 ERROR_TEXTS 대신
    "timeout": "사진을 보고 답하는 데 너무 오래 걸렸어요. 잠시 후 다시 물어봐 주세요.",
    "image": "사진을 보내지 못했어요. 다른 사진으로 다시 물어봐 주세요.",
}

SUGGESTIONS = ["왜 이런 상태예요?", "오늘 뭐 해야 해요?", "물은 언제 줘요?"]
WAITING_SUGGESTIONS = ["센서 없이 뭘 할 수 있어요?", "오늘 뭐 해야 해요?"]
WAITING_NOTES = {
    NODATA: "센서 값이 없어서 일반적인 관리법만 알려 드려요.",
    OFFLINE: "센서 값이 끊겨서 끊기기 전 기록까지만 참고해요.",
}


class ChatRefused(Exception):
    """AI를 부르지 않고 돌려보내는 경우. status는 HTTP 상태."""

    def __init__(self, message, status):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class ChatResult:
    question: ChatMessage
    answer: ChatMessage


def clean_question(text):
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        raise ChatRefused("질문을 적어 주세요.", 400)
    if len(text) > settings.CHAT_QUESTION_MAX:
        raise ChatRefused(f"질문은 {settings.CHAT_QUESTION_MAX}자까지 적을 수 있어요.", 400)
    return text


def today(now=None):
    return timezone.localdate(now or timezone.now())


def used_today(user, now=None):
    return ChatUsage.objects.filter(owner=user, date=today(now)).values_list("count", flat=True).first() or 0


def photos_used_today(user, now=None):
    return ChatUsage.objects.filter(owner=user, date=today(now)).values_list("photo_count", flat=True).first() or 0


def remaining(user, now=None):
    """오늘 남은 글 질문 수. 사용자 한도가 꺼져 있으면(0) None."""
    limit = settings.CHAT_DAILY_LIMIT
    if limit <= 0:
        return None
    return max(0, limit - used_today(user, now))


def photo_remaining(user, now=None):
    """오늘 남은 사진 질문 수. 사용자 한도가 꺼져 있으면(0) None."""
    limit = settings.CHAT_PHOTO_DAILY_LIMIT
    if limit <= 0:
        return None
    return max(0, limit - photos_used_today(user, now))


def check_limits(user, now=None, photo=False):
    if photo:
        field, user_limit, global_limit = "photo_count", settings.CHAT_PHOTO_DAILY_LIMIT, settings.CHAT_PHOTO_GLOBAL_DAILY_LIMIT
        user_text, global_text = PHOTO_USER_LIMIT_TEXT, PHOTO_GLOBAL_LIMIT_TEXT
        used = photos_used_today(user, now)
    else:
        field, user_limit, global_limit = "count", settings.CHAT_DAILY_LIMIT, settings.CHAT_GLOBAL_DAILY_LIMIT
        user_text, global_text = USER_LIMIT_TEXT, GLOBAL_LIMIT_TEXT
        used = used_today(user, now)
    if user_limit > 0 and used >= user_limit:
        raise ChatRefused(user_text, 429)
    if global_limit > 0:
        total = ChatUsage.objects.filter(date=today(now)).aggregate(n=Sum(field))["n"] or 0
        if total >= global_limit:
            raise ChatRefused(global_text, 429)


def count_question(user, now=None, photo=False):
    """AI를 부르기 전에 센다(실패한 질문도 한도에 들어간다). 사진 질문은 photo_count만 센다."""
    usage, _ = ChatUsage.objects.get_or_create(owner=user, date=today(now))
    field = "photo_count" if photo else "count"
    ChatUsage.objects.filter(pk=usage.pk).update(**{field: F(field) + 1})


def prepare_photo(uploaded):
    """올린 사진 검사·축소(사진첩과 같은 규칙). (ContentFile, 확장자). 거절이면 ChatRefused(400)."""
    if uploaded.size > MAX_UPLOAD_BYTES:
        raise ChatRefused(PHOTO_TOO_BIG_TEXT, 400)
    try:
        return resize_image(uploaded)
    except forms.ValidationError as exc:
        raise ChatRefused(exc.messages[0], 400) from None


def recent_pairs(plant, before_id, pairs=None):
    """직전 대화(질문 + 정상 답변) 쌍. 오류 안내 답은 뺀다. 지난 사진은 다시 보내지 않고 붙어 있었다는 말만. [Message, …] 오래된 순."""
    pairs = settings.CHAT_HISTORY_PAIRS if pairs is None else pairs
    if pairs <= 0:
        return []
    rows = list(ChatMessage.objects.filter(plant=plant, id__lt=before_id).order_by("-created_at", "-id")[: pairs * 4])
    rows.reverse()
    found = []
    for prev, cur in zip(rows, rows[1:]):
        if prev.role == ChatMessage.USER and cur.role == ChatMessage.ASSISTANT and not cur.is_error:
            said = wrap_question(prev.content) + (f"\n{PAST_PHOTO_NOTE}" if prev.photo_id else "")
            found.append([llm.Message("user", said), llm.Message("assistant", cur.content)])
    return [m for pair in found[-pairs:] for m in pair]


def _save_question(user, plant, text, processed, now):
    """한도 확인·세기·질문(과 사진) 저장을 한 트랜잭션으로. 저장하지 못하면 만든 사진 파일을 지운다."""
    is_photo = processed is not None
    storage = PlantPhoto._meta.get_field("image").storage
    saved = []
    try:
        with transaction.atomic():
            check_limits(user, now, photo=is_photo)
            count_question(user, now, photo=is_photo)
            photo = None
            if is_photo:
                content, ext = processed
                photo = PlantPhoto(plant=plant, taken_at=now or timezone.now(), source=PlantPhoto.SOURCE_COUNSEL)
                photo.image.save(f"{uuid.uuid4().hex}.{ext}", content, save=False)
                saved.append(photo.image.name)
                photo.save()
            question = ChatMessage.objects.create(owner=user, plant=plant, role=ChatMessage.USER, content=text, photo=photo)
    except BaseException:
        if saved:
            _delete_files(storage, saved)
        raise
    return question


def _photo_image(photo):
    """LLM에 보낼 사진(JPEG). 파일을 열 수 없으면 LLMError("image")."""
    try:
        return llm.Image("image/jpeg", small_jpeg(photo.image, settings.CHAT_PHOTO_LLM_SIDE))
    except (OSError, ValueError):
        raise llm.LLMError("image") from None


def ask(user, plant, text, now=None, image=None):
    """질문 하나 처리. image = 올린 사진(UploadedFile) 또는 None. 다른 사람 화분은 뷰에서 404로 막는다(여기서도 확인)."""
    if plant.owner_id != user.pk:
        raise ChatRefused("화분을 찾을 수 없어요.", 404)
    is_photo = image is not None
    if is_photo and not (text.strip() if isinstance(text, str) else ""):
        question_text = PHOTO_DEFAULT_QUESTION  # 사진만 올려도 된다
    else:
        question_text = clean_question(text)
    if not llm.is_enabled():
        raise ChatRefused(DISABLED_TEXT, 503)
    processed = prepare_photo(image) if is_photo else None
    question = _save_question(user, plant, question_text, processed, now)

    ctx = build_context(plant, now)
    context_text = render_context(ctx) + (f"\n{render_photo_moment(ctx)}" if is_photo else "")
    system = build_system(context_text, photo=is_photo)
    errors = {**ERROR_TEXTS, **PHOTO_ERROR_TEXTS} if is_photo else ERROR_TEXTS
    try:
        said = wrap_question(question_text)
        if is_photo:
            current = llm.Message("user", f"{said}\n{PHOTO_NOTE}", images=(_photo_image(question.photo),))
        else:
            current = llm.Message("user", said)
        content, usage = llm.complete_with_usage(system, recent_pairs(plant, question.id) + [current])
        is_error = False
        if is_photo:
            usage_logger.info(
                "사진 질문 토큰 model=%s detail=%s input_tokens=%s output_tokens=%s",
                settings.LLM_MODEL, llm.image_detail(), usage.input_tokens, usage.output_tokens,
            )
    except llm.LLMError as exc:
        content, is_error = errors.get(exc.kind, DEFAULT_ERROR_TEXT), True
    answer = ChatMessage.objects.create(owner=user, plant=plant, role=ChatMessage.ASSISTANT, content=content, is_error=is_error)
    if is_photo and not is_error:
        PlantPhoto.objects.filter(pk=question.photo_id).update(diagnosis=content)
    return ChatResult(question, answer)


def counsel_photos(plant):
    return PlantPhoto.objects.filter(plant=plant, source=PlantPhoto.SOURCE_COUNSEL)


def clear(user, plant):
    """그 화분 상담소 대화 전체와 상담소 사진을 지운다(파일은 DB 확정 뒤). (지운 대화 수, 지운 사진 수)."""
    if plant.owner_id != user.pk:
        return 0, 0
    with transaction.atomic():
        removed = ChatMessage.objects.filter(owner=user, plant=plant).delete()[0]
        photos = list(counsel_photos(plant))
        delete_photo_rows(photos)
    return removed, len(photos)


def pick_plant(rows, wanted=None):
    """홈 식물 상담소에서 처음 고를 화분 row. rows = plants.views.plant_rows(user) (내 화분만).
    ?ask=<pk>가 내 화분이면 그것, 아니면(다른 사람 화분·없는 번호 포함) 돌봐 줄 화분 우선, 없으면 첫 화분."""
    if not rows:
        return None
    try:
        wanted = int(wanted) if wanted not in (None, "") else None
    except (TypeError, ValueError):
        wanted = None
    for row in rows:
        if wanted is not None and row["plant"].pk == wanted:
            return row
    return next((r for r in rows if r["status"].has_problem), rows[0])


def provider_label():
    from diary.talk_diary import provider_label as label

    return label()


def panel_context(user, plant, status=None):
    """식물 상담소에서 고른 화분의 기록·추천 질문·안내."""
    status = status or plant_status(plant)
    shown = list(
        ChatMessage.objects.filter(owner=user, plant=plant).order_by("-created_at", "-id")[: settings.CHAT_HISTORY_SHOWN]
    )
    shown.reverse()
    waiting = status.state in (NODATA, OFFLINE)
    return {
        "enabled": llm.is_enabled(),
        "messages": shown,
        "remaining": remaining(user),
        "suggestions": WAITING_SUGGESTIONS if waiting else SUGGESTIONS,
        "note": WAITING_NOTES.get(status.state, ""),
        "max_len": settings.CHAT_QUESTION_MAX,
        "disabled_text": DISABLED_TEXT,
        "photo_remaining": photo_remaining(user),
        "photo_count": counsel_photos(plant).count(),
        "photo_max_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
        "ai_company": provider_label(),
    }
