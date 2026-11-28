"""화분 하나와 그 화분을 재는 기기를 다른 계정으로 옮긴다(transfer_plant 명령).

옮기는 것
- 화분(Plant.owner·slot). 화분에 붙은 센서 값·알림·사진 행은 화분을 따라간다.
- owner 칸이 따로 있는 것: 일기(DiaryEntry)·할 일(Task)·식물 상담소 대화(ChatMessage)·식물과 대화(TalkMessage).
- 자리 글자로 묶인 자동 할 일 체크(TodoCheck water:/light:<자리>) — 화분을 이번에 옮길 때만.
- 기기(SensorDevice.owner). 채널 연결·연결 기록·환산식·원시값·방문·LCD 일기는 기기를 따라간다.
- 사진 파일(대표 사진 image + 하루 GIF animation): photos/<옛 주인 id>/<자리>/ → photos/<새 주인 id>/<자리>/
  (경로 칸도 새 경로로 바꾸고, DB가 확정된 뒤 옛 파일을 지움).
- (선택) 실험 조건 변경 시각(Profile.condition_changed_at).

옮기지 않는 것
- 하루 질문 수(ChatUsage·TalkUsage — 사용자의 것), 옛 주인의 다른 화분·기기.
- 다른 기기(옛 주인 것)가 이 화분에 쓴 LCD 일기(DeviceDiary) — 기기에 붙어 있어 옛 주인에게 남는다(건수만 알림).

다른 기기에서 온 과거 값은 "분리"한다: 그 SensorReading의 device_reading을 비우고(값·시각은 그대로),
그 기기의 연결 기록(ChannelPeriod)은 기록으로 남긴다. 주인이 다른 화분의 구간은 그 기기 계산(ChannelMap)에서 빠지므로
옛 주인이 그 기기를 다시 계산하거나 지워도 새 주인의 화분 값은 바뀌지 않는다(_rebuild_from은 device_reading__device가 그 기기인 행만 지운다).
채널 연결이 없는 동안에는 이 구간을 근거로 '센서 연결 풀림'으로 판정한다(services.is_released).

모두 트랜잭션 하나. 다시 실행하면 이미 옮긴 것은 건너뛴다(already=True면 바꾼 것 없음).
"""

import logging
import os
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction

from accounts.models import Profile
from advisor.models import ChatMessage, TalkMessage
from companion.models import DeviceDiary
from diary.models import DiaryEntry

from .models import ChannelPeriod, DeviceChannel, PlantPhoto, SensorDevice, SensorReading, Task, TodoCheck
from .removal import _delete_files

logger = logging.getLogger(__name__)


class TransferError(Exception):
    """옮길 수 없는 상태(명령에 그대로 보여 줄 문장). 아무것도 바꾸지 않는다."""


class _DryRun(Exception):
    pass


@dataclass
class TransferResult:
    from_slot: str = ""
    to_slot: str = ""
    plant_moved: bool = False
    device_moved: bool = False
    readings: int = 0  # 화분의 센서 값 전체
    readings_from_device: int = 0  # 옮기는 기기에서 온 값
    detached: dict = field(default_factory=dict)  # 다른 기기 id → 분리한 값 수
    periods_kept: int = 0  # 다른 기기 연결 기록 중 이 화분 구간(남김, 그 기기 계산에서는 빠짐)
    other_diary_plant_cleared: int = 0
    other_lcd_diaries_kept: int = 0
    alerts: int = 0
    photos: int = 0
    photos_to_move: int = 0
    photos_moved: int = 0
    photos_missing: int = 0
    diary_entries: int = 0
    tasks: int = 0
    chats: int = 0
    talks: int = 0
    todo_checks: int = 0
    todo_dropped: int = 0
    device_channels: int = 0
    device_links: list = field(default_factory=list)  # 옮길 화분에 연결된 채널 번호(없으면 빈 목록)
    device_readings: int = 0
    device_periods: int = 0
    device_lcd_diaries: int = 0
    device_visits: int = 0
    condition_copied: bool = False

    @property
    def already(self):
        return not (
            self.plant_moved
            or self.device_moved
            or self.detached
            or self.other_diary_plant_cleared
            or self.photos_to_move
            or self.diary_entries
            or self.tasks
            or self.chats
            or self.talks
            or self.todo_checks
            or self.todo_dropped
            or self.condition_copied
        )


