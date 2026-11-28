"""하드웨어 센서 기기 값 저장과 화분 측정값 계산.

기기 한 행 = 시각 + 토양수분 원시값 4채널(soil1~4) + 조도 원시값 + 온도 + 습도.
- 원시값은 DeviceReading에 그대로 저장한다(같은 기기·같은 시각이면 덮어씀). 값이 빈 행(no_data)도 남긴다.
- 채널에 화분이 연결돼 있으면 계산한 값을 그 화분의 SensorReading으로 넣는다. 판정·그래프·알림은 SensorReading만 읽는다.
  - 토양수분 % = (공기 - 원시) / (공기 - 물) × 100, 0~100으로 자름 (settings.SOIL_CALIBRATION)
    원시값 시각에 맞는 SoilCalibration이 있으면 그 값(마른 흙·물 준 직후)을 쓴다(센서를 다른 흙에 옮겨 다시 잰 경우).
  - 원시값이 비었거나 0, 1023 초과면 그 화분 값은 만들지 않는다(판정에서 빠짐).
  - 조도는 settings.LIGHT_LUX_SINCE 이후 값만 lux → klux로 넣고, 그 전 값(CdS 상대값)은 비워 둔다(빛 판정 안 함).
  - 칸 단위로 처리한다: dht_fail(온도·습도 null)이어도 토양수분이 있으면 물 판정에 쓴다.
  - n_samples=0(그 1분에 데이터를 못 받음, no_data)이거나 settings.SENSOR_IGNORE_BEFORE(교정 구간) 이전이면 화분 값을 만들지 않는다.
- 보정값·채널 연결·LIGHT_LUX_SINCE를 바꾸면 rebuild_device()로 화분 값을 다시 만든다(알림은 만들지 않음).
- 어느 화분 값인지는 원시값 시각으로 정한다(ChannelMap): 지난 연결 구간(ChannelPeriod) 안이면 그 화분,
  그 뒤는 지금 연결(DeviceChannel). 연결을 바꿀 때 record_link_change()로 바뀌기 전 연결을 구간으로 남긴다.
  구간이 없는 채널은 지금 연결이 처음부터 적용된다(예전 동작 그대로).
"""

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .models import ChannelPeriod, DeviceChannel, DeviceReading, SensorReading, SoilCalibration

SOIL_FIELDS = ("soil1", "soil2", "soil3", "soil4")
INT_FIELDS = SOIL_FIELDS + ("n_samples",)
FLOAT_FIELDS = ("light", "temp", "hum")
VALUE_FIELDS = SOIL_FIELDS + FLOAT_FIELDS
SAVE_FIELDS = INT_FIELDS + FLOAT_FIELDS + ("note",)
NOTE_MAX = 40

# 화분 값으로 넣을 때 허용 범위. 벗어나면 그 항목만 비운다(원시값은 그대로 남음).
TEMP_LIMITS = (-30, 70)
HUMIDITY_LIMITS = (0, 100)
LIGHT_KLUX_LIMITS = (0, 200)

CHUNK = 500  # SQLite 변수 개수 제한 안쪽으로 나눠 처리


class RowError(ValueError):
    pass


def local_tz():
    return ZoneInfo(settings.TIME_ZONE)


