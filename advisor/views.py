"""식물 상담소 API (홈 화면의 식물 상담소에서 쓴다).

- POST /plants/<pk>/chat/          질문 (JSON {question}, 사진을 붙이면 multipart question·photo)
- GET  /plants/<pk>/chat/history/  그 화분의 최근 대화·추천 질문·안내 (화분을 바꿀 때)
- POST /plants/<pk>/chat/clear/    그 화분의 대화 전체 지우기
식물과 대화(홈 화면, 식물 말투 놀이 — talk.py):
- POST /plants/<pk>/talk/          말 걸기
- GET  /plants/<pk>/talk/history/  그 화분의 최근 대화·추천 말·안내
- POST /plants/<pk>/talk/clear/    그 화분의 식물과 대화 전체 지우기
다른 사람 화분은 404. 질문·답변 원문은 로그에 남기지 않는다. 글은 JSON 문자열로만 보내고 화면에서는 textContent로 넣는다.
"""

import json

from django.contrib import messages
from django.http import JsonResponse as _JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from accounts.decorators import app_view
from plants.models import Plant
from plants.text import josa

from . import services, talk


def JsonResponse(data, status=200):
    return _JsonResponse(data, status=status, json_dumps_params={"ensure_ascii": False})


def message_json(m):
    at = timezone.localtime(m.created_at)
    # 템플릿의 {{ created_at|date:"n/j H:i" }}와 같은 모양
    data = {"role": m.role, "content": m.content, "is_error": m.is_error, "at": f"{at.month}/{at.day} {at:%H:%M}"}
    photo_id = getattr(m, "photo_id", None)  # 상담소 대화만 사진이 붙는다(식물과 대화는 칸이 없음)
    if photo_id:
        data["photo"] = reverse("plants:photo_file", args=[photo_id])
    return data


# 사진 질문 본문 상한(사진 5MB + 질문·여유). 이보다 크면 파일을 받기 전에 거절한다.
PHOTO_REQUEST_MAX = 6 * 1024 * 1024


def read_question(request):
    """(질문 글, 사진 또는 None). 형식이 틀리면 ValueError(안내 문구)."""
    if request.content_type == "multipart/form-data":
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > PHOTO_REQUEST_MAX:
            raise ValueError(services.PHOTO_TOO_BIG_TEXT)
        return request.POST.get("question", ""), request.FILES.get("photo")
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("잘못된 요청이에요.") from None
    return (data.get("question") if isinstance(data, dict) else None), None


def counsel_url(plant):
    return reverse("plants:home") + f"?ask={plant.pk}#plant-counsel"


def talk_url(plant):
    return reverse("plants:home") + f"?talk={plant.pk}#plant-talk"


@app_view
@require_POST
def chat_ask(request, pk):
    plant = get_object_or_404(Plant.objects.select_related("crop"), pk=pk, owner=request.user)
    try:
        text, image = read_question(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        result = services.ask(request.user, plant, text, image=image)
    except services.ChatRefused as exc:
        return JsonResponse(
            {"error": exc.message, "remaining": services.remaining(request.user), "photo_remaining": services.photo_remaining(request.user)},
            status=exc.status,
        )
    return JsonResponse(
        {
            "plant": plant.pk,
            "question": message_json(result.question),
            "answer": message_json(result.answer),
            "remaining": services.remaining(request.user),
            "photo_remaining": services.photo_remaining(request.user),
            "photo_count": services.counsel_photos(plant).count(),
        }
    )


@app_view
@never_cache
@require_GET
def chat_history(request, pk):
    plant = get_object_or_404(Plant.objects.select_related("crop"), pk=pk, owner=request.user)
    chat = services.panel_context(request.user, plant)
    return JsonResponse(
        {
            "plant": plant.pk,
            "enabled": chat["enabled"],
            "messages": [message_json(m) for m in chat["messages"]],
            "suggestions": chat["suggestions"],
            "note": chat["note"],
            "remaining": chat["remaining"],
            "photo_remaining": chat["photo_remaining"],
            "photo_count": chat["photo_count"],
        }
    )


@app_view
@require_POST
def chat_clear(request, pk):
    plant = get_object_or_404(Plant, pk=pk, owner=request.user)
    removed, photos = services.clear(request.user, plant)
    if "application/json" in request.headers.get("Accept", ""):
        return JsonResponse({"cleared": removed, **({"photos": photos} if photos else {})})
    extra = f" 상담소 사진 {photos}장도 함께 지웠어요." if photos else ""
    messages.success(request, f"{josa(plant.title, '과', '와')} 나눈 상담소 대화를 지웠어요.{extra}")
    return redirect(counsel_url(plant))


@app_view
@require_POST
def talk_ask(request, pk):
    plant = get_object_or_404(Plant.objects.select_related("crop"), pk=pk, owner=request.user)
    try:
        data = json.loads(request.body.decode("utf-8"))
        text = data.get("question") if isinstance(data, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "잘못된 요청이에요."}, status=400)
    try:
        result = talk.talk(request.user, plant, text)
    except services.ChatRefused as exc:
        return JsonResponse({"error": exc.message, "remaining": talk.remaining(request.user)}, status=exc.status)
    return JsonResponse(
        {
            "plant": plant.pk,
            "question": message_json(result.said),
            "answer": message_json(result.reply),
            "remaining": talk.remaining(request.user),
        }
    )


@app_view
@never_cache
@require_GET
def talk_history(request, pk):
    plant = get_object_or_404(Plant.objects.select_related("crop"), pk=pk, owner=request.user)
    panel = talk.panel_context(request.user, plant)
    return JsonResponse(
        {
            "plant": plant.pk,
            "enabled": panel["enabled"],
            "messages": [message_json(m) for m in panel["messages"]],
            "suggestions": panel["suggestions"],
            "note": panel["note"],
            "greeting": panel["greeting"],
            "remaining": panel["remaining"],
        }
    )


@app_view
@require_POST
def talk_clear(request, pk):
    plant = get_object_or_404(Plant, pk=pk, owner=request.user)
    removed = talk.clear(request.user, plant)
    if "application/json" in request.headers.get("Accept", ""):
        return JsonResponse({"cleared": removed})
    messages.success(request, f"{josa(plant.title, '과', '와')} 나눈 대화를 지웠어요.")
    return redirect(talk_url(plant))