def todo_keys(slot):
    return [f"water:{slot}", f"light:{slot}"]


def photo_dir(owner_id, slot):
    return f"photos/{owner_id}/{slot}/"


def _check(plant, device, from_user, to_user, to_slot, copy_condition_time):
    if from_user.pk == to_user.pk:
        raise TransferError("옮길 계정과 받을 계정이 같아요.")
    if plant.owner_id not in (from_user.pk, to_user.pk):
        raise TransferError("화분 주인이 옮길 계정도 받을 계정도 아니에요.")
    if device.owner_id not in (from_user.pk, to_user.pk):
        raise TransferError(f"기기 {device.device_id}의 주인이 옮길 계정도 받을 계정도 아니에요.")
    if device.archived_at is not None:
        raise TransferError(f"{device.device_id}는 보관한 기기예요.")
    if not (len(to_slot) == 1 and "A" <= to_slot <= "Z"):
        raise TransferError("받을 자리는 A~Z 한 글자로 적어 주세요.")

    # 화분이 남는 기기(옛 주인 것)에 연결돼 있으면, 옮긴 뒤에도 옛 주인 기기 값이 새 계정 화분에 계속 들어간다.
    # 옮기는 기기에는 연결돼 있어도 되고 없어도 된다(센서를 꽂기 전이면 옮긴 뒤 새 계정에서 연결).
    other = DeviceChannel.objects.filter(plant=plant).exclude(device=device).select_related("device").first()
    if other is not None:
        raise TransferError(
            f"화분이 {other.device.device_id}의 soil{other.channel}에 연결돼 있어요. 이 기기는 옮기지 않아서, 옮긴 뒤에도 "
            f"그 기기 값이 새 계정 화분에 들어가요. 내 기기 화면에서 그 채널 연결을 먼저 풀어 주세요."
        )

    # 옮기는 기기가 다른 화분(옛 주인 것)에 연결돼 있으면, 새 계정 기기의 값이 남의 화분에 들어가게 된다.
    wrong = (
        DeviceChannel.objects.filter(device=device, plant__isnull=False).exclude(plant=plant).select_related("plant").order_by("channel").first()
    )
    if wrong is not None:
        raise TransferError(
            f"{device.device_id}의 soil{wrong.channel}이 옮기지 않는 다른 화분({wrong.plant.short_name} · {wrong.plant.slot})에 "
            f"연결돼 있어요. 기기를 옮기면 그 화분 값이 새 계정 기기에서 들어가게 돼요. 내 기기 화면에서 그 채널 연결을 먼저 풀어 주세요."
        )
    if ChannelPeriod.objects.filter(device=device, plant__isnull=False).exclude(plant=plant).exists():
        raise TransferError(f"{device.device_id}의 채널 연결 기록에 다른 화분이 있어요. 관리자 화면의 채널 연결 기록을 확인해 주세요.")
    if SensorReading.objects.filter(device_reading__device=device).exclude(plant=plant).exists():
        raise TransferError(f"{device.device_id}에서 온 값이 다른 화분에도 있어요.")
    if device.diary_plant_id not in (None, plant.pk):
        raise TransferError(f"{device.device_id}의 일기 화분이 다른 화분이에요. 내 기기 화면에서 먼저 바꿔 주세요.")
    if DeviceDiary.objects.filter(device=device, plant__isnull=False).exclude(plant=plant).exists():
        raise TransferError(f"{device.device_id}가 다른 화분 이름으로 쓴 LCD 일기가 있어요.")

    taken = type(plant).objects.filter(owner=to_user, slot=to_slot).exclude(pk=plant.pk)
    if taken.exists():
        raise TransferError(f"받을 계정에 이미 {to_slot} 화분이 있어요. --to-slot으로 빈 자리를 골라 주세요.")
    if device.owner_id != to_user.pk:
        count = SensorDevice.objects.filter(owner=to_user, archived_at__isnull=True).count()
        if count >= settings.DEVICE_LIMIT_PER_USER:
            raise TransferError(f"받을 계정의 기기가 이미 {settings.DEVICE_LIMIT_PER_USER}대예요.")

    if copy_condition_time:
        src = Profile.objects.filter(user=from_user).first()
        dst = Profile.objects.filter(user=to_user).first()
        if dst is None:
            raise TransferError("받을 계정이 가입을 마치지 않았어요(프로필 없음).")
        value = src.condition_changed_at if src else None
        if dst.condition_changed_at is not None and value is not None and dst.condition_changed_at != value:
            raise TransferError("받을 계정에 이미 다른 실험 조건 변경 시각이 있어요.")


