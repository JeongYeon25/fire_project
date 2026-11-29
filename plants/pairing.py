"""기기 연결 코드 — 새 라즈베리파이를 키 입력 없이 계정에 연결한다(2026-11-28 하드웨어 담당 변경안을 현재 코드에 옮김).

흐름
  [파이]  POST /api/pair/start  {key_hash, key_prefix, token, channel, name}
            → 201 {"code": "482731", "expires_in": 600, "poll_interval": 3}   (LCD에 코드 표시)
  [웹]    '내 기기' → '연결 코드로 기기 연결'에 코드 + 화분 입력 (POST /devices/pair/, pair_claim)
            → 새 기기 생성(기기 ID·기기 수 제한은 직접 등록과 같음), 파이가 만든 키 해시를 그대로 기기 키로,
              채널 ↔ 화분 연결은 '내 기기' 채널 연결과 같은 코드(DeviceChannelForm → record_link_change, rebuild_device,
              release_unlinked_sensor_alerts). 그래서 연결 기록·처음 연결 규칙·한 화분 한 채널·환산식이 모두 같다.
  [파이]  POST /api/pair/poll   {token}
            → 200 {"status": "pending", "expires_in"} / 200 {"status": "done", "device_id", "crop", "crop_name", "plant"}
            → 410 {"status": "expired"}(만료, 또는 연결한 기기를 보관·키 재발급·삭제) / 404 {"status": "unknown"}

보안
  - 키 원문은 파이에서만 만들어진다. 서버에는 키 해시와 token 해시만 저장한다.
  - 코드는 6자리·10분 만료·한 번만. 대기 코드는 PAIR_MAX_ACTIVE_CODES(50)개까지.
  - 시작 요청은 같은 IP당 시간당 PAIR_START_PER_IP_PER_HOUR(10)번. 틀린 코드는 사용자당·같은 IP당 10분에 10번.
  - 로그에 키·token·코드를 남기지 않는다(이 모듈은 로그를 쓰지 않고, 화면 문구에도 코드를 넣지 않는다).
"""

import hashlib
import json
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.decorators import app_view
from alerts.services import release_unlinked_sensor_alerts

from .api import JsonResponse
from .characters import CROP_NAMES, normalize
from .devices import rebuild_device
from .forms import DeviceAddForm, DeviceChannelForm, PairForm, first_error
from .models import DEVICE_KEY_PREFIX_LEN, DEVICE_NAME_MAX, PAIR_CODE_LEN, PAIR_CODE_MINUTES, DeviceChannel, PairingCode, SensorDevice, generate_device_id
from .text import josa

HEX64 = re.compile(r"^[0-9a-f]{64}$")
TOKEN_MIN = 20
TOKEN_MAX = 200
POLL_INTERVAL = 3
KEEP_AFTER_EXPIRY = timedelta(days=1)  # 만료 뒤 하루는 poll에 "만료"로 답하고, 그 뒤 지운다
DEFAULT_NAME = "식물 기기"
START_WINDOW = 60 * 60


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def client_ip(request):
    """settings.CLIENT_IP_HEADER가 있으면 그 헤더의 첫 주소, 없으면 REMOTE_ADDR."""
    header = settings.CLIENT_IP_HEADER
    value = (request.META.get(header, "") if header else "").split(",")[0].strip()
    return value or request.META.get("REMOTE_ADDR", "") or "unknown"


def _count(key):
    return cache.get(key, 0)


def _hit(key, window):
    """고정 창 카운터 +1, 올린 뒤 값. 창은 첫 요청부터 window초."""
    if cache.add(key, 1, window):
        return 1
    try:
        return cache.incr(key)
    except ValueError:  # 그 사이 만료
        cache.set(key, 1, window)
        return 1


def _active(now):
    return PairingCode.objects.filter(claimed_at__isnull=True, expires_at__gt=now)


def purge_expired(now=None):
    """만료 하루가 지난 코드(연결한 것 포함)를 지운다. 지운 개수."""
    now = now or timezone.now()
    return PairingCode.objects.filter(expires_at__lt=now - KEEP_AFTER_EXPIRY).delete()[0]


