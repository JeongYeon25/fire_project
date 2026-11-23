"""토양수분 채널의 환산식을 어느 시각부터 바꾼다(그 전 값은 그대로).

센서를 다른 흙(화분)에 옮겨 꽂아 다시 쟀을 때 쓴다. since 이후 원시값으로 화분 값만 다시 계산한다(알림은 만들지 않음).
다시 실행해도 결과가 같다. 출력은 건수만(측정값·키는 출력하지 않음).

    python manage.py set_soil_calibration --device pi-01 --channel 4 --since 2026-11-21T06:00 --air 445 --water 213 --dry-run
    python manage.py set_soil_calibration --device pi-01 --channel 4 --since 2026-11-21T06:00 --air 445 --water 213
    python manage.py set_soil_calibration --device pi-01 --channel 4 --since 2026-11-21T06:00 --remove   # 되돌리기
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from plants.devices import CalibrationError, RowError, parse_time, set_soil_calibration
from plants.models import Plant, SensorDevice

STATUS = {
    "created": "새 환산식을 넣었어요",
    "updated": "환산식 값을 바꿨어요",
    "removed": "환산식을 지웠어요(채널 기본값으로)",
    "same": "이미 같은 값이에요. 바꿀 것이 없어요",
    "missing": "그 시각에 넣은 환산식이 없어요. 바꿀 것이 없어요",
}


class DryRun(Exception):
    pass


class Command(BaseCommand):
    help = "토양수분 채널의 환산식(마른 흙·물 준 직후 원시값)을 --since 시각부터 바꾸고 그 뒤 화분 값만 다시 계산한다."

    def add_arguments(self, parser):
        parser.add_argument("--device", required=True, help="기기 ID (예: pi-01)")
        parser.add_argument("--channel", required=True, type=int, choices=[1, 2, 3, 4])
        parser.add_argument("--since", required=True, help="적용 시작 YYYY-MM-DDTHH:MM (시간대가 없으면 서울 시각)")
        parser.add_argument("--air", type=int, help="마른 흙 원시값(0%%)")
        parser.add_argument("--water", type=int, help="물 준 직후 원시값(100%%)")
        parser.add_argument("--note", default="", help="메모(예: 2026-11-23 흙 기준 재보정)")
        parser.add_argument("--remove", action="store_true", help="그 시각의 환산식을 지운다")
        parser.add_argument("--dry-run", action="store_true", help="바꾸지 않고 건수만 보여 준다")

    def handle(self, *args, **opts):
        device = SensorDevice.objects.filter(device_id=opts["device"]).first()
        if device is None:
            raise CommandError(f"기기 {opts['device']}가 없어요.")
        try:
            since = parse_time(opts["since"])
        except RowError as exc:
            raise CommandError(str(exc)) from None
        if not opts["remove"] and (opts["air"] is None or opts["water"] is None):
            raise CommandError("--air와 --water가 필요해요(지우려면 --remove).")

        result = None
        try:
            with transaction.atomic():
                result = set_soil_calibration(
                    device, opts["channel"], since, opts["air"], opts["water"], opts["note"][:80], remove=opts["remove"]
                )
                if opts["dry_run"]:
                    raise DryRun
        except DryRun:
            pass
        except CalibrationError as exc:
            raise CommandError(str(exc)) from None

        when = timezone.localtime(since).strftime("%Y-%m-%d %H:%M")
        head = "[미리 보기 — 바꾸지 않았어요]" if opts["dry_run"] else "[적용했어요]"
        w = self.stdout.write
        w(f"{head} {device.device_id} soil{opts['channel']} {when}(서울)부터: {STATUS[result.status]}")
        if opts["remove"]:
            w("  환산식: 채널 기본값")
        else:
            w(f"  환산식: 마른 흙 {opts['air']} = 0%, 물 준 직후 {opts['water']} = 100%")
        w(f"  {when} 이후 다시 계산한 화분 값: {result.rebuilt:,}행 ({when} 이전 값은 그대로)")
        slots = dict(Plant.objects.filter(pk__in=result.plants).values_list("pk", "slot"))
        for pid, (before, after) in result.plants.items():
            w(f"  {slots.get(pid, '?')} 화분 {when} 이후 값: {before:,}행 → {after:,}행")