def _plan_photos(plant, to_user_id, to_slot):
    """옮길 사진 파일 [(사진, 칸 이름)] — 대표 사진(image)과 하루 GIF(animation) 중 새 폴더에 있지 않은 것."""
    target = photo_dir(to_user_id, to_slot)
    files = []
    for photo in plant.photos.all():
        for field in PlantPhoto.FILE_FIELDS:
            name = getattr(photo, field).name
            if name and not name.startswith(target):
                files.append((photo, field))
    return files


def _move_photo(photo, field, target_dir, copied):
    """사진의 한 칸(image/animation) 파일을 새 폴더로 복사하고 그 칸의 경로를 바꾼다. 옛 이름을 돌려준다(파일이 없으면 None)."""
    file = getattr(photo, field)
    storage = file.storage
    old = file.name
    try:
        handle = storage.open(old, "rb")
    except (FileNotFoundError, OSError):
        return None
    with handle:
        new = storage.save(target_dir + os.path.basename(old), handle)
    copied.append(new)
    PlantPhoto.objects.filter(pk=photo.pk).update(**{field: new})
    return old


def transfer_plant(plant, device, from_user, to_user, to_slot=None, copy_condition_time=False, dry_run=False):
    """plant와 device를 to_user로 옮긴다. TransferResult. dry_run이면 같은 계산을 한 뒤 되돌린다(파일은 건드리지 않음)."""
    result = TransferResult()
    copied = []  # 새로 만든 사진 파일(실패하면 지운다)
    old_files = []  # 옛 사진 파일(확정된 뒤 지운다)
    storage = PlantPhoto._meta.get_field("image").storage
    try:
        with transaction.atomic():
            plant = type(plant).objects.select_for_update().get(pk=plant.pk)
            device = SensorDevice.objects.select_for_update().get(pk=device.pk)
            to_slot = (to_slot or plant.slot).strip().upper()
            _check(plant, device, from_user, to_user, to_slot, copy_condition_time)
            result.from_slot, result.to_slot = plant.slot, to_slot

            # 1) 다른 기기에서 온 과거 값 분리
            others = (
                SensorReading.objects.filter(plant=plant, device_reading__isnull=False)
                .exclude(device_reading__device=device)
                .exclude(device_reading__device__owner=to_user)
                .values_list("device_reading__device__device_id", flat=True)
                .distinct()
            )
            for device_id in sorted(set(others)):
                result.detached[device_id] = SensorReading.objects.filter(
                    plant=plant, device_reading__device__device_id=device_id
                ).update(device_reading=None)
            other_devices = SensorDevice.objects.exclude(pk=device.pk).exclude(owner=to_user)
            # 다른 기기의 연결 기록은 그대로 둔다(기록 보존). 주인이 달라지면 그 기기의 계산(ChannelMap)에서 빠지고,
            # 채널 연결이 없는 동안 '센서 연결 풀림' 판정(services.is_released)의 근거가 된다.
            result.periods_kept = ChannelPeriod.objects.filter(device__in=other_devices, plant=plant).count()
            result.other_diary_plant_cleared = other_devices.filter(diary_plant=plant).update(diary_plant=None)
            result.other_lcd_diaries_kept = DeviceDiary.objects.filter(device__in=other_devices, plant=plant).count()

            # 2) 화분
            if plant.owner_id != to_user.pk:
                old_keys = todo_keys(plant.slot)
                new_keys = dict(zip(old_keys, todo_keys(to_slot)))
                for check in TodoCheck.objects.filter(owner=from_user, key__in=old_keys):
                    new_key = new_keys[check.key]
                    if TodoCheck.objects.filter(owner=to_user, date=check.date, key=new_key).exists():
                        check.delete()
                        result.todo_dropped += 1
                    else:
                        TodoCheck.objects.filter(pk=check.pk).update(owner=to_user, key=new_key)
                        result.todo_checks += 1
                plant.owner = to_user
                plant.slot = to_slot
                plant.save(update_fields=["owner", "slot"])
                result.plant_moved = True
            elif plant.slot != to_slot:
                raise TransferError(f"화분은 이미 받을 계정의 {plant.slot} 자리에 있어요. --to-slot {plant.slot}로 다시 실행해 주세요.")

            # 3) owner 칸이 따로 있는 기록
            result.diary_entries = DiaryEntry.objects.filter(plant=plant).exclude(owner=to_user).update(owner=to_user)
            result.tasks = Task.objects.filter(plant=plant).exclude(owner=to_user).update(owner=to_user)
            result.chats = ChatMessage.objects.filter(plant=plant).exclude(owner=to_user).update(owner=to_user)
            result.talks = TalkMessage.objects.filter(plant=plant).exclude(owner=to_user).update(owner=to_user)

            # 4) 기기
            if device.owner_id != to_user.pk:
                device.owner = to_user
                device.save(update_fields=["owner"])
                result.device_moved = True

            # 5) 실험 조건 변경 시각
            if copy_condition_time:
                src = Profile.objects.filter(user=from_user).first()
                value = src.condition_changed_at if src else None
                if value is not None:
                    result.condition_copied = bool(
                        Profile.objects.filter(user=to_user, condition_changed_at__isnull=True).update(condition_changed_at=value)
                    )

            # 6) 사진 파일
            photo_files = _plan_photos(plant, to_user.pk, to_slot)
            result.photos_to_move = len(photo_files)  # 파일 수(대표 사진 + 하루 GIF)
            if not dry_run:
                target = photo_dir(to_user.pk, to_slot)
                for photo, field in photo_files:
                    old = _move_photo(photo, field, target, copied)
                    if old is None:
                        result.photos_missing += 1
                    else:
                        old_files.append(old)
                        result.photos_moved += 1

            # 건수(보여 주기용)
            result.readings = SensorReading.objects.filter(plant=plant).count()
            result.readings_from_device = SensorReading.objects.filter(plant=plant, device_reading__device=device).count()
            result.alerts = plant.alerts.count()
            result.photos = plant.photos.count()
            result.device_links = list(
                DeviceChannel.objects.filter(device=device, plant=plant).order_by("channel").values_list("channel", flat=True)
            )
            result.device_channels = len(result.device_links)
            result.device_readings = device.readings.count()
            result.device_periods = device.channel_periods.count()
            result.device_lcd_diaries = device.diaries.count()
            result.device_visits = device.visits.count()

            if dry_run:
                raise _DryRun
            if old_files:
                transaction.on_commit(lambda: _delete_files(storage, old_files))
    except _DryRun:
        pass
    except BaseException:
        for name in copied:
            try:
                storage.delete(name)
            except Exception as exc:  # 경로는 로그에 남기지 않는다
                logger.warning("사진 복사본 정리 실패: %s", type(exc).__name__)
        raise
    return result