def _new_code(now):
    while True:
        code = f"{secrets.randbelow(10 ** PAIR_CODE_LEN):0{PAIR_CODE_LEN}d}"
        if not _active(now).filter(code=code).exists():
            return code


def _body(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _device_name(hint):
    """기기가 보낸 이름이 직접 등록 이름 규칙(1~20자)에 맞으면 그 이름, 아니면 '식물 기기'."""
    form = DeviceAddForm({"name": hint})
    return form.cleaned_data["name"] if form.is_valid() else DEFAULT_NAME


@csrf_exempt
@require_POST
def pair_start(request):
    if _hit(f"pair-start:{client_ip(request)}", START_WINDOW) > settings.PAIR_START_PER_IP_PER_HOUR:
        return JsonResponse({"error": "연결 요청이 너무 많아요. 한 시간 뒤에 다시 시도해 주세요."}, status=429)
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "JSON 객체로 보내 주세요."}, status=400)
    key_hash = str(data.get("key_hash", "")).lower()
    token = data.get("token")
    if not HEX64.match(key_hash) or not isinstance(token, str) or not TOKEN_MIN <= len(token) <= TOKEN_MAX:
        return JsonResponse({"error": "key_hash(64자리 16진수)와 token(20~200자)이 필요해요."}, status=400)
    channel = data.get("channel", 1)
    if isinstance(channel, str) and channel.strip().isdecimal():
        channel = int(channel.strip())
    if type(channel) is not int or channel not in (1, 2, 3, 4):
        return JsonResponse({"error": "channel은 1~4예요."}, status=400)
    if SensorDevice.objects.filter(key_hash=key_hash).exists():
        return JsonResponse({"error": "이미 쓰이는 키예요. 새 키로 다시 시작해 주세요."}, status=400)

    now = timezone.now()
    purge_expired(now)
    if _active(now).count() >= settings.PAIR_MAX_ACTIVE_CODES:
        return JsonResponse({"error": "지금은 연결 요청이 많아요. 잠시 뒤 다시 시도해 주세요."}, status=503)
    try:
        with transaction.atomic():
            pairing = PairingCode.objects.create(
                code=_new_code(now),
                token_hash=_hash(token),
                key_hash=key_hash,
                key_prefix=str(data.get("key_prefix", ""))[:DEVICE_KEY_PREFIX_LEN],
                channel=channel,
                hint_name=str(data.get("name", "")).strip()[:DEVICE_NAME_MAX],
                expires_at=now + timedelta(minutes=PAIR_CODE_MINUTES),
            )
    except IntegrityError:
        return JsonResponse({"error": "이 token은 이미 쓰였어요. 새 token으로 다시 시작해 주세요."}, status=400)
    return JsonResponse({"code": pairing.code, "expires_in": PAIR_CODE_MINUTES * 60, "poll_interval": POLL_INTERVAL}, status=201)


@csrf_exempt
@require_POST
def pair_poll(request):
    token = (_body(request) or {}).get("token")
    if not isinstance(token, str) or not token:
        return JsonResponse({"status": "unknown"}, status=404)
    pairing = PairingCode.objects.filter(token_hash=_hash(token)).select_related("device__owner__profile").first()
    if pairing is None:
        return JsonResponse({"status": "unknown"}, status=404)
    if pairing.claimed_at:
        device = pairing.device
        # 연결한 뒤 기기를 지웠거나 보관했거나 키를 재발급했으면 이 키로는 일할 수 없다 → 새로 연결해야 함
        if device is None or device.archived_at is not None or device.key_hash != pairing.key_hash:
            return JsonResponse({"status": "expired"}, status=410)
        profile = getattr(device.owner, "profile", None)
        slug, _ = normalize(profile.crop_slug if profile else None, "ok")  # LCD 캐릭터(/api/lcd/character)와 같은 작물
        link = DeviceChannel.objects.filter(device=device, plant__isnull=False).select_related("plant").order_by("channel").first()
        return JsonResponse({
            "status": "done",
            "device_id": device.device_id,
            "crop": slug,
            "crop_name": CROP_NAMES[slug],
            "plant": link.plant.title if link else "",
        })
    if pairing.is_expired():
        return JsonResponse({"status": "expired"}, status=410)
    left = int((pairing.expires_at - timezone.now()).total_seconds())
    return JsonResponse({"status": "pending", "expires_in": left})


