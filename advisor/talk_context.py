"""식물과 대화에 보낼 식물 데이터.

- build_talk_context(plant, now): DB에서 그 화분 정보만 모은다. 사용자 정보(닉네임·이메일·계정), 기기 ID·키, 위치는 넣지 않는다.
- render_talk_context(ctx): DB 없이 동작하는 순수 함수. LLM에 보내는 글.
- 상태는 plants.services.plant_status(규칙 코드) 판정 그대로. 센서 연결 전·끊김이면 수치를 넣지 않고 그 사실만 넣는다.
- 조도는 기기 조도 단위를 확인한 경우에만 lux로 넣는다(확인 전이면 "모름").
- 방문: 그 화분이 연결된 기기의 가장 최근 방문 → 몇 시간 전 + 기분(30시간 미만 반가워요 / 48시간 미만 조금 서운해요 / 그 이상 많이 서운해요).
  센서 기기에 연결되지 않았거나 기록이 없으면 "모름".
- 오늘 식물 일기(LCD, DeviceDiary)가 있으면 300자까지.
- 사용자가 입력한 글(이름·설명·일기)은 길이를 자르고 따옴표로 감싸 데이터로만 넣는다.
"""

from django.utils import timezone

from companion.models import DeviceDiary, DeviceVisit
from plants.devices import lux_since
from plants.models import DeviceChannel
from plants.services import NODATA, OFFLINE, plant_status

from .context import quote

DESCRIPTION_MAX = 40
DIARY_MAX = 300
MOOD_GLAD, MOOD_SAD, MOOD_VERY_SAD = "반가워요", "조금 서운해요", "많이 서운해요"
GLAD_HOURS, SAD_HOURS = 30, 48
UNKNOWN = "모름"


def visit_mood(hours):
    """마지막 방문 뒤 지난 시간 → 기분 단계."""
    if hours < GLAD_HOURS:
        return MOOD_GLAD
    if hours < SAD_HOURS:
        return MOOD_SAD
    return MOOD_VERY_SAD


def _ago(minutes):
    if minutes < 60:
        return f"{minutes}분 전"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}시간 전"
    return f"{hours // 24}일 전"


def last_visit(plant, now):
    device_ids = list(DeviceChannel.objects.filter(plant=plant).values_list("device_id", flat=True))
    if not device_ids:
        return None
    return DeviceVisit.objects.filter(device_id__in=device_ids, time__lte=now).order_by("-time").values_list("time", flat=True).first()


def build_talk_context(plant, now=None):
    now = now or timezone.now()
    crop = plant.crop
    status = plant_status(plant, now)
    is_device = DeviceChannel.objects.filter(plant=plant).exists()
    light_verified = not (is_device and lux_since() is None)

    sensor = None
    if status.state not in (NODATA, OFFLINE):
        latest = plant.readings.filter(measured_at__lte=now).order_by("-measured_at").first()
        if latest is not None:
            sensor = {
                "minutes_ago": max(0, int((now - latest.measured_at).total_seconds() // 60)),
                "moisture": round(latest.moisture),
                "light_lux": round(latest.light * 1000) if light_verified and latest.light is not None else None,
                "temp": round(latest.temp, 1) if latest.temp is not None else None,
                "humidity": round(latest.humidity) if latest.humidity is not None else None,
            }

    visit = last_visit(plant, now)
    visit_minutes = int((now - visit).total_seconds() // 60) if visit else None
    diary = DeviceDiary.objects.filter(plant=plant, date=timezone.localdate(now)).values_list("diary", flat=True).first()
    description = " ".join((plant.condition or "").split())
    return {
        "name": quote(plant.name),
        "crop": crop.name,
        "description": quote(description, DESCRIPTION_MAX) if description else None,
        "state": status.state,
        "label": status.label,
        "thirsty": status.water_low if sensor else None,
        "dark": status.light_low if sensor and status.light_judged and light_verified else None,
        "sensor": sensor,
        "visit": {"ago": _ago(visit_minutes), "mood": visit_mood(visit_minutes / 60)} if visit_minutes is not None else None,
        "diary": quote(diary, DIARY_MAX) if diary else None,
    }


def _yes_no(value):
    return UNKNOWN if value is None else ("예" if value else "아니요")


def render_talk_context(ctx):
    lines = [
        f"이름: {ctx['name'] or '없음(작물 이름으로 불러도 됨)'}",
        f"작물: {ctx['crop']}",
        f"설명: {ctx['description'] or '없음'}",
    ]
    if ctx["state"] == NODATA:
        lines.append("지금 상태: 센서 연결 전(아직 측정값이 없어서 몸 상태를 모름)")
    elif ctx["state"] == OFFLINE:
        lines.append("지금 상태: 센서 연결이 끊김(최근 측정값이 없어서 지금 몸 상태를 모름)")
    else:
        lines.append(f"지금 상태: {ctx['label']} (서비스 규칙이 판정함)")
    sensor = ctx["sensor"]
    if sensor:
        lines.append(f"마지막 측정: {_ago(sensor['minutes_ago'])}")
        lines.append(f"흙 촉촉함: {sensor['moisture']}%")
        lines.append(f"햇빛: {sensor['light_lux']:,} lux" if sensor["light_lux"] is not None else f"햇빛: {UNKNOWN}")
        lines.append(f"온도: {sensor['temp']}°C" if sensor["temp"] is not None else f"온도: {UNKNOWN}")
        lines.append(f"공기 촉촉함: {sensor['humidity']}%" if sensor["humidity"] is not None else f"공기 촉촉함: {UNKNOWN}")
    lines.append(f"목마름: {_yes_no(ctx['thirsty'])}")
    lines.append(f"빛 부족: {_yes_no(ctx['dark'])}")
    visit = ctx["visit"]
    lines.append(f"주인이 마지막으로 다녀간 때: {visit['ago']} (기분: {visit['mood']})" if visit else f"주인이 마지막으로 다녀간 때: {UNKNOWN}")
    lines.append(f"오늘 일기: {ctx['diary']}" if ctx["diary"] else "오늘 일기: 없음")
    return "\n".join(lines)
