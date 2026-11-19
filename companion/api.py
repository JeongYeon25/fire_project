"""Pi LCD 화면용 기기 API. 인증은 센서 전송과 같은 기기 키(X-API-Key, DB의 키 해시).

- 키가 없거나 틀리면(보관한 기기·재발급 전 키 포함) 401, 키는 맞는데 device_id가 그 기기가 아니면 403.
- POST /api/visits: 본문 형식이 틀리면 400, 그 밖에는 잘못된 줄을 건너뛰고 항상 200 {"saved", "skipped"}
  (Pi는 200이 아니면 같은 줄을 다시 보낸다). 메일·알림·LLM은 부르지 않는다.
- GET /api/diary/latest?device_id=…: 그 기기의 가장 최근 일기 200, 없으면 404. LLM은 부르지 않는다(DB만 읽음).
- 일기를 만드는 공개 주소는 없다(관리 명령·scheduler·내 기기 화면 버튼만).
"""

from django.conf import settings
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from plants.api import JsonResponse, _parse_json
from plants.models import SensorDevice

from .models import DeviceDiary
from .services import MOODS, save_visits

UNAUTHORIZED = "X-API-Key가 없거나 맞지 않아요."
FORBIDDEN = "등록되지 않은 기기이거나 이 기기의 키가 아니에요."


def _key_device(request):
    key = request.headers.get("X-API-Key", "").strip()
    return SensorDevice.for_key(key) if key else None


def _device_id(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


@csrf_exempt
@require_POST
def receive_visits(request):
    device = _key_device(request)
    if device is None:
        return JsonResponse({"error": UNAUTHORIZED}, status=401)
    data, json_error = _parse_json(request)
    if json_error:
        return JsonResponse({"error": json_error}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "JSON 객체로 보내 주세요."}, status=400)
    device_id = _device_id(data.get("device_id"))
    if device_id is None:
        return JsonResponse({"error": "device_id가 필요해요."}, status=400)
    rows = data.get("visits")
    if not isinstance(rows, list):
        return JsonResponse({"error": "visits는 배열이어야 해요."}, status=400)
    if len(rows) > settings.DEVICE_MAX_ROWS:
        return JsonResponse({"error": f"visits는 한 번에 {settings.DEVICE_MAX_ROWS}줄까지 보낼 수 있어요."}, status=400)
    if device.device_id != device_id:
        return JsonResponse({"error": FORBIDDEN}, status=403)

    saved, skipped = save_visits(device, list(enumerate(rows)))
    return JsonResponse({"saved": saved, "skipped": [{"index": i, "reason": reason} for i, reason in skipped]})


@csrf_exempt
@require_GET
@never_cache
def latest_diary(request):
    device = _key_device(request)
    if device is None:
        return JsonResponse({"error": UNAUTHORIZED}, status=401)
    device_id = _device_id(request.GET.get("device_id"))
    if device_id is None:
        return JsonResponse({"error": "device_id가 필요해요."}, status=400)
    if device.device_id != device_id:
        return JsonResponse({"error": FORBIDDEN}, status=403)
    diary = DeviceDiary.objects.filter(device=device).order_by("-date", "-created_at").first()
    if diary is None:
        return JsonResponse({"error": "아직 일기가 없어요."}, status=404)
    lines = diary.lines if isinstance(diary.lines, dict) else {}
    return JsonResponse(
        {
            "date": diary.date.isoformat(),
            "created_at": timezone.localtime(diary.created_at).isoformat(timespec="seconds"),
            "diary": diary.diary,
            "lines": {mood: list(lines.get(mood) or []) for mood in MOODS},
        }
    )
