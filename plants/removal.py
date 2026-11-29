"""화분 완전 삭제.

함께 지우는 것: 센서 값(SensorReading), 사진(행 + 파일), 알림 기록, 식물 상담소 대화·식물과 대화(모두 CASCADE),
그리고 FK가 SET_NULL이라 저절로 지워지지 않는 일기·할 일·식물이 쓴 일기(LCD, companion), 자리(slot) 문자열로 묶인 자동 할 일 체크(TodoCheck).
남기는 것: 기기 원시값(DeviceReading — 기기의 것), 하루 질문 수(ChatUsage — 사용자의 것).
기기 채널은 FK가 SET_NULL이라 연결만 풀리고 채널 행은 남는다(지운 시각까지를 연결 기록 ChannelPeriod로 남김). 화분과 그 센서 알림이 함께 지워지므로
'센서 연결 전'(is_released) 처리나 열린 센서 알림 정리와 충돌하지 않는다.
사진 파일(대표 사진·하루 GIF)은 DB 삭제가 확정된 뒤(on_commit) 지운다.
"""

import logging
import os

from django.db import transaction
from django.utils import timezone

from advisor.models import ChatMessage, TalkMessage
from companion.models import DeviceDiary, PlantDiary
from diary.models import DiaryEntry

from .devices import record_link_change
from .models import Plant, Task, TodoCheck

logger = logging.getLogger(__name__)


def todo_keys(plant):
    """자동 할 일 체크 키(plants.views.todo_items와 같은 규칙)."""
    return [f"water:{plant.slot}", f"light:{plant.slot}"]


def plant_delete_counts(plant):
    """삭제 확인 창에 보여 줄 건수. delete_plant가 지우는 범위와 같다."""
    return {
        "readings": plant.readings.count(),
        "diary": DiaryEntry.objects.filter(owner_id=plant.owner_id, plant=plant).count(),
        "alerts": plant.alerts.count(),
        "photos": plant.photos.count(),
        "tasks": Task.objects.filter(owner_id=plant.owner_id, plant=plant).count(),
        "chats": ChatMessage.objects.filter(owner_id=plant.owner_id, plant=plant).count(),
        "talks": TalkMessage.objects.filter(owner_id=plant.owner_id, plant=plant).count(),
        "plant_diaries": PlantDiary.objects.filter(plant=plant).count(),  # 식물이 쓴 일기(화분과 함께 지워짐)
    }


def linked_channels(plant):
    """연결이 풀릴 기기 채널(보여 주기용)."""
    return list(plant.device_channels.select_related("device").order_by("device__device_id", "channel"))


def _delete_files(storage, names, folders=()):
    """파일을 지우고, 그 파일이 있던 폴더(와 folders)가 비었으면 지운다."""
    folders = set(folders)
    for name in names:
        try:
            storage.delete(name)
        except Exception as exc:  # 파일 하나가 안 지워져도 나머지는 계속. 경로는 로그에 남기지 않는다.
            logger.warning("사진 파일 삭제 실패: %s", type(exc).__name__)
        folders.add(os.path.dirname(name))
    for folder in folders:
        try:
            path = storage.path(folder)
        except NotImplementedError:
            continue
        try:
            if folder and os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
        except OSError:
            pass


def delete_photo_rows(photos):
    """사진 행을 지우고 파일(대표 사진·하루 GIF)은 DB 삭제가 확정된 뒤 지운다."""
    from .models import PlantPhoto

    names = [name for photo in photos for name in photo.file_names()]
    storage = PlantPhoto._meta.get_field("image").storage
    for photo in photos:
        photo.delete()
    transaction.on_commit(lambda: _delete_files(storage, names))


def delete_owner_photo_files_on_commit(user_ids):
    """그 사용자들의 사진 파일(모든 화분, 대표 사진·하루 GIF)을 DB 삭제가 확정된 뒤 지운다. 계정 삭제(관리자) 전에 부른다.
    행은 지우지 않는다(계정 CASCADE가 지움). 사용자 폴더(photos/<사용자id>/)가 비면 함께 지운다."""
    from .models import PlantPhoto

    if not user_ids:
        return 0
    names = [name for photo in PlantPhoto.objects.filter(plant__owner_id__in=user_ids) for name in photo.file_names()]
    if not names:
        return 0
    storage = PlantPhoto._meta.get_field("image").storage
    parents = {os.path.dirname(os.path.dirname(n)) for n in names}  # photos/<사용자id>

    def run():
        _delete_files(storage, names)
        _delete_files(storage, [], folders=parents)

    transaction.on_commit(run)
    return len(names)


def delete_plant(plant):
    """화분과 그 기록을 완전히 지운다. 지운 건수를 돌려준다. 되돌릴 수 없다."""
    with transaction.atomic():
        plant = Plant.objects.select_for_update().get(pk=plant.pk)
        counts = plant_delete_counts(plant)
        photos = [name for photo in plant.photos.all() for name in photo.file_names()]  # 대표 사진 + 하루 GIF
        storage = plant.photos.model._meta.get_field("image").storage

        DiaryEntry.objects.filter(owner_id=plant.owner_id, plant=plant).delete()
        Task.objects.filter(owner_id=plant.owner_id, plant=plant).delete()
        DeviceDiary.objects.filter(plant=plant).delete()
        TodoCheck.objects.filter(owner_id=plant.owner_id, key__in=todo_keys(plant)).delete()
        # 연결돼 있던 채널은 지금까지를 기록으로 남겨, 나중에 다른 화분을 연결해도 지운 화분 시절 값이 넘어가지 않게 한다.
        now = timezone.now()
        for link in plant.device_channels.select_related("device"):
            record_link_change(link.device, link.channel, plant.pk, now)
        plant.delete()  # 센서 값·사진 행·알림·상담 대화 CASCADE, 기기 채널은 연결만 풀림

        transaction.on_commit(lambda: _delete_files(storage, photos))
    return counts
