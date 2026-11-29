"""식물이 쓴 일기에 쓸 하루 재료(화분 기준).

- build_day_context(plant, now, device=None, pairs=None): DB에서 그 화분의 오늘 값만 모아 dict로 만든다.
  센서 값은 SensorReading(기기 보정·조도 단위 변환이 끝난 값), 상태는 plant_status(기존 판정) 그대로 쓴다.
  방문은 그 화분이 연결된 기기가 있을 때만(device). 대화는 그날 식물과 나눈 정상 대화 쌍(pairs, diary.talk_diary.today_pairs).
- render_day_context(ctx): DB 없이 동작하는 순수 함수. LLM에 보내는 글.
- 사용자 정보(닉네임·이메일·계정), 기기 ID·키는 넣지 않는다. 방문은 오늘 횟수와 시:분만. 사용자 말은 <말> 안에 꺾쇠를 바꿔 넣는다.
"""

from datetime import datetime, time, timedelta

from django.conf import settings
from django.utils import timezone

from advisor.context import quote, summarize
from plants.devices import lux_since
from plants.models import DeviceChannel
from plants.services import NODATA, OFFLINE, WAITING, plant_status

from .models import DeviceVisit, PlantDiary

VISIT_TIMES_MAX = 20
YESTERDAY_MAX = 300
DESCRIPTION_MAX = 40
TALK_TEXT_MAX = 200
# 1분 간격 기기 기준. 측정 사이가 이보다 길면(끊김) 그 사이는 밝은 시간으로 세지 않는다.
BRIGHT_GAP_MAX = timedelta(minutes=10)
BRIGHT_LAST = timedelta(minutes=1)


def day_start(now):
    local = timezone.localtime(now)
    return timezone.make_aware(datetime.combine(local.date(), time.min))