def parse_time(value):
    """'YYYY-MM-DDTHH:MM:SS'. 시간대가 없으면 서울 시각으로 본다."""
    if isinstance(value, datetime):
        dt = value
    else:
        if not isinstance(value, str) or not value.strip():
            raise RowError("time이 비어 있어요.")
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError:
            raise RowError(f"time 형식이 아니에요: {value}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz())
    return dt


def _setting_time(name):
    value = getattr(settings, name, None)
    return parse_time(value) if value else None


def lux_since():
    """조도가 lux로 바뀐 시각. 설정이 비어 있으면 None(모든 조도 값 확인 전)."""
    return _setting_time("LIGHT_LUX_SINCE")


def ignore_before():
    """교정 구간 끝. 이 시각 이전 행은 화분 값을 만들지 않는다."""
    return _setting_time("SENSOR_IGNORE_BEFORE")


@dataclass(frozen=True)
class Rules:
    """화분 값 계산 규칙(설정에서 한 번 읽어 둔다)."""

    lux_since: datetime | None
    ignore_before: datetime | None

    @classmethod
    def from_settings(cls):
        return cls(lux_since=lux_since(), ignore_before=ignore_before())


def _blank(value):
    return value is None or (isinstance(value, str) and value.strip() == "")


def _number(name, value, integer):
    if _blank(value):
        return None
    if isinstance(value, bool):
        raise RowError(f"{name}은(는) 숫자여야 해요.")
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            raise RowError(f"{name}은(는) 숫자여야 해요.") from None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RowError(f"{name}은(는) 숫자여야 해요.")
    if integer:
        if float(value) != int(value):
            raise RowError(f"{name}은(는) 정수여야 해요.")
        return int(value)
    return float(value)


def clean_row(raw):
    """기기 한 행(dict)을 저장할 값으로 바꾼다. 잘못된 행이면 RowError."""
    if not isinstance(raw, dict):
        raise RowError("행은 JSON 객체여야 해요.")
    values = {"time": parse_time(raw.get("time"))}
    for name in INT_FIELDS:
        values[name] = _number(name, raw.get(name), integer=True)
    for name in FLOAT_FIELDS:
        values[name] = _number(name, raw.get(name), integer=False)
    if values["n_samples"] is not None and values["n_samples"] < 0:
        raise RowError("n_samples는 0 이상이어야 해요.")
    note = raw.get("note")
    values["note"] = "" if _blank(note) else str(note).strip()[:NOTE_MAX]
    return values


def is_empty(values):
    """측정값이 하나도 없는 행(no_data)."""
    return all(values.get(name) is None for name in VALUE_FIELDS)


def soil_percent(channel, raw, calibration=None):
    """원시값 → 토양수분 %(0~100). 판정에 쓸 수 없는 값이면 None.
    calibration: (마른 흙, 물 준 직후) 원시값. 없으면 채널 기본값(settings.SOIL_CALIBRATION)."""
    lo, hi = settings.SOIL_RAW_VALID
    if raw is None or not lo <= raw <= hi:
        return None
    air, water = calibration or settings.SOIL_CALIBRATION[channel]
    percent = (air - raw) / (air - water) * 100
    return round(max(0.0, min(100.0, percent)), 1)


def light_klux(raw, at, since):
    """조도 원시값 → klux. lux로 바뀌기 전(또는 설정 전)이면 None."""
    if raw is None or since is None or at < since:
        return None
    klux = raw / 1000
    lo, hi = LIGHT_KLUX_LIMITS
    return klux if lo <= klux <= hi else None


def _in(value, limits):
    lo, hi = limits
    return value if value is not None and lo <= value <= hi else None


def plant_readings_for(reading, channels, rules):
    """원시값 한 행 → 연결된 화분들의 SensorReading(저장 전) 목록."""
    if reading.n_samples == 0:
        return []  # 그 1분에 데이터를 못 받음 — 값이 있어도 쓰지 않는다
    if rules.ignore_before is not None and reading.time < rules.ignore_before:
        return []  # 교정 구간
    result = []
    for ch in channels:
        moisture = soil_percent(ch.channel, reading.soil(ch.channel), getattr(ch, "calibration", None))
        if moisture is None:
            continue
        result.append(
            SensorReading(
                plant_id=ch.plant_id,
                measured_at=reading.time,
                moisture=moisture,
                light=light_klux(reading.light, reading.time, rules.lux_since),
                temp=_in(reading.temp, TEMP_LIMITS),
                humidity=_in(reading.hum, HUMIDITY_LIMITS),
                device_reading=reading,
            )
        )
    return result


def linked_channels(device):
    """지금 연결된 채널(화분이 있는 것)."""
    return list(DeviceChannel.objects.filter(device=device, plant__isnull=False))


@dataclass(frozen=True)
class Link:
    channel: int
    plant_id: int
    calibration: tuple | None = None  # (마른 흙, 물 준 직후). None이면 채널 기본값


class ChannelMap:
    """채널마다 [시작, 끝) → 화분 구간 목록. at(시각)으로 그 시각에 연결돼 있던 채널들(과 그 시각의 환산식)을 돌려준다."""

    def __init__(self, segments, calibrations=None):
        self.segments = {ch: list(items) for ch, items in segments.items()}
        # 채널마다 [(since, (air, water)), ...] since 오름차순
        self.calibrations = {ch: list(items) for ch, items in (calibrations or {}).items()}

    @classmethod
    def load(cls, device):
        segments = defaultdict(list)
        boundary = {}
        periods = ChannelPeriod.objects.filter(device=device).select_related("plant").order_by("channel", "ends_at")
        for period in periods:
            # 다른 계정으로 옮긴 화분(transfer_plant)의 지난 구간은 기록으로만 두고 계산에는 쓰지 않는다
            # — 그 값은 이미 새 계정 화분에 분리해 두었고, 이 기기 주인이 다시 계산해도 남의 화분에 쓰지 않게.
            plant_id = period.plant_id if period.plant is None or period.plant.owner_id == device.owner_id else None
            segments[period.channel].append((period.starts_at, period.ends_at, plant_id))
            boundary[period.channel] = period.ends_at
        for link in DeviceChannel.objects.filter(device=device, plant__isnull=False):
            segments[link.channel].append((boundary.get(link.channel), None, link.plant_id))
        calibrations = defaultdict(list)
        for cal in SoilCalibration.objects.filter(device=device).order_by("channel", "since"):
            calibrations[cal.channel].append((cal.since, (cal.air, cal.water)))
        return cls(segments, calibrations)

    def calibration(self, channel, when):
        """when에 쓸 환산식(가장 최근에 시작한 것). 없으면 None(채널 기본값)."""
        found = None
        for since, values in self.calibrations.get(channel, ()):
            if since > when:
                break
            found = values
        return found

    def __bool__(self):
        return any(plant_id for items in self.segments.values() for _, _, plant_id in items)

    def at(self, when):
        links = []
        for channel in sorted(self.segments):
            for start, end, plant_id in self.segments[channel]:
                if (start is None or start <= when) and (end is None or when < end):
                    if plant_id:
                        links.append(Link(channel, plant_id, self.calibration(channel, when)))
                    break
        return links


def period_boundary(device, channel):
    """이 채널의 지금 연결이 적용되기 시작한 시각(지난 구간의 마지막 끝). 구간이 없으면 None(처음부터)."""
    return ChannelPeriod.objects.filter(device=device, channel=channel).aggregate(m=Max("ends_at"))["m"]


def record_link_change(device, channel, old_plant_id, at=None):
    """채널 연결을 바꾸기 직전에 부른다: 바뀌기 전 연결(old)을 at에 끝나는 구간으로 남긴다.

    한 번도 연결된 적 없는 채널(구간도 없고 화분도 없음)을 처음 연결할 때는 남기지 않는다 — 처음 연결한 화분이
    그전에 받은 값도 모두 받는다(기기를 먼저 켜고 나중에 연결하는 경우).
    """
    at = at or timezone.now()
    start = period_boundary(device, channel)
    if old_plant_id is None and start is None:
        return None
    if start is not None and at <= start:
        at = start + timedelta(microseconds=1)
    return ChannelPeriod.objects.create(device=device, channel=channel, plant_id=old_plant_id, starts_at=start, ends_at=at)


def _derive(device_readings, cmap, rules):
    ids = [r.id for r in device_readings]
    SensorReading.objects.filter(device_reading_id__in=ids).delete()
    rows = [sr for r in device_readings for sr in plant_readings_for(r, cmap.at(r.time), rules)]
    SensorReading.objects.bulk_create(rows, batch_size=CHUNK)
    return rows


@dataclass
class SaveResult:
    received: int = 0
    created: int = 0
    updated: int = 0
    no_data: int = 0
    before_since: int = 0
    duplicates: int = 0  # 같은 요청·파일 안에서 시각이 겹친 행(뒤의 행을 저장)
    errors: list = field(default_factory=list)  # (위치, 이유)
    duplicate_rows: list = field(default_factory=list)  # (덮어쓰인 앞 행 위치, 이유)
    first: datetime | None = None
    last: datetime | None = None
    plant_rows: int = 0
    # 화분별 가장 최신 계산값(알림 처리용) {plant_id: SensorReading}
    latest: dict = field(default_factory=dict)

    @property
    def saved(self):
        return self.created + self.updated

    def merge(self, other):
        for name in ("received", "created", "updated", "no_data", "before_since", "duplicates", "plant_rows"):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.errors += other.errors
        self.duplicate_rows += other.duplicate_rows
        self.first = min(filter(None, [self.first, other.first]), default=None)
        self.last = max(filter(None, [self.last, other.last]), default=None)
        for plant_id, sr in other.latest.items():
            if plant_id not in self.latest or sr.measured_at > self.latest[plant_id].measured_at:
                self.latest[plant_id] = sr


@transaction.atomic
def save_rows(device, rows, since=None):
    """기기 행들을 저장(UPSERT)하고 화분 값을 만든다. 알림은 만들지 않는다.

    rows: [(위치 표시, dict), ...]. 잘못된 행은 errors에 남기고 나머지는 저장한다.
    since: 이 시각 이전 행은 건너뛴다(교정 구간 제외용).
    """
    result = SaveResult()
    cleaned = {}
    positions = {}
    for where, raw in rows:
        result.received += 1
        try:
            values = clean_row(raw)
        except RowError as exc:
            result.errors.append((where, str(exc)))
            continue
        if since is not None and values["time"] < since:
            result.before_since += 1
            continue
        if values["time"] in cleaned:
            result.duplicates += 1
            result.duplicate_rows.append((positions[values["time"]], "같은 시각의 행이 뒤에 또 있어서 뒤의 행을 저장했어요."))
        cleaned[values["time"]] = values
        positions[values["time"]] = where

    cmap = ChannelMap.load(device)
    rules = Rules.from_settings()
    times = sorted(cleaned)
    for start in range(0, len(times), CHUNK):
        chunk = times[start : start + CHUNK]
        existing = set(DeviceReading.objects.filter(device=device, time__in=chunk).values_list("time", flat=True))
        result.updated += len(existing)
        result.created += len(chunk) - len(existing)
        DeviceReading.objects.bulk_create(
            [DeviceReading(device=device, **cleaned[t]) for t in chunk],
            update_conflicts=True,
            unique_fields=["device", "time"],
            update_fields=list(SAVE_FIELDS) + ["received_at"],
        )
        saved = list(DeviceReading.objects.filter(device=device, time__in=chunk))
        made = _derive(saved, cmap, rules)
        result.plant_rows += len(made)
        for sr in made:
            current = result.latest.get(sr.plant_id)
            if current is None or sr.measured_at > current.measured_at:
                result.latest[sr.plant_id] = sr

    result.no_data = sum(1 for t in times if is_empty(cleaned[t]))
    if times:
        result.first, result.last = times[0], times[-1]
        # 값이 빈 행도 기기가 살아 있다는 뜻이라 last_seen에 넣는다.
        if device.last_seen is None or times[-1] > device.last_seen:
            device.last_seen = times[-1]
            device.save(update_fields=["last_seen"])
    return result


def run_alerts(result, now=None):
    """요청 하나에서 화분마다 가장 최신 유효 값으로만 알림을 판정한다. 새로 만든 AlertLog 목록.

    그 값이 기기 연결 끊김 기준(1시간)보다 오래됐거나, DB에 그 화분의 더 새 값이 있으면(밀린 줄 재전송) 판정하지 않는다.
    """
    from alerts.services import process_reading

    now = now or timezone.now()
    oldest = now - timedelta(hours=settings.DEVICE_STALE_AFTER_HOURS)
    created = []
    for plant_id, made in result.latest.items():
        if made.measured_at < oldest:
            continue
        newest = (
            SensorReading.objects.filter(plant_id=plant_id, measured_at__lte=now)
            .select_related("plant__crop", "plant__owner")
            .order_by("-measured_at")
            .first()
        )
        if newest is None or newest.measured_at != made.measured_at:
            continue
        created += process_reading(newest)
    return created


class ArchivedDeviceError(Exception):
    """보관한 기기는 채널이 해제돼 있어서 다시 계산하면 남겨 둔 화분 값이 지워진다."""


@transaction.atomic
def archive_device(device):
    """기기 보관: 키 무효화 + 채널 해제 + 목록에서 숨김. 원시값과 이미 계산한 화분 값은 그대로 둔다(다시 계산하지 않음).
    device_id는 행이 남아 있어 다시 쓸 수 없다. 완전 삭제는 관리자 화면에서만."""
    device.key_hash = None
    device.key_prefix = ""
    device.archived_at = timezone.now()
    device.save(update_fields=["key_hash", "key_prefix", "archived_at"])
    return DeviceChannel.objects.filter(device=device).delete()[0]


@transaction.atomic
def rebuild_device(device):
    """이 기기에서 계산한 화분 값을 모두 지우고 원시값으로 다시 만든다. 만든 행 수를 돌려준다.
    화분은 원시값 시각의 연결로 정한다(지난 연결 구간의 값은 그대로 그때 화분)."""
    if device.archived_at is not None:
        raise ArchivedDeviceError(f"{device.device_id}는 보관한 기기라 화분 값을 다시 계산하지 않아요.")
    return _rebuild_from(device, None)


def _rebuild_from(device, since):
    """since(포함) 이후 원시값의 화분 값을 지우고 다시 만든다. since가 None이면 전부."""
    old = SensorReading.objects.filter(device_reading__device=device)
    readings = DeviceReading.objects.filter(device=device)
    if since is not None:
        old = old.filter(device_reading__time__gte=since)
        readings = readings.filter(time__gte=since)
    old.delete()
    cmap = ChannelMap.load(device)
    if not cmap:
        return 0
    rules = Rules.from_settings()
    total = 0
    batch = []
    for reading in readings.order_by("time").iterator(chunk_size=CHUNK):
        batch.extend(plant_readings_for(reading, cmap.at(reading.time), rules))
        if len(batch) >= CHUNK:
            SensorReading.objects.bulk_create(batch)
            total += len(batch)
            batch = []
    SensorReading.objects.bulk_create(batch)
    return total + len(batch)


class SplitError(Exception):
    """split_channel을 할 수 없는 상태(명령에 그대로 보여 줄 문장)."""


@dataclass
class SplitResult:
    from_plant: object = None
    to_plant: object = None
    already: bool = False  # 이미 같은 시각으로 나눠져 있어 바꾼 것이 없음
    from_after_before: int = 0  # 나누기 전 옛 화분의 at 이후 값(옮길 값)
    from_after_after: int = 0  # 나눈 뒤 옛 화분의 at 이후 값(0이어야 함)
    from_before_kept: int = 0  # 옛 화분의 at 이전 값(그대로 남음)
    to_before: int = 0
    to_after: int = 0
    alerts_resolved: int = 0
    diaries_moved: int = 0
    diary_plant_changed: bool = False


def _device_count(device, plant_id, **time_filter):
    if plant_id is None:
        return 0
    return SensorReading.objects.filter(device_reading__device=device, plant_id=plant_id, **time_filter).count()


@transaction.atomic
def split_channel(device, channel, to_plant, at, now=None):
    """센서를 다른 화분으로 옮겨 꽂은 경우: channel의 at 이전 값은 지금 화분에 두고, at 이후 값은 to_plant로 옮긴다.

    - 지금 연결을 at에 끝나는 구간으로 남기고 채널을 to_plant에 연결한 뒤, at 이후 원시값만 다시 계산한다.
    - 화면에서 먼저 to_plant를 연결했다면(연결한 시각이 경계) 경계를 at으로 옮긴다.
    - 일기 화분이 옛 화분이면 to_plant로, at 날짜(서울) 이후 LCD 일기도 to_plant로 옮긴다.
    - 옛 화분의 열린 알림(물·빛·센서)은 해결로 표시한다(기록은 옛 화분에 그대로). 새 알림·메일은 만들지 않는다.
    - 다시 실행해도 결과가 같다(이미 나눠져 있으면 already=True, 바꾸는 것 없음).
    """
    from alerts.models import AlertLog
    from companion.models import DeviceDiary

    now = now or timezone.now()
    if device.archived_at is not None:
        raise SplitError(f"{device.device_id}는 보관한 기기라 나눌 수 없어요.")
    if to_plant.owner_id != device.owner_id:
        raise SplitError("기기 주인의 화분으로만 옮길 수 있어요.")
    if at > now:
        raise SplitError("나누는 시각이 아직 오지 않았어요.")
    other = DeviceChannel.objects.filter(plant=to_plant).exclude(device=device, channel=channel).select_related("device").first()
    if other is not None:
        raise SplitError(f"옮길 화분이 이미 {other.device.device_id}의 soil{other.channel}에 연결돼 있어요.")

    link, _ = DeviceChannel.objects.select_for_update().get_or_create(device=device, channel=channel)
    boundary = period_boundary(device, channel)
    result = SplitResult(to_plant=to_plant)
    last = None

    if link.plant_id == to_plant.pk:
        # 이미 to_plant가 지금 연결 — 경계를 at으로 맞춘다.
        last = ChannelPeriod.objects.filter(device=device, channel=channel).order_by("-ends_at").first()
        if last is None:
            raise SplitError(f"soil{channel}은 처음부터 이 화분에 연결돼 있어서 나눌 이전 화분이 없어요.")
        if last.plant_id is None:
            raise SplitError(
                f"soil{channel}은 이 화분을 연결하기 전에 연결이 풀려 있던 기간이 있어요. 관리자 화면의 채널 연결 기록을 확인해 주세요."
            )
        from_plant_id = last.plant_id
        changed = last.ends_at != at
        if changed and last.starts_at is not None and at <= last.starts_at:
            raise SplitError("나누는 시각이 이전 화분을 연결한 시각보다 앞이에요.")
        since = min(at, last.ends_at)
    else:
        from_plant_id = link.plant_id
        if from_plant_id is None:
            raise SplitError(f"soil{channel}에 연결된 화분이 없어요.")
        if boundary is not None and at <= boundary:
            raise SplitError("나누는 시각이 지금 화분을 연결한 시각보다 앞이에요.")
        changed = True
        since = at

    result.from_plant = type(to_plant).objects.filter(pk=from_plant_id).first()
    if result.from_plant is not None and result.from_plant.owner_id != device.owner_id:
        # transfer_plant로 다른 계정에 옮긴 화분 — 그 계정의 일기·알림을 건드리지 않는다.
        raise SplitError(f"soil{channel}의 이전 화분은 다른 계정으로 옮겨졌어요. 나눌 수 없어요.")
    result.from_after_before = _device_count(device, from_plant_id, device_reading__time__gte=at)
    result.to_before = _device_count(device, to_plant.pk)

    if changed:
        if last is not None:
            last.ends_at = at
            last.save(update_fields=["ends_at"])
        else:
            ChannelPeriod.objects.create(device=device, channel=channel, plant_id=from_plant_id, starts_at=boundary, ends_at=at)
            link.plant = to_plant
            link.save(update_fields=["plant"])
        _rebuild_from(device, since)

    if device.diary_plant_id == from_plant_id:
        device.diary_plant = to_plant
        device.save(update_fields=["diary_plant"])
        result.diary_plant_changed = True
    result.diaries_moved = DeviceDiary.objects.filter(
        device=device, plant_id=from_plant_id, date__gte=timezone.localdate(at)
    ).update(plant=to_plant)
    if not DeviceChannel.objects.filter(plant_id=from_plant_id).exists():
        result.alerts_resolved = (
            AlertLog.objects.filter(plant_id=from_plant_id, resolved_at__isnull=True).exclude(kind="summary").update(resolved_at=now)
        )

    result.from_after_after = _device_count(device, from_plant_id, device_reading__time__gte=at)
    result.from_before_kept = _device_count(device, from_plant_id, device_reading__time__lt=at)
    result.to_after = _device_count(device, to_plant.pk)
    result.already = not (changed or result.diary_plant_changed or result.diaries_moved or result.alerts_resolved)
    return result


class CalibrationError(Exception):
    """set_soil_calibration을 할 수 없는 상태(명령에 그대로 보여 줄 문장)."""


@dataclass
class CalibrationResult:
    status: str = ""  # created / updated / removed / same / missing
    since: datetime | None = None
    plants: dict = field(default_factory=dict)  # {plant_id: (그 시각 이후 값 개수 전, 후)}
    rebuilt: int = 0


def _counts_since(device, since):
    from django.db.models import Count

    rows = (
        SensorReading.objects.filter(device_reading__device=device, device_reading__time__gte=since)
        .values("plant_id")
        .annotate(n=Count("id"))
    )
    return {row["plant_id"]: row["n"] for row in rows}


@transaction.atomic
def set_soil_calibration(device, channel, since, air=None, water=None, note="", remove=False):
    """channel의 since 이후 환산식을 (air, water)로 정하거나(remove=True면 지운다) since 이후 화분 값만 다시 계산한다.
    since 이전 값은 건드리지 않는다. 같은 값으로 다시 실행하면 바꾸지 않는다(status="same")."""
    if device.archived_at is not None:
        raise CalibrationError(f"{device.device_id}는 보관한 기기라 다시 계산하지 않아요.")
    lo, hi = settings.SOIL_RAW_VALID
    existing = SoilCalibration.objects.filter(device=device, channel=channel, since=since).first()
    result = CalibrationResult(since=since)
    before = _counts_since(device, since)
    if remove:
        if existing is None:
            result.status = "missing"
            return result
        existing.delete()
        result.status = "removed"
    else:
        if air is None or water is None or not (lo <= water < air <= hi):
            raise CalibrationError(f"원시값은 {lo}~{hi}이고, 마른 흙 값이 물 준 직후 값보다 커야 해요.")
        if existing is not None and (existing.air, existing.water) == (air, water):
            result.status = "same"
        elif existing is not None:
            existing.air, existing.water, existing.note = air, water, note or existing.note
            existing.save(update_fields=["air", "water", "note"])
            result.status = "updated"
        else:
            SoilCalibration.objects.create(device=device, channel=channel, since=since, air=air, water=water, note=note)
            result.status = "created"
    if result.status != "same":
        result.rebuilt = _rebuild_from(device, since)
    after = _counts_since(device, since)
    result.plants = {pid: (before.get(pid, 0), after.get(pid, 0)) for pid in sorted(set(before) | set(after))}
    return result
