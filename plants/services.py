"""화분 상태 판정.

물 부족 = 최근 30분 토양수분 중앙값 < 작물의 물주기 기준. 한번 부족하면 중앙값이 기준 + 5 이상이 돼야 해제(그 사이는 직전 상태 유지).
  (water_judgment 한 곳. 상태·HP·자동 할 일·LCD·알림이 모두 이 판정을 쓴다. 창·여유는 settings WATER_MEDIAN_MINUTES·WATER_RELEASE_MARGIN)
빛 부족 = 최근 24시간 최고 조도 < 작물의 조도 기준
  (조도 값이 없으면 — 기기 조도를 아직 확인하기 전 — 물만 판정하고 빛은 판정하지 않는다)
판정 기준값은 Crop(fixture)에 있고, 수업 실험 후 보정 필요.
"""

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import timedelta
from statistics import median

from django.conf import settings
from django.db.models import Max, Q
from django.utils import timezone

OK, THIRSTY, DARK, SICK = "ok", "thirsty", "dark", "sick"
# 판정할 수 없는 상태: 한 번도 측정값이 없음(nodata) / 연결된 적은 있지만 24시간 넘게 값이 없음(offline)
NODATA, OFFLINE = "nodata", "offline"
WAITING = (NODATA, OFFLINE)
STATES = [OK, THIRSTY, DARK, SICK]

LABELS = {
    OK: "건강해요",
    THIRSTY: "목이 말라요",
    DARK: "빛이 부족해요",
    SICK: "많이 아파요",
    NODATA: "센서 연결 전",
    OFFLINE: "센서 연결 끊김",
}

MESSAGES = {
    OK: "잘 크고 있어요!",
    THIRSTY: "목말라요… 물 주세요",
    DARK: "너무 어두워요… 햇빛 보고 싶어요",
    SICK: "물도 빛도 부족해서 아파요…",
    NODATA: "아직 센서가 연결되지 않았어요",
    OFFLINE: "하루 넘게 센서 값이 오지 않았어요",
}

TIPS = {
    OK: ["지금처럼 흙 위쪽이 말랐을 때 물을 주세요"],
    THIRSTY: [
        "흙 위쪽 2cm를 손가락으로 눌러보세요. 말라 있으면 물을 주세요",
        "한 번에 150mL 정도, 화분 아래로 조금 흘러나올 때까지 천천히 주세요",
    ],
    DARK: [
        "창가처럼 밝은 곳으로 옮겨 주세요",
        "줄기가 가늘고 길게 자라면 빛이 부족하다는 신호예요",
    ],
    SICK: [
        "먼저 물을 주세요. 많이 말랐다면 나눠서 천천히요",
        "그다음 밝은 곳으로 옮겨 주세요",
    ],
    NODATA: ["화분 센서에 이 화분의 API 키를 넣고 전원을 켜 주세요"],
    OFFLINE: ["센서 전원과 와이파이 연결을 확인해 주세요", "센서를 다시 켰는데도 안 되면 API 키를 새로 받아 넣어 주세요"],
}

# 창 제목줄 색 이름(CSS modifier)과 캐릭터 액자 소프트 색 이름
TITLE_COLORS = {OK: "green", THIRSTY: "orange", DARK: "purple", SICK: "pink", NODATA: "teal", OFFLINE: "blue"}
SOFT_COLORS = {OK: "green", THIRSTY: "yellow", DARK: "lavender", SICK: "pink", NODATA: "sky", OFFLINE: "sky"}

MAX_HP = 5
LIGHT_WINDOW = timedelta(hours=24)
# 물 부족 해제 여유 구간(기준~기준+여유)에서 직전 상태를 찾을 때 거슬러 보는 길이.
# 이 안에 결정적인 값(기준 미만 / 기준+여유 이상)이 없으면 정상으로 본다.
WATER_LOOKBACK = timedelta(hours=24)


@dataclass(frozen=True)
class WaterJudgment:
    low: bool
    median: float | None  # 판정 시각까지 최근 창(30분)의 중앙값


