"""내 기기 화면: 센서 기기 등록·키 발급/재발급·채널 연결·보관.

- 모두 로그인한 사용자 본인의 기기만 다룬다(다른 사람 기기·보관한 기기는 404).
- 기기 키 원문은 DB·세션·메시지에 넣지 않는다. 등록·재발급 POST의 응답 화면에서만 한 번 보여 준다(no-store).
  새로고침으로 같은 POST가 다시 가면 기기가 또 생기거나 키가 또 바뀌므로, 폼마다 한 번만 쓰는 표(nonce)를 넣어 막는다.
"""

import secrets

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from accounts.decorators import app_view
from alerts.services import release_unlinked_sensor_alerts
from companion import services as diary_service

from .devices import archive_device, rebuild_device
from .forms import DeviceAddForm, DeviceChannelForm, DiaryPlantForm, PairForm, first_error
from .models import Plant, SensorDevice, generate_device_id
from .text import josa

NONCE_SESSION = "device_form_nonces"
NONCE_KEEP = 10

STATES = {
    "connected": ("연결됨", "ok"),
    "offline": ("연결 끊김", "offline"),
    "waiting": ("아직 수신 없음", "nodata"),
}


def my_devices(user):
    return SensorDevice.objects.filter(owner=user, archived_at__isnull=True)


def get_my_device(request, pk):
    return get_object_or_404(my_devices(request.user), pk=pk)


def new_nonce(request):
    """폼 한 번에 하나. 여러 탭을 위해 최근 몇 개만 기억한다."""
    nonce = secrets.token_urlsafe(16)
    nonces = request.session.get(NONCE_SESSION, [])[-(NONCE_KEEP - 1):]
    request.session[NONCE_SESSION] = nonces + [nonce]
    return nonce


def use_nonce(request):
    """보낸 표가 아직 안 쓴 것이면 쓰고 True."""
    nonce = request.POST.get("nonce", "")
    nonces = request.session.get(NONCE_SESSION, [])
    if not nonce or nonce not in nonces:
        return False
    nonces.remove(nonce)
    request.session[NONCE_SESSION] = nonces
    return True


def send_url(request):
    """기기가 보낼 주소. .env PUBLIC_BASE_URL이 있으면 그것, 없으면 지금 접속한 주소."""
    if settings.PUBLIC_BASE_URL:
        return settings.PUBLIC_BASE_URL + "/api/readings"
    return request.build_absolute_uri("/api/readings")


def device_row(device):
    label, chip = STATES[device.connection_state()]
    links = [ch for ch in device.channels.all() if ch.plant_id]
    return {"device": device, "state_label": label, "state_chip": chip, "links": links}


def show_key(request, device, raw_key, created):
    context = {"device": device, "raw_key": raw_key, "send_url": send_url(request), "created": created, "nav": "devices"}
    return render(request, "plants/device_key.html", context)


@app_view
@never_cache
def devices(request):
    items = list(my_devices(request.user).prefetch_related("channels__plant"))
    limit = settings.DEVICE_LIMIT_PER_USER
    context = {
        "rows": [device_row(d) for d in items],
        "form": DeviceAddForm(),
        "pair_form": PairForm(owner=request.user),
        "has_plants": Plant.objects.filter(owner=request.user).exists(),
        "limit": limit,
        "can_add": len(items) < limit,
        "nonce": new_nonce(request),
        "nav": "devices",
    }
    return render(request, "plants/devices.html", context)


@app_view
@never_cache
@require_POST
def device_add(request):
    if not use_nonce(request):
        messages.info(request, "이미 처리한 요청이에요. 키가 필요하면 기기 설정에서 다시 발급해 주세요.")
        return redirect("plants:devices")
    form = DeviceAddForm(request.POST)
    if not form.is_valid():
        messages.error(request, "기기를 등록하지 못했어요. " + first_error(form))
        return redirect("plants:devices")
    with transaction.atomic():
        if my_devices(request.user).select_for_update().count() >= settings.DEVICE_LIMIT_PER_USER:
            messages.error(request, f"기기는 {settings.DEVICE_LIMIT_PER_USER}대까지 등록할 수 있어요. 쓰지 않는 기기를 보관한 뒤 다시 등록해 주세요.")
            return redirect("plants:devices")
        name = form.cleaned_data["name"]
        device = SensorDevice.objects.create(owner=request.user, name=name, device_id=generate_device_id(name))
        raw_key = device.issue_key()
    return show_key(request, device, raw_key, created=True)


@app_view
@never_cache
def device_detail(request, pk):
    device = get_my_device(request, pk)
    label, chip = STATES[device.connection_state()]
    context = {
        "device": device,
        "state_label": label,
        "state_chip": chip,
        "form": DeviceChannelForm(device=device),
        "has_plants": Plant.objects.filter(owner=request.user).exists(),
        "send_url": send_url(request),
        "nonce": new_nonce(request),
        "diary_form": DiaryPlantForm(device=device),
        "diary_plant": diary_service.diary_plant_for(device),
        "latest_diary": diary_service.lcd_diary(device),  # 기기 화면(LCD)에 지금 보이는 일기
        "diary_hour": settings.DIARY_HOUR,
        "cooldown": settings.PLANT_DIARY_COOLDOWN_MINUTES,
        "nav": "devices",
    }
    return render(request, "plants/device_detail.html", context)


