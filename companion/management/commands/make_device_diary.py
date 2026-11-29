"""기기가 고른 화분의 식물 일기 만들기(관리 명령). --due는 옛 이름(한 배포 동안만): make_plant_diary --due와 같다.

  python manage.py make_device_diary --device pi-01            고른 화분의 오늘 일기가 없으면 만든다
  python manage.py make_device_diary --device pi-01 --force    오늘 일기가 있어도 새로 만든다(하루 호출 상한 안에서)
  python manage.py make_device_diary --device pi-01 --dry-run  LLM에 보낼 재료만 보여 준다(호출·저장 안 함)
  python manage.py make_device_diary --due                     = make_plant_diary --due

출력에는 결과 종류만 쓴다(일기 본문·키는 쓰지 않는다). --dry-run만 재료를 보여 준다.
"""

from django.core.management.base import BaseCommand, CommandError

from companion.management.commands.make_plant_diary import run_and_report
from companion.services import DRY_RUN, MADE, generate_for_device
from plants.models import SensorDevice

MESSAGES = {
    "made": "오늘 일기를 만들었어요.",
    "exists": "오늘 일기가 이미 있어요. 새로 만들려면 --force를 붙이세요.",
    "no_plant": "이 기기 채널에 연결된 화분이 없어 일기를 만들지 않았어요.",
    "no_material": "오늘 센서 기록도 대화도 없어 일기를 만들지 않았어요.",
    "disabled": "LLM 설정(LLM_PROVIDER·LLM_API_KEY·LLM_MODEL)이 없어 만들지 않았어요.",
    "limit": "오늘 LLM 호출 상한에 닿아 만들지 않았어요.",
    "global_limit": "오늘 전체 LLM 호출 상한에 닿아 만들지 않았어요.",
    "busy": "같은 화분의 일기를 만드는 중이라 건너뛰었어요.",
    "failed": "일기를 만들지 못했어요(전에 쓴 일기는 그대로 남아요).",
}


class Command(BaseCommand):
    help = "기기가 고른 화분의 식물 일기를 만든다."

    def add_arguments(self, parser):
        parser.add_argument("--device", help="기기 ID (예: pi-01)")
        parser.add_argument("--force", action="store_true", help="오늘 일기가 있어도 새로 만든다")
        parser.add_argument("--dry-run", action="store_true", help="LLM에 보낼 재료만 보여 준다")
        parser.add_argument("--due", action="store_true", help="(옛 이름) make_plant_diary --due와 같다")

    def handle(self, *args, device=None, force=False, dry_run=False, due=False, **options):
        if due:
            run_and_report(self.stdout, dry_run=dry_run)
            return
        if not device:
            raise CommandError("--device 기기 ID 또는 --due가 필요해요.")
        target = SensorDevice.objects.filter(device_id=device, archived_at__isnull=True).first()
        if target is None:
            raise CommandError(f"기기를 찾지 못했어요(보관한 기기 제외): {device}")
        result = generate_for_device(target, trigger="manual", force=force, dry_run=dry_run)
        if result.status == DRY_RUN:
            self.stdout.write(result.material)
            return
        message = MESSAGES.get(result.status, result.status)
        if result.status == "failed" and result.error_kind:
            message += f" (종류: {result.error_kind})"
        if result.status == MADE:
            lines = result.diary.lines
            message += " 기분별 문장 " + ", ".join(f"{m} {len(lines.get(m, []))}개" for m in ("happy", "sad", "angry"))
        self.stdout.write(message)
