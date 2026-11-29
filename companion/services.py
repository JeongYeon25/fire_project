"""식물이 쓴 일기(화분 기준) 만들기·방문 저장·정리.

- 일기는 화분·날짜마다 하나(PlantDiary). 그날 센서 기록과 그날 식물과 나눈 대화를 한 번의 LLM 호출로 쓴다.
- 판정은 규칙 코드(plant_status), LLM은 글만 쓴다. 답은 JSON으로 받아 검증한 뒤에만 저장한다.
  대화에 나오지 않은 사건 낱말(벌레·병·비료…)이 든 문장은 빼고, 남은 문장이 모자라면 형식 오류로 본다.
- 형식이 틀리면 한 번만 다시 묻는다. 네트워크·키·한도 오류는 바로 실패로 끝내고, 전에 쓴 일기는 그대로 둔다.
- 버튼(화면, trigger=web): 다이어리 '식물이 쓴 일기' 칸, 식물과 대화 창, 내 기기 화면. 그날 일기가 있으면 새 일기로 바꾼다.
  사용자당 하루 PLANT_DIARY_USER_DAILY_LIMIT번(세 버튼 합산), 화분당 PLANT_DIARY_COOLDOWN_MINUTES 간격.
- 자동(trigger=schedule, 21시 이후 10분마다): 기기가 고른 화분 + 그날 대화가 있는 화분 중 그날 일기가 없는 것만(덮어쓰지 않음).
  사용자 버튼 횟수는 쓰지 않는다. 화분당 하루 PLANT_DIARY_AUTO_MAX_ATTEMPTS번, 한 번 실행에 PLANT_DIARY_AUTO_PER_RUN개.
  quota·auth(다시 보내도 안 풀리는 오류)면 그날 남은 화분은 모두 건너뛴다(로그는 한 번).
- 호출 상한은 DB(PlantDiaryRun.llm_calls)로 센다: 화분당 PLANT_DIARY_PLANT_DAILY_CALL_LIMIT, 전체 PLANT_DIARY_GLOBAL_DAILY_CALL_LIMIT(재요청 포함).
- 로그에는 화분 번호, 결과 종류, 호출 수만 남긴다. 일기 본문·재료·대화·키·방문 시각은 남기지 않는다.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from advisor import llm
from advisor.models import TalkMessage
from plants.models import DeviceChannel, Plant, SensorDevice

from .context import build_day_context, day_start, linked_device, render_day_context
from .models import DeviceVisit, DiaryRun, PlantDiary, PlantDiaryRun
from .prompts import RETRY_NOTE, SYSTEM_PROMPT, wrap_data

logger = logging.getLogger(__name__)

MOODS = ("happy", "sad", "angry")
LINE_MAX = 25
LINES_PER_MOOD = 4
DIARY_MAX = 600
DIARY_SENTENCES = (2, 7)  # 3~5문장을 요청하고, 검증은 조금 넉넉하게
# 센서·대화로 알 수 없는 일. 그날 대화에 나오지 않았는데 들어가면 지어낸 것으로 보고 그 문장을 뺀다.
INVENTED_WORDS = ("벌레", "해충", "진딧물", "응애", "곰팡이", "병충해", "질병", "병들", "병이 ", "병에 ", "비료", "분갈이", "약을")
EMOJI = re.compile("[\U0001F000-\U0010FFFF☀-➿⬀-⯿️‍]")
FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
RUNNING_STALE = timedelta(minutes=5)
RUN_KEEP_DAYS = 30
STOP_FOR_DAY = ("quota", "auth")

# 결과
MADE, EXISTS, NO_PLANT, NO_MATERIAL, DISABLED, LIMIT, GLOBAL_LIMIT, BUSY, FAILED, COOLDOWN, DRY_RUN, STOPPED = (
    "made", "exists", "no_plant", "no_material", "disabled", "limit", "global_limit", "busy", "failed", "cooldown", "dry_run",
    "stopped",
)


class InvalidDiary(ValueError):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


@dataclass
class DiaryResult:
    status: str
    diary: PlantDiary | None = None
    error_kind: str = ""
    material: str = ""
    replaced: bool = False
    extra: dict = field(default_factory=dict)


# ── 검증 (순수 함수) ──

def _invented(text, talk_text=""):
    """대화에 나오지 않은 사건 낱말이 들어 있으면 True."""
    return any(word in text and word.strip() not in talk_text for word in INVENTED_WORDS)


def clean_line(text, talk_text=""):
    """문장 하나 정리. 쓸 수 없으면 None(25자 초과·이모지·지어낸 말)."""
    if not isinstance(text, str):
        return None
    text = " ".join(text.split()).strip("\"'")
    if not text or len(text) > LINE_MAX or EMOJI.search(text) or _invented(text, talk_text):
        return None
    return text


def parse_reply(text, talk_text=""):
    """LLM 답 → (diary, lines). 틀리면 InvalidDiary(kind). talk_text = 그날 대화(여기 나온 낱말은 지어낸 말로 보지 않음)."""
    if not isinstance(text, str):
        raise InvalidDiary("empty")
    fenced = FENCE.search(text)
    body = fenced.group(1) if fenced else text
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        raise InvalidDiary("not_json")
    try:
        data = json.loads(body[start:end + 1])
    except ValueError:
        raise InvalidDiary("not_json") from None
    if not isinstance(data, dict):
        raise InvalidDiary("not_json")

    diary = data.get("diary")
    if not isinstance(diary, str) or not diary.strip():
        raise InvalidDiary("missing_diary")
    diary = EMOJI.sub("", " ".join(diary.split())).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?…~])\s+", diary) if s.strip()]
    kept = [s for s in sentences if not _invented(s, talk_text)]
    if len(kept) < len(sentences) and len(kept) < DIARY_SENTENCES[0]:
        raise InvalidDiary("invented")
    diary = " ".join(kept)
    if len(diary) > DIARY_MAX:
        raise InvalidDiary("diary_too_long")
    if not DIARY_SENTENCES[0] <= len(kept) <= DIARY_SENTENCES[1]:
        raise InvalidDiary("diary_sentences")

    lines = {}
    for mood in MOODS:
        raw = data.get(mood)
        if not isinstance(raw, list):
            raise InvalidDiary(f"missing_{mood}")
        found = []
        for item in raw:
            line = clean_line(item, talk_text)
            if line and line not in found:
                found.append(line)
        if not found:
            raise InvalidDiary(f"empty_{mood}")
        lines[mood] = found[:LINES_PER_MOOD]
    return diary, lines


# ── 어떤 화분으로 쓸지 ──

def diary_plant_for(device):
    """고른 화분이 이 기기 채널에 연결돼 있으면 그것, 아니면 가장 낮은 채널의 연결 화분, 없으면 None."""
    links = DeviceChannel.objects.filter(device=device, plant__isnull=False).select_related("plant__crop").order_by("channel")
    chosen = next((ch.plant for ch in links if ch.plant_id == device.diary_plant_id), None) if device.diary_plant_id else None
    if chosen:
        return chosen
    first = links.first()
    return first.plant if first else None


def lcd_plants():
    """기기가 고른 화분들(LCD에 매일 일기가 필요). 보관하지 않고 키가 있고 값을 보낸 적 있는 기기만."""
    devices = SensorDevice.objects.filter(archived_at__isnull=True, key_hash__isnull=False, last_seen__isnull=False)
    return [p for p in (diary_plant_for(d) for d in devices) if p is not None]


def is_lcd_plant(plant):
    """어느 기기가 이 화분을 일기 화분으로 쓰는지(LCD 화면에 매일 일기가 필요)."""
    return any(p.pk == plant.pk for p in lcd_plants())


def lcd_diary(device):
    """LCD API가 보여 줄 일기: 기기가 고른 화분의 일기 중 기분별 문장이 모두 있는 가장 최근 것.
    없으면(확인 기간) 예전 기기 일기(DeviceDiary) 중 기분별 문장이 있는 최근 것. 모두 없으면 None."""
    from .models import DeviceDiary

    plant = diary_plant_for(device)
    if plant is not None:
        for row in PlantDiary.objects.filter(plant=plant).order_by("-date", "-created_at")[:30]:
            if row.has_lines:
                return row
    for row in DeviceDiary.objects.filter(device=device).order_by("-date", "-created_at")[:30]:
        lines = row.lines if isinstance(row.lines, dict) else {}
        if all(lines.get(m) for m in MOODS):
            return row
    return None


def today_pairs(plant, now):
    from diary.talk_diary import today_pairs as pairs

    return pairs(plant.owner, plant, now)


# ── 횟수 ──

def calls_today(date, plant=None):
    qs = PlantDiaryRun.objects.filter(date=date)
    if plant is not None:
        qs = qs.filter(plant=plant)
    return qs.aggregate(total=Sum("llm_calls"))["total"] or 0


def calls_left(plant, date):
    return max(
        0,
        min(
            settings.PLANT_DIARY_PLANT_DAILY_CALL_LIMIT - calls_today(date, plant),
            settings.PLANT_DIARY_GLOBAL_DAILY_CALL_LIMIT - calls_today(date),
        ),
    )


def presses_today(user, date):
    return PlantDiaryRun.objects.filter(owner=user, date=date, trigger=PlantDiaryRun.WEB).count()


def presses_left(user, date):
    """오늘 남은 버튼 횟수. 사용자 한도가 꺼져 있으면(0) None."""
    limit = settings.PLANT_DIARY_USER_DAILY_LIMIT
    return None if limit <= 0 else max(0, limit - presses_today(user, date))


def auto_attempts(plant, date):
    return PlantDiaryRun.objects.filter(plant=plant, date=date, trigger=PlantDiaryRun.SCHEDULE).count()


def stopped_today(date):
    """그날 quota·auth로 자동 생성을 멈췄는지(이미 로그를 남겼으면 다시 남기지 않는다)."""
    return PlantDiaryRun.objects.filter(date=date, trigger=PlantDiaryRun.SCHEDULE, error_kind__in=STOP_FOR_DAY).exists()


def in_cooldown(plant, now=None):
    now = now or timezone.now()
    since = now - timedelta(minutes=settings.PLANT_DIARY_COOLDOWN_MINUTES)
    return PlantDiaryRun.objects.filter(plant=plant, trigger=PlantDiaryRun.WEB, started_at__gt=since).exists()


def _busy(plant, now):
    return PlantDiaryRun.objects.filter(plant=plant, finished_at__isnull=True, started_at__gt=now - RUNNING_STALE).exists()


# ── 만들기 ──

def _save(plant, date, diary_text, lines, ctx, now, overwrite):
    """(일기, 바꿨는지). overwrite=False면 이미 있을 때 (None, False)."""
    values = {
        "diary": diary_text, "lines": lines, "used_talk": bool(ctx["talk"]), "used_sensor": ctx["sensor"]["count"] > 0,
        "origin": PlantDiary.ORIGIN_NEW, "model": settings.LLM_MODEL[:60], "created_at": now,
    }
    if overwrite:
        for _ in range(2):  # 같은 순간 두 번 만들면 한 번 더 시도해 바꾼다
            try:
                with transaction.atomic():
                    entry, created = PlantDiary.objects.update_or_create(plant=plant, date=date, defaults=values)
                return entry, not created
            except IntegrityError:
                continue
        return PlantDiary.objects.get(plant=plant, date=date), True
    try:
        with transaction.atomic():
            return PlantDiary.objects.create(plant=plant, date=date, **values), False
    except IntegrityError:
        return None, False


def generate_plant_diary(plant, *, trigger, now=None, user=None, force=False, dry_run=False, lcd=None):
    """오늘(서울) 그 화분의 식물 일기를 만든다. 결과 상태를 담은 DiaryResult. LLM 쪽 예외를 밖으로 내보내지 않는다.

    trigger=web: user(누른 사람) 필수, 사용자 하루 횟수·화분 간격 확인, 있으면 바꿈(force와 같음).
    trigger=schedule: 있으면 건너뜀, 화분당 자동 시도 수 확인.
    재료: 그날 대화나 오늘 센서 기록이 있어야 쓴다. 기기가 고른 화분(lcd, None이면 직접 확인)은 LCD에 매일 필요해서 둘 다 없어도 쓴다
    (예전 기기 일기와 같음 — 재료에 "오늘 센서 값이 없어요"가 들어간다).
    """
    now = now or timezone.now()
    date = timezone.localdate(now)
    overwrite = force or trigger == PlantDiaryRun.WEB
    pairs = today_pairs(plant, now)
    device = linked_device(plant)
    ctx = build_day_context(plant, now, device=device, pairs=pairs)
    if lcd is None:
        lcd = is_lcd_plant(plant)
    if not pairs and not lcd and not ctx["sensor"]["count"]:
        return DiaryResult(NO_MATERIAL)  # 대화도 오늘 센서 기록도 없고 LCD 화분도 아니면 쓰지 않는다
    material = render_day_context(ctx)
    if dry_run:
        return DiaryResult(DRY_RUN, material=material)
    if not overwrite and PlantDiary.objects.filter(plant=plant, date=date).exists():
        return DiaryResult(EXISTS)
    if not llm.is_enabled():
        return DiaryResult(DISABLED)
    if trigger == PlantDiaryRun.WEB:
        if in_cooldown(plant, now):
            return DiaryResult(COOLDOWN)
        left = presses_left(user, date)
        if left is not None and left < 1:
            return DiaryResult(LIMIT)
    if trigger == PlantDiaryRun.SCHEDULE and auto_attempts(plant, date) >= settings.PLANT_DIARY_AUTO_MAX_ATTEMPTS:
        return DiaryResult(EXISTS if PlantDiary.objects.filter(plant=plant, date=date).exists() else LIMIT)
    if calls_left(plant, date) < 1:
        global_full = settings.PLANT_DIARY_GLOBAL_DAILY_CALL_LIMIT - calls_today(date) < 1
        return DiaryResult(GLOBAL_LIMIT if global_full else LIMIT)
    if _busy(plant, now):
        return DiaryResult(BUSY)
    run = PlantDiaryRun.objects.create(plant=plant, owner=user if trigger == PlantDiaryRun.WEB else None, date=date,
                                       trigger=trigger, started_at=now)

    talk_text = " ".join(f"{a} {b}" for a, b in pairs)
    messages = [llm.Message("user", wrap_data(material))]
    error = ""
    saved = None
    replaced = False
    try:
        for attempt in range(2):  # 처음 + 형식이 틀렸을 때 한 번만 다시
            if calls_left(plant, date) < 1:
                error = error or "limit"
                break
            run.llm_calls += 1
            run.save(update_fields=["llm_calls"])
            try:
                reply = llm.complete(SYSTEM_PROMPT, messages, max_output_tokens=settings.DIARY_MAX_OUTPUT_TOKENS)
            except llm.LLMError as exc:
                error = exc.kind
                break
            try:
                diary_text, lines = parse_reply(reply, talk_text)
            except InvalidDiary as exc:
                error = exc.kind
                if attempt == 0:
                    messages = [llm.Message("user", wrap_data(material) + "\n\n" + RETRY_NOTE)]
                continue
            saved, replaced = _save(plant, date, diary_text, lines, ctx, now, overwrite)
            error = "" if saved else EXISTS  # 자동: 그 사이 버튼으로 만들었으면 그대로 둔다
            break
    except Exception as exc:  # 예상 못 한 오류도 scheduler·웹 요청을 깨지 않게. 종류만 남긴다.
        error = f"error:{type(exc).__name__}"[:30]
        logger.exception("식물 일기 처리 오류 plant=%s kind=%s", plant.pk, type(exc).__name__)
    run.ok = saved is not None
    run.error_kind = "" if saved else (error or "unknown")
    run.finished_at = timezone.now()
    run.save(update_fields=["ok", "error_kind", "finished_at"])
    if saved:
        logger.info("식물 일기 저장 plant=%s calls=%s", plant.pk, run.llm_calls)
        return DiaryResult(MADE, diary=saved, replaced=replaced)
    if run.error_kind == EXISTS:
        return DiaryResult(EXISTS)
    logger.warning("식물 일기 실패 plant=%s kind=%s calls=%s", plant.pk, run.error_kind, run.llm_calls)
    return DiaryResult(FAILED, error_kind=run.error_kind)


def generate_for_device(device, *, trigger, now=None, user=None, force=False, dry_run=False):
    """기기가 고른 화분의 식물 일기(내 기기 화면 버튼, make_device_diary --device). 연결된 화분이 없으면 NO_PLANT."""
    plant = diary_plant_for(device)
    if plant is None:
        return DiaryResult(NO_PLANT)
    return generate_plant_diary(plant, trigger=trigger, now=now, user=user, force=force, dry_run=dry_run, lcd=True)


def cleanup(now=None):
    """30일 지난 방문·실행 기록을 지운다. 지운 방문 수."""
    now = now or timezone.now()
    cutoff = now - timedelta(days=settings.VISIT_KEEP_DAYS)
    DiaryRun.objects.filter(started_at__lt=cutoff).delete()
    PlantDiaryRun.objects.filter(date__lt=timezone.localdate(now) - timedelta(days=RUN_KEEP_DAYS)).delete()
    return DeviceVisit.objects.filter(time__lt=cutoff).delete()[0]


@dataclass
class DueSummary:
    made: int = 0
    failed: int = 0
    skipped: int = 0
    stopped: str = ""  # early / disabled / stopped(이미 멈춘 날) / quota / auth / global_limit
    errors: dict = field(default_factory=dict)
    cleaned_visits: int = 0


def due_plants(now):
    """자동 대상: 기기가 고른 화분(lcd=True) + 그날 정상 대화가 있는 화분. [(화분, lcd)] 화분 번호 순, 중복 없음."""
    talk_ids = set(
        TalkMessage.objects.filter(created_at__gte=day_start(now), created_at__lte=now, role=TalkMessage.PLANT, is_error=False)
        .values_list("plant_id", flat=True)
    )
    lcd_ids = {p.pk for p in lcd_plants()}
    plants = Plant.objects.filter(Q(pk__in=talk_ids) | Q(pk__in=lcd_ids)).select_related("crop", "owner").order_by("pk")
    return [(p, p.pk in lcd_ids) for p in plants]


def run_due(now=None, dry_run=False):
    """scheduler(10분마다): 정리 + DIARY_HOUR(서울) 이후 그날 일기가 없는 자동 대상 화분의 일기를 만든다. 지난 날은 채우지 않는다.
    make_plant_diary --due가 부르고, 옛 이름(make_device_diary --due, make_talk_diary --due)도 이것을 부른다.
    같은 실행 안에서도, 연달아 불러도 같은 화분 일기를 하루에 두 번 만들지 않는다(그날 일기가 있으면 건너뜀)."""
    now = now or timezone.now()
    date = timezone.localdate(now)
    summary = DueSummary()
    if not dry_run:
        summary.cleaned_visits = cleanup(now)
    if timezone.localtime(now).hour < settings.DIARY_HOUR:
        summary.stopped = "early"
        return summary
    if not llm.is_enabled():
        summary.stopped = DISABLED
        return summary
    if stopped_today(date):
        summary.stopped = STOPPED
        return summary

    budget = settings.PLANT_DIARY_AUTO_PER_RUN
    for plant, lcd in due_plants(now):
        if budget <= 0:
            break
        if PlantDiary.objects.filter(plant=plant, date=date).exists():
            summary.skipped += 1
            continue
        if settings.PLANT_DIARY_GLOBAL_DAILY_CALL_LIMIT - calls_today(date) < 1:
            summary.stopped = GLOBAL_LIMIT
            break
        result = generate_plant_diary(plant, trigger=PlantDiaryRun.SCHEDULE, now=now, dry_run=dry_run, lcd=lcd)
        if result.status in (DRY_RUN, MADE, FAILED):
            budget -= 1
        if result.status in (MADE, DRY_RUN):
            summary.made += 1
        elif result.status == FAILED:
            summary.failed += 1
            summary.errors[result.error_kind] = summary.errors.get(result.error_kind, 0) + 1
            if result.error_kind in STOP_FOR_DAY:
                logger.warning("식물 일기 자동 생성을 오늘은 멈춰요 kind=%s", result.error_kind)
                summary.stopped = result.error_kind
                break
        elif result.status == GLOBAL_LIMIT:
            summary.stopped = GLOBAL_LIMIT
            break
        else:
            summary.skipped += 1
    if summary.made or summary.failed:
        logger.info("식물 일기 자동 made=%s failed=%s skipped=%s", summary.made, summary.failed, summary.skipped)
    return summary


# ── 방문 ──

def save_visits(device, rows, now=None):
    """[(번호, {"time": ...})] → (저장 수, 건너뛴 [(번호, 이유)]). 같은 (기기, 시각)은 덮어쓴다."""
    from plants.devices import RowError, parse_time

    now = now or timezone.now()
    future = now + timedelta(minutes=10)
    old = now - timedelta(days=settings.VISIT_KEEP_DAYS)
    times, skipped = {}, []
    for index, row in rows:
        try:
            if not isinstance(row, dict):
                raise RowError("visits의 각 줄은 {\"time\": ...} 객체여야 해요.")
            at = parse_time(row.get("time"))
        except RowError as exc:
            skipped.append((index, str(exc)))
            continue
        if at > future:
            skipped.append((index, "미래 시각이에요."))
        elif at < old:
            skipped.append((index, f"{settings.VISIT_KEEP_DAYS}일보다 오래된 방문이에요."))
        else:
            times[at] = index
    if times:
        DeviceVisit.objects.bulk_create(
            [DeviceVisit(device=device, time=at, received_at=now) for at in times],
            update_conflicts=True,
            unique_fields=["device", "time"],
            update_fields=["received_at"],
        )
    return len(times), skipped
