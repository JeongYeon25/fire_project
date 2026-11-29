"""계정 옮기기 전후 비교용 지문(읽기 전용): 표마다 개수와 해시(SHA-256 앞 16자리)만 출력한다.

    python manage.py transfer_fingerprint --user 8jo --user 8jo2 --save docker_test/transfer/fp_before.json
    python manage.py transfer_fingerprint --user 8jo --user 8jo2 --compare docker_test/transfer/fp_before.json

- 화분은 번호(pk)로 묶어서, 주인이 바뀌어도 같은 화분끼리 비교한다. 주인·자리·사진 경로는 해시에 넣지 않는다.
- 센서 값 해시에는 측정 시각·값만 넣고, 기기 출처(device_reading)는 "기기 출처 행 수"로 따로 센다(분리하면 이 수만 줄어든다).
- 사진은 파일 바이트의 해시를 넣는다(폴더를 옮겨도 같아야 한다). 대표 사진과 하루 GIF 둘 다, 개수는 파일 수.
- 끝에 교차 참조(주인이 다른 화분·기기·기록이 서로 가리키는 것) 건수를 출력한다.
- 값·대화·일기 내용·키·메일 주소는 출력하지 않는다. DB를 바꾸지 않는다.
"""

import hashlib
import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import F, Q

from accounts.models import Profile
from advisor.models import ChatMessage, ChatUsage, TalkMessage, TalkUsage
from alerts.models import AlertLog
from companion.models import DeviceDiary, DeviceVisit, DiaryRun, PlantDiary
from diary.models import DiaryEntry
from plants.models import (
    ChannelPeriod, DeviceChannel, DeviceReading, Plant, PlantPhoto, SensorDevice, SensorReading, SoilCalibration, Task, TodoCheck,
)

User = get_user_model()


def fields_of(model, exclude=()):
    skip = {"id", *exclude}
    return [f.attname for f in model._meta.concrete_fields if f.attname not in skip]


def fingerprint(qs, fields):
    digest = hashlib.sha256()
    count = 0
    for row in qs.order_by("pk").values_list(*fields).iterator():
        digest.update(repr(row).encode())
        count += 1
    return {"count": count, "hash": digest.hexdigest()[:16]}


def photo_fingerprint(qs):
    digest = hashlib.sha256()
    count = 0
    for photo in qs.order_by("pk"):
        bodies = []
        for field in PlantPhoto.FILE_FIELDS:  # 대표 사진 + 하루 GIF(없으면 빈 칸)
            file = getattr(photo, field)
            if not file:
                bodies.append("")
                continue
            try:
                with file.open("rb") as handle:
                    bodies.append(hashlib.sha256(handle.read()).hexdigest())
            except (FileNotFoundError, OSError, ValueError):
                bodies.append("missing")
        digest.update(repr((photo.taken_at, photo.source, photo.diagnosis, photo.recommendation, *bodies)).encode())
        count += 1 + bool(photo.animation)  # 파일 수
    return {"count": count, "hash": digest.hexdigest()[:16]}


READING_FIELDS = ["measured_at", "moisture", "light", "temp", "humidity"]


def plant_tables(plant):
    readings = SensorReading.objects.filter(plant=plant)
    return {
        "센서 값": fingerprint(readings, READING_FIELDS),
        "기기 출처 행 수": {"count": readings.filter(device_reading__isnull=False).count(), "hash": "-"},
        "알림": fingerprint(AlertLog.objects.filter(plant=plant), fields_of(AlertLog)),
        "사진 파일(대표 사진+하루 GIF)": photo_fingerprint(PlantPhoto.objects.filter(plant=plant).exclude(image="")),
        "일기": fingerprint(DiaryEntry.objects.filter(plant=plant), fields_of(DiaryEntry, ["owner_id"])),
        "할 일": fingerprint(Task.objects.filter(plant=plant), fields_of(Task, ["owner_id"])),
        "상담 대화": fingerprint(ChatMessage.objects.filter(plant=plant), fields_of(ChatMessage, ["owner_id"])),
        "식물과 대화": fingerprint(TalkMessage.objects.filter(plant=plant), fields_of(TalkMessage, ["owner_id"])),
        "LCD 일기": fingerprint(DeviceDiary.objects.filter(plant=plant), fields_of(DeviceDiary)),
        "식물이 쓴 일기": fingerprint(PlantDiary.objects.filter(plant=plant), fields_of(PlantDiary)),
    }


def user_tables(user):
    profile = Profile.objects.filter(user=user).first()
    return {
        "화분 수": {"count": Plant.objects.filter(owner=user).count(), "hash": "-"},
        "기기 수": {"count": SensorDevice.objects.filter(owner=user).count(), "hash": "-"},
        "할 일 체크": fingerprint(TodoCheck.objects.filter(owner=user), ["date", "key"]),
        "상담 질문 수": fingerprint(ChatUsage.objects.filter(owner=user), ["date", "count"]),
        "대화 질문 수": fingerprint(TalkUsage.objects.filter(owner=user), ["date", "count"]),
        "조건 변경 시각": {
            "count": int(bool(profile and profile.condition_changed_at)),
            "hash": hashlib.sha256(repr(profile.condition_changed_at if profile else None).encode()).hexdigest()[:16],
        },
    }


