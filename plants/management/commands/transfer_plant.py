"""화분 하나와 그 화분을 재는 기기를 다른 계정으로 옮긴다.

    python manage.py transfer_plant --from 8jo --slot D --expect-name 토토 --device pi-02-0b07 --to 8jo2 --copy-condition-time --dry-run
    python manage.py transfer_plant --from 8jo --slot D --expect-name 토토 --device pi-02-0b07 --to 8jo2 --copy-condition-time

- 옮기는 것·남기는 것은 plants/transfer.py 참고. 다른 기기에서 온 과거 값은 분리해서(값은 그대로) 새 계정 화분에 남긴다.
- 하나라도 못 옮기면 아무것도 바꾸지 않는다(트랜잭션 하나). 다시 실행하면 이미 옮긴 것은 건너뛴다.
- 출력은 건수만(측정값·대화·일기 내용·키·메일 주소는 출력하지 않음). 메일·알림을 만들지 않는다.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from plants.models import Plant, SensorDevice
from plants.transfer import TransferError, transfer_plant

User = get_user_model()


def find_user(name, label):
    user = User.objects.filter(username__iexact=name.strip()).first()
    if user is None:
        raise CommandError(f"{label} 계정 {name}이(가) 없어요.")
    return user


class Command(BaseCommand):
    help = "화분 하나와 그 화분을 재는 기기를 다른 계정으로 옮긴다(--dry-run으로 먼저 확인)."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="from_user", required=True, help="지금 주인 닉네임 (예: 8jo)")
        parser.add_argument("--slot", required=True, help="옮길 화분 자리 (예: D)")
        parser.add_argument("--device", required=True, help="함께 옮길 기기 ID (예: pi-02-0b07)")
        parser.add_argument("--to", dest="to_user", required=True, help="받을 계정 닉네임 (사이트에서 가입한 계정)")
        parser.add_argument("--to-slot", help="받을 계정에서 쓸 자리 (기본: 지금 자리 그대로)")
        parser.add_argument("--expect-name", help="화분 이름 확인용 (다르면 멈춤)")
        parser.add_argument("--copy-condition-time", action="store_true", help="실험 조건 변경 시각을 받을 계정에 복사")
        parser.add_argument("--dry-run", action="store_true", help="바꾸지 않고 건수만 보여 준다")

    def handle(self, *args, **opts):
        from_user = find_user(opts["from_user"], "옮길")
        to_user = find_user(opts["to_user"], "받을")
        device = SensorDevice.objects.filter(device_id=opts["device"]).first()
        if device is None:
            raise CommandError(f"기기 {opts['device']}가 없어요.")
        slot = opts["slot"].strip().upper()
        to_slot = (opts["to_slot"] or slot).strip().upper()

        # 화분은 --from 계정의 --slot으로 찾는다. 기기가 이미 받을 계정 것이면(옮긴 뒤 다시 실행) 받을 계정의 --to-slot에서 찾는다
        # — 옛 주인이 같은 자리에 새 화분을 만들었어도 건드리지 않게.
        if device.owner_id == to_user.pk:
            plant = Plant.objects.filter(owner=to_user, slot=to_slot).first()
            where = f"{to_user.username} 계정의 {to_slot}"
        else:
            plant = Plant.objects.filter(owner=from_user, slot=slot).first()
            where = f"{from_user.username} 계정의 {slot}"
        if plant is None:
            raise CommandError(f"{where} 화분이 없어요.")
        if device.owner_id not in (from_user.pk, to_user.pk):
            raise CommandError(f"기기 {device.device_id}는 {from_user.username} 계정의 기기가 아니에요.")
        if opts["expect_name"] is not None and plant.name != opts["expect_name"].strip():
            raise CommandError("화분 이름이 --expect-name과 달라요. 자리와 이름을 확인해 주세요.")

        try:
            r = transfer_plant(
                plant, device, from_user, to_user, to_slot=to_slot,
                copy_condition_time=opts["copy_condition_time"], dry_run=opts["dry_run"],
            )
        except TransferError as exc:
            raise CommandError(str(exc)) from None

        dry = opts["dry_run"]
        if dry:
            head = "[미리 보기 — 바꾸지 않았어요]"
        else:
            head = "[확인했어요]" if r.already else "[적용했어요]"
        will = "옮길" if dry else "옮긴"
        w = self.stdout.write
        w(f"{head} {r.from_slot} 화분 + {device.device_id}: {from_user.username} → {to_user.username} ({r.to_slot} 자리)")
        if r.already:
            w("이미 옮겨져 있어요. 바꿀 것이 없어요.")
        w(f"  화분: {'예' if r.plant_moved else '이미 받을 계정'} / 기기: {'예' if r.device_moved else '이미 받을 계정'}")
        w(f"  화분을 따라가는 것: 센서 값 {r.readings:,}행(이 기기 값 {r.readings_from_device:,}행), 알림 {r.alerts}개, 사진 {r.photos}장")
        if r.detached:
            for device_id, count in r.detached.items():
                w(f"  분리{'할' if dry else '한'} 과거 값({device_id}에서 온 값, 값은 그대로): {count:,}행")
        else:
            w("  분리할 과거 값: 0행")
        w(f"  다른 기기 연결 기록(기록으로 남김, 그 기기 계산에서는 빠짐): {r.periods_kept}개, 다른 기기 일기 화분 해제: {r.other_diary_plant_cleared}개")
        w(f"  옛 주인에게 남는 LCD 일기(다른 기기가 쓴 것): {r.other_lcd_diaries_kept}개")
        w(f"  주인 바꿀 기록: 일기 {r.diary_entries}개, 할 일 {r.tasks}개, 상담 대화 {r.chats}개, 식물과 대화 {r.talks}개")
        w(f"  {will} 자동 할 일 체크: {r.todo_checks}개" + (f" (겹쳐서 버림 {r.todo_dropped}개)" if r.todo_dropped else ""))
        if r.device_links:
            w(f"  기기 채널 연결: " + ", ".join(f"soil{ch} → {r.to_slot} 화분" for ch in r.device_links))
        else:
            w("  기기 채널 연결: 연결 없음(옮긴 뒤 새 계정에서 연결)")
        w(
            f"  기기를 따라가는 것: 연결 채널 {r.device_channels}개, 원시값 {r.device_readings:,}행, 연결 기록 {r.device_periods}개, "
            f"LCD 일기 {r.device_lcd_diaries}개, 방문 {r.device_visits}개"
        )
        if dry:
            w(f"  새 폴더로 옮길 사진 파일(하루 GIF 포함): {r.photos_to_move}개")
        else:
            w(f"  새 폴더로 옮긴 사진 파일(하루 GIF 포함): {r.photos_moved}개" + (f", 파일 없음 {r.photos_missing}개" if r.photos_missing else ""))
        if opts["copy_condition_time"]:
            w(f"  실험 조건 변경 시각 복사: {'예' if r.condition_copied else '아니요(없거나 이미 같음)'}")
