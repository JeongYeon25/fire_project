"""식물 일기 만들기·방문 저장·정리.

- 판정은 규칙 코드(plant_status), LLM은 글만 쓴다. 답은 JSON으로 받아 검증한 뒤에만 저장한다.
- 형식이 틀리면 한 번만 다시 묻는다. 네트워크·키 오류는 바로 실패로 끝내고(다음 scheduler 차례에 다시), 전날 일기는 그대로 둔다.
- 하루 호출 수는 DB(DiaryRun.llm_calls)로 센다(웹·scheduler 컨테이너가 캐시를 함께 쓰지 않기 때문).
- 로그에는 기기 번호, 결과 종류, 호출 수만 남긴다. 일기 본문·재료·키·방문 시각은 남기지 않는다.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Max, Sum
from django.utils import timezone

from advisor import llm
from plants.models import DeviceChannel, SensorDevice

from .context import build_day_context, render_day_context
from .models import DeviceDiary, DeviceVisit, DiaryRun
from .prompts import RETRY_NOTE, SYSTEM_PROMPT, wrap_data

logger = logging.getLogger(__name__)

MOODS = ("happy", "sad", "angry")
LINE_MAX = 25
LINES_PER_MOOD = 4
DIARY_MAX = 600
DIARY_SENTENCES = (2, 7)  # 3~5문장을 요청하고, 검증은 조금 넉넉하게
# 센서로 알 수 없는 일. 이런 말이 들어가면 지어낸 것으로 본다.
INVENTED_WORDS = ("벌레", "해충", "진딧물", "응애", "곰팡이", "병충해", "질병", "병들", "병이 ", "병에 ")
EMOJI = re.compile("[\U0001F000-\U0010FFFF☀-➿️‍]")
FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
RUNNING_STALE = timedelta(minutes=5)

# 결과
MADE, EXISTS, NO_PLANT, DISABLED, LIMIT, BUSY, FAILED, COOLDOWN, DRY_RUN = (
    "made", "exists", "no_plant", "disabled", "limit", "busy", "failed", "cooldown", "dry_run",
)


class InvalidDiary(ValueError):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


@dataclass
class DiaryResult:
    status: str
    diary: DeviceDiary | None = None
    error_kind: str = ""
    material: str = ""
    extra: dict = field(default_factory=dict)


# ── 검증 (순수 함수) ──

def _has_invented(text):
    return any(word in text for word in INVENTED_WORDS)


def clean_line(text):
    """문장 하나 정리. 쓸 수 없으면 None(25자 초과·이모지·지어낸 말)."""
    if not isinstance(text, str):
        return None
    text = " ".join(text.split()).strip("\"'")
    if not text or len(text) > LINE_MAX or EMOJI.search(text) or _has_invented(text):
        return None
    return text


def parse_reply(text):
    """LLM 답 → (diary, lines). 틀리면 InvalidDiary(kind)."""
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
    diary = " ".join(diary.split())
    if len(diary) > DIARY_MAX:
        raise InvalidDiary("diary_too_long")
    sentences = [s for s in re.split(r"(?<=[.!?…])\s+", diary) if s.strip()]
    if not DIARY_SENTENCES[0] <= len(sentences) <= DIARY_SENTENCES[1]:
        raise InvalidDiary("diary_sentences")
    if EMOJI.search(diary):
        diary = EMOJI.sub("", diary).strip()
    if _has_invented(diary):
        raise InvalidDiary("invented")

    lines = {}
    for mood in MOODS:
        raw = data.get(mood)
        if not isinstance(raw, list):
            raise InvalidDiary(f"missing_{mood}")
        kept = []
        for item in raw:
            line = clean_line(item)
            if line and line not in kept:
                kept.append(line)
        if not kept:
            raise InvalidDiary(f"empty_{mood}")
        lines[mood] = kept[:LINES_PER_MOOD]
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


# ── 호출 수 ──

def calls_today(date, device=None):
    qs = DiaryRun.objects.filter(date=date)
    if device is not None:
        qs = qs.filter(device=device)
    return qs.aggregate(total=Sum("llm_calls"))["total"] or 0


def calls_left(device, date):
    return max(
        0,
        min(
            settings.DIARY_DAILY_CALL_LIMIT - calls_today(date, device),
            settings.DIARY_GLOBAL_DAILY_CALL_LIMIT - calls_today(date),
        ),
    )


def _start_run(device, date, trigger, now):
    """실행 기록을 만든다. 같은 기기에서 다른 실행이 진행 중이면 None."""
    if DiaryRun.objects.filter(device=device, finished_at__isnull=True, started_at__gt=now - RUNNING_STALE).exists():
        return None
    attempt = (DiaryRun.objects.filter(device=device, date=date).aggregate(m=Max("attempt"))["m"] or 0) + 1
    try:
        with transaction.atomic():
            return DiaryRun.objects.create(device=device, date=date, attempt=attempt, trigger=trigger, started_at=now)
    except IntegrityError:
        return None  # 같은 순간 다른 실행이 같은 회차를 먼저 잡았다


def in_cooldown(device, now=None):
    now = now or timezone.now()
    since = now - timedelta(minutes=settings.DIARY_COOLDOWN_MINUTES)
    return DiaryRun.objects.filter(device=device, started_at__gt=since).exists()


# ── 만들기 ──

def generate_diary(device, *, trigger, now=None, force=False, dry_run=False):
    """오늘(서울) 일기를 만든다. 결과 상태를 담은 DiaryResult. 예외를 밖으로 내보내지 않는다(LLM 쪽)."""
    now = now or timezone.now()
    today = timezone.localdate(now)
    plant = diary_plant_for(device)
    if plant is None:
        return DiaryResult(NO_PLANT)
    if dry_run:
        return DiaryResult(DRY_RUN, material=render_day_context(build_day_context(device, plant, now)))
    if not force and DeviceDiary.objects.filter(device=device, date=today).exists():
        return DiaryResult(EXISTS)
    if not llm.is_enabled():
        return DiaryResult(DISABLED)
    if calls_left(device, today) < 1:
        return DiaryResult(LIMIT)
    run = _start_run(device, today, trigger, now)
    if run is None:
        return DiaryResult(BUSY)

    material = render_day_context(build_day_context(device, plant, now))
    messages = [llm.Message("user", wrap_data(material))]
    error = ""
    saved = None
    try:
        for attempt in range(2):  # 처음 + 형식이 틀렸을 때 한 번만 다시
            if calls_left(device, today) < 1:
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
                diary_text, lines = parse_reply(reply)
            except InvalidDiary as exc:
                error = exc.kind
                if attempt == 0:
                    messages = [llm.Message("user", wrap_data(material) + "\n\n" + RETRY_NOTE)]
                continue
            saved, _ = DeviceDiary.objects.update_or_create(
                device=device,
                date=today,
                defaults={"plant": plant, "diary": diary_text, "lines": lines, "model": settings.LLM_MODEL[:60], "created_at": now},
            )
            error = ""
            break
    except Exception as exc:  # 예상 못 한 오류도 scheduler·웹 요청을 깨지 않게. 종류만 남긴다.
        error = f"error:{type(exc).__name__}"[:30]
        logger.exception("기기 일기 처리 오류 device=%s kind=%s", device.pk, type(exc).__name__)
    run.ok = saved is not None
    run.error_kind = "" if saved else (error or "unknown")
    run.finished_at = timezone.now()
    run.save(update_fields=["ok", "error_kind", "finished_at"])
    if saved:
        logger.info("기기 일기 저장 device=%s calls=%s", device.pk, run.llm_calls)
        return DiaryResult(MADE, diary=saved)
    logger.warning("기기 일기 실패 device=%s kind=%s calls=%s", device.pk, run.error_kind, run.llm_calls)
    return DiaryResult(FAILED, error_kind=run.error_kind)


def cleanup(now=None):
    """30일 지난 방문·일기 실행 기록을 지운다. 지운 방문 수."""
    now = now or timezone.now()
    cutoff = now - timedelta(days=settings.VISIT_KEEP_DAYS)
    DiaryRun.objects.filter(started_at__lt=cutoff).delete()
    return DeviceVisit.objects.filter(time__lt=cutoff).delete()[0]


def run_due(now=None):
    """scheduler(10분마다): 정리 + DIARY_HOUR(서울) 이후 오늘 일기가 없는 기기만 만든다. 지난 날은 채우지 않는다."""
    now = now or timezone.now()
    results = {"cleaned_visits": cleanup(now)}
    if timezone.localtime(now).hour < settings.DIARY_HOUR:
        return results
    devices = SensorDevice.objects.filter(archived_at__isnull=True, key_hash__isnull=False, last_seen__isnull=False)
    for device in devices:
        results[device.device_id] = generate_diary(device, trigger="schedule", now=now).status
    return results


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