def judge_water(points, threshold, release, window, lookback=WATER_LOOKBACK):
    """순수 함수. points = 시각 오름차순 [(시각, 수분%)], 마지막 점이 판정 시각.
    점마다 '그 시각까지 window 안 값들의 중앙값'을 구해, 마지막 점부터 거꾸로 보며
    처음 만나는 결정적인 중앙값(< threshold → 부족, >= release → 정상)으로 정한다. 없으면 정상."""
    if not points:
        return WaterJudgment(low=False, median=None)
    times = [t for t, _ in points]
    values = [v for _, v in points]
    anchor = times[-1]
    current = None
    for i in range(len(points) - 1, -1, -1):
        if anchor - times[i] > lookback:
            break
        lo = bisect_right(times, times[i] - window)
        m = median(values[lo:i + 1])
        if current is None:
            current = m
        if m < threshold:
            return WaterJudgment(low=True, median=current)
        if m >= release:
            return WaterJudgment(low=False, median=current)
    return WaterJudgment(low=False, median=current)


def water_judgment(plant, at):
    """at 시각(보통 최신 값의 시각)까지의 값으로 물 부족을 판정한다. 알림(check_water)과 상태(plant_status)가 함께 쓴다.
    대부분은 최근 창 하나로 끝나고, 해제 여유 구간일 때만 최대 24시간을 더 읽는다."""
    threshold = plant.crop.water_threshold
    release = threshold + settings.WATER_RELEASE_MARGIN
    window = timedelta(minutes=settings.WATER_MEDIAN_MINUTES)
    readings = plant.readings.filter(measured_at__lte=at)
    points = list(readings.filter(measured_at__gt=at - window).order_by("measured_at").values_list("measured_at", "moisture"))
    if not points:
        return WaterJudgment(low=False, median=None)
    m = median(v for _, v in points)
    if m < threshold or m >= release:
        return WaterJudgment(low=m < threshold, median=m)
    since = at - WATER_LOOKBACK - window
    points = list(readings.filter(measured_at__gt=since).order_by("measured_at").values_list("measured_at", "moisture"))
    return judge_water(points, threshold, release, window)


RELEASED_MESSAGE = "센서 채널 연결이 풀려 있어요"
RELEASED_TIPS = ["내 기기 화면에서 이 화분을 센서 채널에 다시 연결해 주세요"]


def is_released(plant, latest=None):
    """기기 채널 연결을 푼 화분: 지금 어느 채널에도 연결돼 있지 않은데 마지막 값이 기기에서 왔다(기기 보관 등으로 값이 남은 경우).
    '센서 연결 전'으로 보고 물·빛 판정과 센서 점검 알림을 하지 않는다. 다시 연결하면 보통 기기 화분으로 돌아간다.
    다른 계정 기기에서 옮겨 온 화분(transfer_plant, 마지막 값이 그 기기의 지난 연결 구간 안)도 같다."""
    from .models import ChannelPeriod, DeviceChannel

    if latest is None:
        latest = plant.readings.order_by("-measured_at").only("device_reading", "measured_at").first()
    if latest is None or DeviceChannel.objects.filter(plant=plant).exists():
        return False
    if latest.device_reading_id is not None:
        return True
    # 다른 계정 기기에서 옮겨 온 화분(transfer_plant): 그 기기에서 온 값은 출처(device_reading)를 비워 두었다.
    # 마지막 값이 다른 계정 기기의 지난 연결 구간 안에 있으면 기기 값으로 본다(직접 보내는 화분·새 화분은 이런 구간이 없다).
    return (
        ChannelPeriod.objects.filter(plant=plant, ends_at__gt=latest.measured_at)
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=latest.measured_at))
        .exclude(device__owner_id=plant.owner_id)
        .exists()
    )


def stale_after(plant):
    """'센서 연결 끊김' 기준. 기기 채널에 연결된 화분(1분 간격)은 짧게, 직접 보내는 화분은 24시간."""
    from .models import DeviceChannel

    if DeviceChannel.objects.filter(plant=plant).exists():
        return timedelta(hours=settings.DEVICE_STALE_AFTER_HOURS)
    return timedelta(hours=settings.SENSOR_STALE_AFTER_HOURS)