@app_view
@require_POST
def device_diary_plant(request, pk):
    """LCD 일기를 쓸 화분 고르기(이 기기 채널에 연결된 내 화분 중에서, 비우면 가장 낮은 채널)."""
    device = get_my_device(request, pk)
    form = DiaryPlantForm(request.POST, device=device)
    if not form.is_valid():
        messages.error(request, "일기 화분을 저장하지 못했어요. " + first_error(form))
        return redirect("plants:device", pk=device.pk)
    device.diary_plant = form.cleaned_data["plant"]
    device.save(update_fields=["diary_plant"])
    if device.diary_plant:
        messages.success(request, f"이제 {josa(device.diary_plant.title, '이', '가')} 일기를 써요.")
    else:
        messages.success(request, "가장 낮은 채널에 연결된 화분이 일기를 써요.")
    return redirect("plants:device", pk=device.pk)


DIARY_MESSAGES = {
    diary_service.MADE: ("success", "오늘 일기를 만들었어요. 기기는 다음에 일기를 가져갈 때 새 문장을 보여 줘요."),
    diary_service.NO_PLANT: ("error", "센서 채널에 연결된 화분이 없어 일기를 만들 수 없어요."),
    diary_service.NO_MATERIAL: ("info", "오늘 센서 기록도 식물과 나눈 대화도 없어서 일기를 만들지 않았어요."),
    diary_service.DISABLED: ("info", "식물 일기는 준비 중이에요."),
    diary_service.COOLDOWN: ("info", f"같은 화분의 일기는 {settings.PLANT_DIARY_COOLDOWN_MINUTES}분에 한 번만 만들 수 있어요. 잠시 뒤 다시 눌러 주세요."),
    diary_service.LIMIT: ("error", "오늘 만들 수 있는 횟수를 다 썼어요. 내일 다시 시도해 주세요."),
    diary_service.GLOBAL_LIMIT: ("error", "오늘은 식물 일기 요청이 많아 여기까지 받을게요. 내일 다시 시도해 주세요."),
    diary_service.BUSY: ("info", "일기를 만드는 중이에요. 잠시 뒤 다시 확인해 주세요."),
    diary_service.FAILED: ("error", "일기를 만들지 못했어요. 잠시 뒤 다시 시도해 주세요. 전에 만든 일기는 그대로 있어요."),
}


def safe_next(request, default):
    """폼의 next가 같은 사이트 안의 경로(/로 시작, //·다른 주소·javascript: 아님)면 그것, 아니면 default."""
    target = (request.POST.get("next") or "").strip()
    if (
        target.startswith("/")
        and not target.startswith("//")
        and "\\" not in target
        and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure())
    ):
        return target
    return default


@app_view
@require_POST
def device_diary_now(request, pk):
    """오늘 일기 지금 만들기(주인만): 이 기기가 고른 화분의 식물 일기(센서 기록 + 그날 대화)를 새로 쓴다.
    다이어리의 버튼과 같은 한도(사용자 하루 횟수 합산, 화분당 PLANT_DIARY_COOLDOWN_MINUTES 간격, 호출 상한).
    끝나면 next(같은 사이트 경로만)로, 없으면 기기 화면으로 돌아간다."""
    device = get_my_device(request, pk)
    back = safe_next(request, reverse("plants:device", args=[device.pk]))
    result = diary_service.generate_for_device(device, trigger="web", user=request.user)
    if result.status == diary_service.FAILED and result.error_kind == "quota":
        level, text = "error", "식물 일기의 이번 사용량이 모두 찼어요. 관리자에게 알려 주세요. 전에 만든 일기는 그대로 있어요."
    else:
        level, text = DIARY_MESSAGES.get(result.status, DIARY_MESSAGES[diary_service.FAILED])
    getattr(messages, level)(request, text)
    return redirect(back)


@app_view
@require_POST
def device_channels(request, pk):
    device = get_my_device(request, pk)
    form = DeviceChannelForm(request.POST, device=device)
    if not form.is_valid():
        messages.error(request, "채널 연결을 저장하지 못했어요. " + first_error(form))
        return redirect("plants:device", pk=device.pk)
    with transaction.atomic():
        changed = form.save()
        if changed:
            rebuild_device(device)  # 연결 기록(ChannelPeriod)대로 다시 계산 — 지난 구간 값은 그대로
            release_unlinked_sensor_alerts(device.owner)  # 연결을 푼 화분의 열린 센서 점검 알림 정리(기록은 남김)
    if changed:
        messages.success(request, "채널 연결을 저장했어요. 지금부터 받는 값은 새로 연결한 화분에 들어가고, 지난 값은 그때 연결돼 있던 화분에 그대로 남아요.")
    else:
        messages.info(request, "바뀐 연결이 없어요.")
    return redirect("plants:device", pk=device.pk)


@app_view
@never_cache
@require_POST
def device_key_reissue(request, pk):
    device = get_my_device(request, pk)
    if not use_nonce(request):
        messages.info(request, "이미 처리한 요청이에요. 키가 필요하면 다시 발급해 주세요.")
        return redirect("plants:device", pk=device.pk)
    raw_key = device.issue_key()
    return show_key(request, device, raw_key, created=False)


@app_view
@require_POST
def device_archive(request, pk):
    device = get_my_device(request, pk)
    archive_device(device)
    release_unlinked_sensor_alerts(device.owner)
    messages.success(
        request, f"{josa(device.title, '을', '를')} 보관했어요. 키는 더 이상 쓸 수 없고, 지금까지 받은 값은 그대로 남아 있어요."
    )
    return redirect("plants:devices")
