"""식물과 나눈 대화를 식물 일기 재료로 쓰는 도우미.

대화로 쓰는 일기는 '식물이 쓴 일기'(companion.PlantDiary, 화분 기준 하루 하나)로 합쳐졌다. 일기를 만드는 코드는
companion/services.py(generate_plant_diary, run_due)에 있고, 여기에는 그 재료(그날 대화 쌍)와 안내 문구용 회사 이름만 남긴다.

예전 대화 일기(DiaryEntry source="talk")와 자동 생성 기록(TalkDiaryRun)·버튼 횟수(TalkDiaryUsage)는 지우지 않고 남겨 둔다
(내 다이어리 목록에는 보이지 않음, 정리는 따로 승인한 뒤).
"""

from datetime import datetime, time

from django.conf import settings
from django.utils import timezone

from advisor.models import TalkMessage

PROVIDER_LABELS = {"openai": "OpenAI"}


def provider_label():
    """안내 문구에 쓰는 AI 회사 이름."""
    return PROVIDER_LABELS.get(settings.LLM_PROVIDER, "AI 회사")


def day_start(now):
    local = timezone.localtime(now)
    return timezone.make_aware(datetime.combine(local.date(), time.min), local.tzinfo)


def today_pairs(user, plant, now):
    """그날 0시~now 대화에서 (사용자 말, 식물 답) 쌍. 답이 오류 안내면 뺀다. 최근 TALK_DIARY_PAIRS쌍, 오래된 순."""
    rows = list(
        TalkMessage.objects.filter(owner=user, plant=plant, created_at__gte=day_start(now), created_at__lte=now)
        .order_by("created_at", "id")
        .values_list("role", "content", "is_error")
    )
    pairs = []
    for (role, said, _), (next_role, reply, is_error) in zip(rows, rows[1:]):
        if role == TalkMessage.USER and next_role == TalkMessage.PLANT and not is_error:
            pairs.append((said, reply))
    return pairs[-settings.TALK_DIARY_PAIRS:] if settings.TALK_DIARY_PAIRS > 0 else pairs