def device_tables(device):
    return {
        "원시값": fingerprint(DeviceReading.objects.filter(device=device), fields_of(DeviceReading)),
        "채널 연결": fingerprint(DeviceChannel.objects.filter(device=device), ["channel", "plant_id"]),
        "연결 기록": fingerprint(ChannelPeriod.objects.filter(device=device), fields_of(ChannelPeriod)),
        "환산식": fingerprint(SoilCalibration.objects.filter(device=device), fields_of(SoilCalibration)),
        "방문": fingerprint(DeviceVisit.objects.filter(device=device), fields_of(DeviceVisit)),
        "LCD 일기": fingerprint(DeviceDiary.objects.filter(device=device), fields_of(DeviceDiary)),
        "일기 시도": fingerprint(DiaryRun.objects.filter(device=device), fields_of(DiaryRun)),
        "일기 화분": {"count": int(device.diary_plant_id is not None), "hash": hashlib.sha256(repr(device.diary_plant_id).encode()).hexdigest()[:16]},
    }


def cross_owner_counts():
    """주인이 다른 것끼리 가리키는 건수(전체 DB). 0이어야 하는 것과, 결정에 따라 남는 것(LCD 일기)을 함께 센다."""
    return {
        "기기 값이 다른 주인 화분에": SensorReading.objects.filter(device_reading__isnull=False)
        .exclude(plant__owner_id=F("device_reading__device__owner_id")).count(),
        "채널이 다른 주인 화분에": DeviceChannel.objects.filter(plant__isnull=False).exclude(plant__owner_id=F("device__owner_id")).count(),
        "연결 기록이 다른 주인 화분에(옮긴 화분의 지난 구간, 계산에는 안 씀)": ChannelPeriod.objects.filter(plant__isnull=False).exclude(plant__owner_id=F("device__owner_id")).count(),
        "일기 화분이 다른 주인 화분": SensorDevice.objects.filter(diary_plant__isnull=False).exclude(diary_plant__owner_id=F("owner_id")).count(),
        "일기·할 일·대화 주인이 화분 주인과 다름": sum(
            model.objects.filter(plant__isnull=False).exclude(owner_id=F("plant__owner_id")).count()
            for model in (DiaryEntry, Task, ChatMessage, TalkMessage)
        ),
        "LCD 일기가 다른 주인 화분 이름으로(남겨 두기로 한 것)": DeviceDiary.objects.filter(plant__isnull=False)
        .exclude(plant__owner_id=F("device__owner_id")).count(),
    }


def mark(prev, now):
    if prev is None:
        return " [비교 대상 없음]"
    if prev == now:
        return " [같음]"
    if prev["count"] == now["count"]:
        return " [개수 같음·해시 다름]"
    return f" [개수 다름: {prev['count']:,}→{now['count']:,}]"


class Command(BaseCommand):
    help = "계정 옮기기 전후 비교용으로 화분·사용자·기기별 개수와 해시만 출력한다(읽기 전용)."

    def add_arguments(self, parser):
        parser.add_argument("--user", action="append", required=True, help="대상 계정 닉네임(여러 번 쓸 수 있음)")
        parser.add_argument("--save", help="결과를 JSON 파일로 저장")
        parser.add_argument("--compare", help="저장해 둔 JSON과 비교해 같음/다름을 출력")

    def handle(self, *args, **opts):
        users = []
        for name in opts["user"]:
            user = User.objects.filter(username__iexact=name.strip()).first()
            if user is None:
                raise CommandError(f"계정 {name}이(가) 없어요.")
            users.append(user)

        old = None
        if opts["compare"]:
            try:
                with open(opts["compare"], encoding="utf-8") as f:
                    old = json.load(f)
            except (OSError, ValueError):
                raise CommandError(f"비교할 파일을 읽을 수 없어요: {opts['compare']}") from None

        ids = [u.pk for u in users]
        plants = list(Plant.objects.filter(owner_id__in=ids).select_related("owner").order_by("pk"))
        # 저장해 둔 쪽에만 있는 화분·기기도 함께 본다(옮긴 뒤 사라졌는지 확인).
        if old:
            plant_ids = {int(k) for k in old.get("plants", {})} - {p.pk for p in plants}
            plants += list(Plant.objects.filter(pk__in=plant_ids).select_related("owner"))
        devices = list(SensorDevice.objects.filter(Q(owner_id__in=ids) | Q(device_id__in=(old or {}).get("devices", {}).keys())).select_related("owner").order_by("device_id"))

        result = {
            "plants": {str(p.pk): plant_tables(p) for p in plants},
            "users": {u.username: user_tables(u) for u in users},
            "devices": {d.device_id: device_tables(d) for d in devices},
            "cross": cross_owner_counts(),
        }
        labels = {
            "plants": {str(p.pk): f"화분 #{p.pk} ({p.owner.username} {p.slot})" for p in plants},
            "users": {u.username: f"계정 {u.username}" for u in users},
            "devices": {d.device_id: f"기기 {d.device_id} ({d.owner.username})" for d in devices},
        }

        w = self.stdout.write
        w("계정 옮기기 지문 (개수·해시만)")
        for section in ("plants", "users", "devices"):
            for key, tables in result[section].items():
                w(f"  {labels[section][key]}")
                prev_tables = (old or {}).get(section, {}).get(key, {}) if old is not None else None
                for name, fp in tables.items():
                    text = f"    {name}: {fp['count']:,}개 {fp['hash']}"
                    if old is not None:
                        text += mark(prev_tables.get(name), fp)
                    w(text)
            if old is not None:
                for key in sorted(set(old.get(section, {})) - set(result[section])):
                    w(f"  {section} {key}: 지금은 없음")
        w("  교차 참조(주인이 다른 것끼리):")
        for name, count in result["cross"].items():
            prev = (old or {}).get("cross", {}).get(name)
            extra = f" (전 {prev:,})" if old is not None and prev is not None else ""
            w(f"    {name}: {count:,}건{extra}")

        if opts["save"]:
            with open(opts["save"], "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=1, default=str)
            w(f"저장했어요: {opts['save']}")