class _Refused(Exception):
    """연결을 거절(트랜잭션을 되돌리고 이 문장을 보여 준다). 코드는 쓰지 않은 채로 남는다."""


def _fail_keys(request):
    return f"pair-fail-user:{request.user.pk}", f"pair-fail-ip:{client_ip(request)}"


@app_view
@never_cache
@require_POST
def pair_claim(request):
    """웹 '내 기기'에서 연결 코드 입력."""
    user_key, ip_key = _fail_keys(request)
    if _count(user_key) >= settings.PAIR_CLAIM_FAIL_PER_USER or _count(ip_key) >= settings.PAIR_CLAIM_FAIL_PER_IP:
        messages.error(request, "코드를 너무 많이 틀렸어요. 10분 뒤에 다시 입력해 주세요.")
        return redirect("plants:devices")
    form = PairForm(request.POST, owner=request.user)
    if not form.is_valid():
        messages.error(request, "기기를 연결하지 못했어요. " + first_error(form))
        return redirect("plants:devices")
    code, plant = form.cleaned_data["code"], form.cleaned_data["plant"]

    now = timezone.now()
    try:
        with transaction.atomic():
            pairing = _active(now).select_for_update().filter(code=code).first()
            if pairing is None:
                _hit(user_key, settings.PAIR_CLAIM_FAIL_WINDOW_SECONDS)
                _hit(ip_key, settings.PAIR_CLAIM_FAIL_WINDOW_SECONDS)
                raise _Refused("코드가 맞지 않거나 시간이 지났어요. 기기 화면의 코드를 다시 확인해 주세요.")
            # 기기 수 제한: 직접 등록(device_add)과 같은 검사
            mine = SensorDevice.objects.filter(owner=request.user, archived_at__isnull=True)
            if mine.select_for_update().count() >= settings.DEVICE_LIMIT_PER_USER:
                raise _Refused(f"기기는 {settings.DEVICE_LIMIT_PER_USER}대까지예요. 쓰지 않는 기기를 보관한 뒤 다시 연결해 주세요.")
            if SensorDevice.objects.filter(key_hash=pairing.key_hash).exists():
                raise _Refused("이 기기는 이미 연결돼 있어요. 기기를 다시 켜서 새 코드를 받아 주세요.")

            name = _device_name(pairing.hint_name)
            device = SensorDevice.objects.create(owner=request.user, name=name, device_id=generate_device_id(name))
            device.key_hash = pairing.key_hash
            device.key_prefix = pairing.key_prefix
            device.key_issued_at = now
            device.save(update_fields=["key_hash", "key_prefix", "key_issued_at"])

            # 채널 연결: '내 기기' 채널 연결 화면과 같은 폼(한 화분 한 채널 검사, 연결 기록, 다시 계산)
            channel_form = DeviceChannelForm({f"ch{pairing.channel}": plant.pk}, device=device)
            if not channel_form.is_valid():
                raise _Refused(first_error(channel_form) + " 그 기기의 연결을 먼저 풀어 주세요.")
            if channel_form.save():
                rebuild_device(device)
                release_unlinked_sensor_alerts(device.owner)

            pairing.device = device
            pairing.claimed_at = now
            pairing.save(update_fields=["device", "claimed_at"])
    except _Refused as refused:
        messages.error(request, "기기를 연결하지 못했어요. " + str(refused))
        return redirect("plants:devices")
    except IntegrityError:  # 같은 키로 동시에 연결한 경우(key_hash unique)
        messages.error(request, "기기를 연결하지 못했어요. 기기를 다시 켜서 새 코드를 받아 주세요.")
        return redirect("plants:devices")

    messages.success(request, f"{josa(device.title, '을', '를')} {plant.title} 화분에 연결했어요. 기기 화면을 확인해 주세요!")
    return redirect("plants:devices")