@dataclass
class PlantStatus:
    state: str
    moisture: float | None = None
    max_light_24h: float | None = None
    water_low: bool = False
    light_low: bool = False
    hp: int | None = None
    tips: list = field(default_factory=list)
    # 조도 값이 없어서 빛을 판정하지 않았으면 False
    light_judged: bool = True
    # 기본 한마디 대신 쓸 문구(연결 끊김 기준이 24시간이 아닌 기기 화분, 채널 연결을 푼 화분)
    message_override: str = ""
    # 기기 채널 연결을 풀어서 '센서 연결 전'으로 보는 화분(값 기록은 남아 있음)
    released: bool = False

    @property
    def label(self):
        return LABELS[self.state]

    @property
    def message(self):
        return self.message_override or MESSAGES[self.state]

    @property
    def title_color(self):
        return TITLE_COLORS[self.state]

    @property
    def soft_color(self):
        return SOFT_COLORS[self.state]

    @property
    def character_state(self):
        """그림 상태. 판정할 수 없으면(연결 전·끊김) 건강한 그림을 흐리게 쓴다."""
        return OK if self.state in WAITING else self.state

    @property
    def has_problem(self):
        return self.state in (THIRSTY, DARK, SICK)

    @property
    def is_waiting(self):
        """센서 연결 전이거나 끊겨서 상태를 판정할 수 없음."""
        return self.state in WAITING


def evaluate(crop, moisture, max_light_24h, water_low=None):
    """측정값으로 상태를 판정한다. 토양수분이 없으면 nodata(연결 끊김은 plant_status가 구분).
    조도만 없으면(기기 조도 확인 전) 물만 판정한다.
    water_low를 넘기면(plant_status — 30분 중앙값 + 해제 여유) 그 판정을 쓰고, 없으면 moisture < 기준."""
    if moisture is None:
        return PlantStatus(state=NODATA, moisture=moisture, max_light_24h=max_light_24h, tips=list(TIPS[NODATA]))

    if water_low is None:
        water_low = moisture < crop.water_threshold
    light_judged = max_light_24h is not None
    light_low = light_judged and max_light_24h < crop.light_threshold
    if water_low and light_low:
        state = SICK
    elif water_low:
        state = THIRSTY
    elif light_low:
        state = DARK
    else:
        state = OK
    hp = MAX_HP - (2 if water_low else 0) - (2 if light_low else 0)
    return PlantStatus(
        state=state,
        moisture=moisture,
        max_light_24h=max_light_24h,
        water_low=water_low,
        light_low=light_low,
        hp=hp,
        tips=list(TIPS[state]),
        light_judged=light_judged,
    )


def plant_status(plant, now=None):
    """DB의 측정값으로 화분 상태를 판정한다."""
    now = now or timezone.now()
    readings = plant.readings.filter(measured_at__lte=now)
    latest = readings.order_by("-measured_at").first()
    if latest is None:
        return evaluate(plant.crop, None, None)  # 한 번도 연결된 적 없음
    if is_released(plant, latest):
        # 채널 연결을 풀었음 → 센서 연결 전으로 본다(예전 값으로 판정하지 않음).
        return PlantStatus(state=NODATA, tips=list(RELEASED_TIPS), message_override=RELEASED_MESSAGE, released=True)
    limit = stale_after(plant)
    if latest.measured_at <= now - limit:
        # 연결된 적은 있지만 기준 시간 넘게 값이 없음 → 판정하지 않는다(센서 점검 알림과 같은 기준).
        hours = int(limit.total_seconds() // 3600)
        override = "" if hours == 24 else f"{hours}시간 넘게 센서 값이 오지 않았어요"
        return PlantStatus(state=OFFLINE, moisture=latest.moisture, tips=list(TIPS[OFFLINE]), message_override=override)
    max_light = readings.filter(measured_at__gt=now - LIGHT_WINDOW).aggregate(m=Max("light"))["m"]
    water = water_judgment(plant, latest.measured_at)  # 알림(check_water)과 같은 판정. moisture는 중앙값(게이지 "지금"은 최신 값)
    return evaluate(plant.crop, water.median, max_light, water_low=water.low)


def latest_reading(plant, now=None):
    now = now or timezone.now()
    return plant.readings.filter(measured_at__lte=now).order_by("-measured_at").first()