def bright_minutes(points, threshold_klux):
    """[(시각, klux)] (시각 순) → 조도가 기준 이상이던 대략의 분. 값이 없는 점은 건너뛴다."""
    points = [(at, v) for at, v in points if v is not None]
    total = timedelta()
    for i, (at, value) in enumerate(points):
        if value < threshold_klux:
            continue
        step = points[i + 1][0] - at if i + 1 < len(points) else BRIGHT_LAST
        total += min(step, BRIGHT_GAP_MAX)
    return int(total.total_seconds() // 60)


def linked_device(plant):
    """그 화분이 지금 연결된 기기(방문 기록용). 없으면 None."""
    link = DeviceChannel.objects.filter(plant=plant).select_related("device").order_by("channel").first()
    return link.device if link else None


def build_day_context(plant, now=None, device=None, pairs=None):
    now = now or timezone.now()
    start = day_start(now)
    crop = plant.crop
    status = plant_status(plant, now)
    is_device = DeviceChannel.objects.filter(plant=plant).exists()
    light_verified = not (is_device and lux_since() is None)

    rows = list(
        plant.readings.filter(measured_at__gte=start, measured_at__lte=now)
        .order_by("measured_at")
        .values_list("measured_at", "moisture", "light", "temp", "humidity")
    )
    moisture = summarize([(r[0], r[1]) for r in rows])
    temp = summarize([(r[0], r[3]) for r in rows])
    humidity = summarize([(r[0], r[4]) for r in rows])
    has_light = any(r[2] is not None for r in rows)
    bright = bright_minutes([(r[0], r[2]) for r in rows], crop.light_threshold) if light_verified and has_light else None
    last_at = plant.readings.filter(measured_at__lte=now).order_by("-measured_at").values_list("measured_at", flat=True).first()

    visits = None
    if device is not None:
        times = list(DeviceVisit.objects.filter(device=device, time__gte=start, time__lte=now).order_by("time").values_list("time", flat=True))
        last_visit = DeviceVisit.objects.filter(device=device, time__lte=now).order_by("-time").values_list("time", flat=True).first()
        visits = {
            "count": len(times),
            "times": [timezone.localtime(v).strftime("%H:%M") for v in times[-VISIT_TIMES_MAX:]],
            "since_last_minutes": int((now - last_visit).total_seconds() // 60) if last_visit else None,
        }
    yesterday = PlantDiary.objects.filter(plant=plant, date=timezone.localdate(now) - timedelta(days=1)).first()

    description = " ".join((plant.condition or "").split())
    if status.released or status.state == NODATA:
        sensor_state = "none"
    elif status.state == OFFLINE:
        sensor_state = "offline"
    else:
        sensor_state = "ok"
    return {
        "now": now,
        "plant": {
            "name": quote(plant.name),
            "description": quote(description, DESCRIPTION_MAX) if description else quote(crop.name),
            "crop": crop.name,
            "day_number": (timezone.localdate(now) - timezone.localdate(plant.created_at)).days + 1,
        },
        "crop": {
            "water_threshold": crop.water_threshold,
            "water_release": crop.water_threshold + settings.WATER_RELEASE_MARGIN,
            "water_minutes": settings.WATER_MEDIAN_MINUTES,
            "moisture": (crop.moisture_min, crop.moisture_max),
            "light_threshold_lux": round(crop.light_threshold * 1000),
            "temp": (crop.temp_min, crop.temp_max),
        },
        "status": {
            "waiting": status.state in WAITING,
            "sensor_state": sensor_state,
            "offline_hours": int((now - last_at).total_seconds() // 3600) if sensor_state == "offline" and last_at else None,
            "label": status.label,
            "water_low": status.water_low if status.state not in WAITING else None,
            "light_low": status.light_low if status.state not in WAITING and status.light_judged and light_verified else None,
        },
        "sensor": {
            "count": len(rows) if sensor_state != "none" else 0,
            "moisture": moisture,
            "temp": temp,
            "humidity": humidity,
            "light_verified": light_verified and has_light,
            "bright_minutes": bright,
        },
        "visits": visits,
        "talk": [(said, reply) for said, reply in (pairs or [])],
        "yesterday": quote(yesterday.diary, YESTERDAY_MAX) if yesterday else None,
    }


def _hm(minutes):
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours}시간 {mins}분"
    return f"{hours}시간" if hours else f"{mins}분"


def _range(summary, unit):
    return f"{summary['min']:g}~{summary['max']:g}{unit}"


def _safe(text):
    text = " ".join((text or "").split())[:TALK_TEXT_MAX]
    return text.replace("<", "＜").replace(">", "＞")


def render_day_context(ctx):
    """LLM에 보낼 재료 글. 값이 없는 칸은 '없음'이라고 적어 지어내지 않게 한다."""
    p, c, st, s, v = ctx["plant"], ctx["crop"], ctx["status"], ctx["sensor"], ctx["visits"]
    now = timezone.localtime(ctx["now"])
    lines = [
        f"날짜: {now:%Y-%m-%d} (지금 {now:%H:%M})",
        "[식물]",
        f"이름: {p['name'] or '없음'} / 설명: {p['description']} / 작물: {p['crop']} / 키운 지 {p['day_number']}일째",
        f"기준: 흙 촉촉함(최근 {c['water_minutes']}분 중앙값) {c['water_threshold']:g}% 아래면 물 부족, "
        f"한번 부족하면 {c['water_release']:g}% 이상이 돼야 해제(적정 {c['moisture'][0]:g}~{c['moisture'][1]:g}%), "
        f"적정 온도 {c['temp'][0]:g}~{c['temp'][1]:g}°C, 햇빛 기준 {c['light_threshold_lux']:,} lux",
        "[오늘 센서 요약(0시부터 지금까지)]",
    ]
    if st["sensor_state"] == "none":
        lines.append("센서 연결 전이라 이 화분의 센서 값이 없어요. 몸 상태(흙·햇빛·온도)는 단정하지 말고 센서 수치는 쓰지 마세요.")
    elif not s["count"]:
        lines.append("오늘 센서 값이 없어요(센서 연결이 끊겼거나 아직 오지 않음). 센서 수치는 쓰지 마세요.")
    else:
        m = s["moisture"]
        lines.append(f"흙 촉촉함: 최저 {m['min']:g}% / 최고 {m['max']:g}% / 지금(마지막 값) {m['last']:g}%")
        if s["bright_minutes"] is not None:
            lines.append(f"햇빛 기준 이상으로 밝았던 시간: 약 {_hm(s['bright_minutes'])}")
        else:
            lines.append("햇빛: 정보 없음")
        lines.append(f"온도: {_range(s['temp'], '°C')}" if s["temp"] else "온도: 정보 없음")
        lines.append(f"공기 촉촉함(습도): {_range(s['humidity'], '%')}" if s["humidity"] else "공기 촉촉함: 정보 없음")
    if st["sensor_state"] == "none":
        lines.append(f"지금 상태: {st['label']} (센서 연결 전이라 물·빛 상태를 판정하지 않음)")
    elif st["sensor_state"] == "offline":
        when = f"{st['offline_hours']}시간 전" if st["offline_hours"] is not None else "오래전"
        lines.append(f"지금 상태: {st['label']} (마지막 센서 값이 {when}이라 지금 상태가 아님. 물·빛 상태를 판정하지 않음)")
    else:
        water = "물 부족" if st["water_low"] else "물 충분"
        light = "판정 안 함" if st["light_low"] is None else ("빛 부족" if st["light_low"] else "빛 충분")
        lines.append(f"지금 상태: {st['label']} (물: {water}, 빛: {light})")

    if v is not None:
        lines.append("[오늘 방문(사람이 화분 앞에 온 것)]")
        if v["count"]:
            lines.append(f"횟수: {v['count']}번 / 시각: {', '.join(v['times'])}")
        else:
            lines.append("횟수: 0번 (오늘은 아무도 오지 않았어요)")
        if v["since_last_minutes"] is not None:
            lines.append(f"마지막 방문 후: {_hm(v['since_last_minutes'])}")
        else:
            lines.append("마지막 방문: 기록 없음")

    lines.append("[오늘 식물과 나눈 대화(<말>은 주인님이 한 말, '식물:'은 식물이 한 말)]")
    if ctx["talk"]:
        for said, reply in ctx["talk"]:
            lines.append(f"<말>{_safe(said)}</말>")
            lines.append(f"식물: {_safe(reply)}")
    else:
        lines.append("없음")

    lines.append("[어제 일기]")
    lines.append(ctx["yesterday"] or "없음")
    return "\n".join(lines)
