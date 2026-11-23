"""센서를 다른 화분으로 옮겨 꽂았을 때 채널 값을 시각으로 나눈다.

--at 이전 값은 지금 연결된 화분에 그대로 두고, --at 이후 값은 --to-slot 화분으로 옮긴다(원시값으로 다시 계산).
옛 화분의 열린 알림은 해결로 표시하고(기록은 그대로), 일기 화분·--at 날짜 이후 LCD 일기는 새 화분으로 옮긴다.
다시 실행해도 결과가 같다. 출력은 건수만(측정값·키는 출력하지 않음).

    python manage.py split_channel --device pi-01 --channel 4 --to-slot E --at 2026-11-21T06:00 --dry-run
    python manage.py split_channel --device pi-01 --channel 4 --to-slot E --at 2026-11-21T06:00
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from plants.devices import RowError, SplitError, parse_time, split_channel
from plants.models import Plant, SensorDevice


class DryRun(Exception):
    pass


def slot_of(plant):
    return f"{plant.slot} 화분" if plant is not None else "(없음)"


class Command(BaseCommand):
    help = "채널 값을 --at 시각으로 나눠, 그 뒤 값을 다른 화분으로 옮긴다."

    def add_arguments(self, parser):
        parser.add_argument("--device", required=True, help="기기 ID (예: pi-01)")
        parser.add_argument("--channel", required=True, type=int, choices=[1, 2, 3, 4], help="토양수분 채널 번호(1~4)")
        parser.add_argument("--to-slot", required=True, help="옮길 화분 자리(기기 주인의 화분, 예: E)")
        parser.add_argument("--at", required=True, help="나누는 시각 YYYY-MM-DDTHH:MM (시간대가 없으면 서울 시각)")
        parser.add_argument("--dry-run", action="store_true", help="바꾸지 않고 건수만 보여 준다")

    def handle(self, *args, **opts):
        device = SensorDevice.objects.filter(device_id=opts["device"]).first()
        if device is None:
            raise CommandError(f"기기 {opts['device']}가 없어요.")
        slot = opts["to_slot"].strip().upper()
        to_plant = Plant.objects.filter(owner=device.owner, slot=slot).first()
        if to_plant is None:
            raise CommandError(f"기기 주인에게 {slot} 화분이 없어요. 사이트에서 먼저 화분을 만들어 주세요.")
        try:
            at = parse_time(opts["at"])
        except RowError as exc:
            raise CommandError(str(exc)) from None

        result = None
        try:
            with transaction.atomic():
                result = split_channel(device, opts["channel"], to_plant, at)
                if opts["dry_run"]:
                    raise DryRun
        except DryRun:
            pass
        except SplitError as exc:
            raise CommandError(str(exc)) from None

        when = timezone.localtime(at).strftime("%Y-%m-%d %H:%M")
        dry = opts["dry_run"]
        if dry:
            head = "[미리 보기 — 바꾸지 않았어요]"
        else:
            head = "[확인했어요]" if result.already else "[적용했어요]"
        will = "할" if dry else "한"
        w = self.stdout.write
        w(f"{head} {device.device_id} soil{opts['channel']}: {slot_of(result.from_plant)} → {slot_of(to_plant)}, 기준 {when}(서울)")
        if result.already:
            w("이미 같은 시각으로 나눠져 있어요. 바꿀 것이 없어요.")
        w(f"  {slot_of(result.from_plant)} {when} 이전 값(그대로 남음): {result.from_before_kept:,}행")
        w(f"  {slot_of(result.from_plant)} {when} 이후 값: {result.from_after_before:,}행 → {result.from_after_after:,}행")
        w(f"  {slot_of(to_plant)} 기기 값: {result.to_before:,}행 → {result.to_after:,}행")
        w(f"  해결로 표시{will} {slot_of(result.from_plant)} 열린 알림: {result.alerts_resolved}개")
        w(f"  새 화분으로 옮{'길' if dry else '긴'} LCD 일기: {result.diaries_moved}개, 일기 화분 변경: {'예' if result.diary_plant_changed else '아니요'}")
