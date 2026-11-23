"""라즈베리파이 카메라 사진 수신: POST /api/photos (기기 키).

파이는 하루에 두 가지를 보낸다 (하드웨어 담당 261123_pi_timelapse.py).
  kind=daily  : 그날 12:00 무렵 사진 1장(JPG) → 일반 사진처럼 긴 변 1600px로 줄여 저장.
                같은 화분·같은 날짜의 기기 사진이 이미 있으면 바꿔 넣는다(파이가 다시 보내도 1장).
  kind=growth : 날마다 1장씩 이어 붙인 성장 GIF → 움직임을 살리려고 줄이지 않고 그대로 저장.
                화분마다 최신 1개만 남긴다(매일 저녁 새로 만들어 보내므로).

요청: multipart/form-data, 헤더 X-API-Key = 기기 키(센서 전송과 같은 키)
  image     파일 (필수)
  kind      daily | growth (필수)
  channel   1~4, 기기의 토양수분 채널 → 촬영 시각에 그 채널에 연결돼 있던 화분(채널 연결 기록 ChannelPeriod 기준,
            기록이 없으면 지금 연결된 화분). 없으면 그 시각에 연결된 화분이 하나일 때 그 화분.
            밀린 사진을 한꺼번에 보내도 찍은 때의 화분에 붙는다.
  taken_at  촬영 시각, 서울 시각 ISO (예: 2026-11-23T12:00:00). 없으면 지금
응답: 201 {"id", "plant", "kind", "replaced"} / 키 401 / 형식 400
"""

import io
import uuid

from django import forms
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from PIL import Image, UnidentifiedImageError

from .api import JsonResponse, _device_for_key
from .devices import ChannelMap, parse_time
from .models import Plant, PlantPhoto
from .photos import MAX_UPLOAD_BYTES, resize_image
from .removal import _delete_files

MAX_GROWTH_BYTES = 10 * 1024 * 1024   # 성장 GIF는 날이 갈수록 커지므로 사진보다 넉넉히


def _bad(message):
    return JsonResponse({"error": message}, status=400)


def _plant_for(device, channel_text, taken_at):
    """촬영 시각에 그 채널에 연결돼 있던 화분을 찾는다. (화분, 오류 문장)"""
    links = ChannelMap.load(device).at(taken_at)
    if channel_text:
        try:
            channel = int(channel_text)
        except ValueError:
            return None, "channel은 1~4 숫자여야 해요."
        for link in links:
            if link.channel == channel:
                return Plant.objects.get(pk=link.plant_id), None
        return None, f"찍은 시각에 {channel}번 채널에 연결된 화분이 없어요. '내 기기'에서 채널과 화분을 연결해 주세요."
    if len(links) == 1:
        return Plant.objects.get(pk=links[0].plant_id), None
    return None, "화분이 여러 개라 channel이 필요해요."


def _delete(photos):
    """사진 행을 지우고, 파일은 DB 저장이 확정된 뒤에 지운다(저장이 실패하면 예전 사진 파일이 남는다)."""
    names = [photo.image.name for photo in photos if photo.image]
    storage = PlantPhoto._meta.get_field("image").storage
    for photo in photos:
        photo.delete()
    transaction.on_commit(lambda: _delete_files(storage, names))  # 실패해도 응답은 그대로(로그는 예외 이름만)


@csrf_exempt
@require_POST
def receive_photo(request):
    device = _device_for_key(request.headers.get("X-API-Key", "").strip())
    if device is None:
        return JsonResponse({"error": "X-API-Key가 없거나 맞지 않아요."}, status=401)

    upload = request.FILES.get("image")
    if upload is None:
        return _bad("image 파일이 필요해요.")
    kind = request.POST.get("kind", "")
    if kind not in ("daily", "growth"):
        return _bad("kind는 daily 또는 growth여야 해요.")
    taken_text = request.POST.get("taken_at", "").strip()
    try:
        taken_at = parse_time(taken_text) if taken_text else timezone.now()
    except (ValueError, TypeError):
        return _bad("taken_at은 2026-11-23T12:00:00 같은 형식이어야 해요.")
    plant, error = _plant_for(device, request.POST.get("channel", "").strip(), taken_at)
    if error:
        return _bad(error)

    if kind == "daily":
        if upload.size > MAX_UPLOAD_BYTES:
            return _bad("사진은 5MB 이하만 올릴 수 있어요.")
        try:
            content, ext = resize_image(upload)
        except forms.ValidationError as e:
            return _bad(" ".join(e.messages))
        source = "pi_daily"
        day = timezone.localtime(taken_at).date()
        old = [p for p in PlantPhoto.objects.filter(plant=plant, source=source)
               if timezone.localtime(p.taken_at).date() == day]
    else:
        if upload.size > MAX_GROWTH_BYTES:
            return _bad("성장 GIF는 10MB 이하만 올릴 수 있어요.")
        data = upload.read()
        try:
            with Image.open(io.BytesIO(data)) as img:
                if img.format != "GIF":
                    return _bad("성장 사진은 GIF만 올릴 수 있어요.")
        except (UnidentifiedImageError, OSError):
            return _bad("GIF 파일을 열 수 없어요.")
        content, ext = ContentFile(data), "gif"
        source = "pi_growth"
        old = list(PlantPhoto.objects.filter(plant=plant, source=source))

    with transaction.atomic():
        _delete(old)
        photo = PlantPhoto(plant=plant, taken_at=taken_at, source=source)
        photo.image.save(f"{uuid.uuid4().hex}.{ext}", content, save=False)
        photo.save()

    return JsonResponse({"id": photo.id, "plant": plant.slot, "kind": kind, "replaced": bool(old)}, status=201)
