"""LCD 화면용 식물 일기 만들기.

  python manage.py make_device_diary --device pi-01            오늘 일기가 없으면 만든다
  python manage.py make_device_diary --device pi-01 --force    오늘 일기가 있어도 새로 만든다(하루 호출 상한 안에서)
  python manage.py make_device_diary --device pi-01 --dry-run  LLM에 보낼 재료만 보여 준다(호출·저장 안 함)
  python manage.py make_device_diary --due                     scheduler용: 방문 정리 + DIARY_HOUR 이후 오늘 일기가 없는 기기만

출력에는 결과 종류만 쓴다(일기 본문·키는 쓰지 않는다). --dry-run만 재료를 보여 준다.
"""

from django.core.management.base import BaseCommand, CommandError

from plants.models import SensorDevice

from companion.services import DRY_RUN, MADE, generate_diary, run_due

MESSAGES = {
    "made": "오늘 일기를 만들었어요.",
    "exists": "오늘 일기가 이미 있어요. 새로 만들려면 --force를 붙이세요.",
    "no_plant": "이 기기 채널에 연결된 화분이 없어 일기를 만들지 않았어요.",
    "disabled": "LLM 설정(LLM_PROVIDER·LLM_API_KEY·LLM_MODEL)이 없어 만들지 않았어요.",
    "limit": "오늘 LLM 호출 상한에 닿아 만들지 않았어요.",
    "busy": "같은 기기의 일기를 만드는 중이라 건너뛰었어요.",
    "failed": "일기를 만들지 못했어요(전날 일기는 그대로 남아요).",
}


class Command(BaseCommand):
    help = "Pi LCD 화면용 식물 일기를 만든다."

    def add_arguments(self, parser):
        parser.add_argument("--device", help="기기 ID (예: pi-01)")
        parser.add_argument("--force", action="store_true", help="오늘 일기가 있어도 새로 만든다")
        parser.add_argument("--dry-run", action="store_true", help="LLM에 보낼 재료만 보여 준다")
        parser.add_argument("--due", action="store_true", help="scheduler용 정기 실행")

    def handle(self, *args, device=None, force=False, dry_run=False, due=False, **options):
        if due:
            results = run_due()
            made = [k for k, v in results.items() if v == MADE]
            if results.get("cleaned_visits"):
                self.stdout.write(f"오래된 방문 기록 {results['cleaned_visits']}개를 지웠어요.")
            if made:
                self.stdout.write(f"일기를 만든 기기: {', '.join(made)}")
            for key, status in results.items():
                if key != "cleaned_visits" and status == "failed":
                    self.stdout.write(f"{key}: {MESSAGES['failed']}")
            return
        if not device:
            raise CommandError("--device 기기 ID 또는 --due가 필요해요.")
        target = SensorDevice.objects.filter(device_id=device, archived_at__isnull=True).first()
        if target is None:
            raise CommandError(f"기기를 찾지 못했어요(보관한 기기 제외): {device}")
        result = generate_diary(target, trigger="manual", force=force, dry_run=dry_run)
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
