"""식물이 쓴 일기 자동 생성(scheduler용, 화분 기준).

  python manage.py make_plant_diary --due            정리 + DIARY_HOUR(서울) 이후, 기기가 고른 화분과 그날 대화가 있는 화분 중 그날 일기가 없는 것만
  python manage.py make_plant_diary --due --dry-run  만들 화분 수만 센다(LLM 호출·저장 없음)

옛 이름 make_device_diary --due, make_talk_diary --due도 같은 일을 한다(한 배포 동안만 남김). 같은 화분 일기는 하루에 한 번만 만든다.
출력에는 건수와 실패 종류만 쓴다(일기 본문·대화·화분 이름·사용자 정보는 쓰지 않는다).
"""

from django.core.management.base import BaseCommand, CommandError

from companion.services import run_due

STOPPED = {
    "quota": "LLM 사용량 한도라 오늘은 남은 화분을 건너뛰어요.",
    "auth": "LLM 키 오류라 오늘은 남은 화분을 건너뛰어요.",
    "global_limit": "오늘 전체 식물 일기 호출 상한에 닿아 멈췄어요.",
}


def run_and_report(stdout, dry_run=False):
    summary = run_due(dry_run=dry_run)
    if summary.cleaned_visits:
        stdout.write(f"오래된 방문 기록 {summary.cleaned_visits}개를 지웠어요.")
    if dry_run:
        if summary.stopped in ("early", "disabled", "stopped"):
            stdout.write(f"지금은 만들지 않아요({summary.stopped}).")
        else:
            stdout.write(f"만들 화분 {summary.made}개")
        return summary
    if summary.made or summary.failed:
        line = f"식물 일기 만듦 {summary.made}개, 실패 {summary.failed}개, 건너뜀 {summary.skipped}개"
        if summary.errors:
            line += " (" + ", ".join(f"{k} {v}" for k, v in sorted(summary.errors.items())) + ")"
        stdout.write(line)
    if summary.stopped in STOPPED:
        stdout.write(STOPPED[summary.stopped])
    return summary


class Command(BaseCommand):
    help = "식물이 쓴 일기를 자동으로 만든다(21시 이후, 기기가 고른 화분 + 그날 대화가 있는 화분, 그날 일기가 없을 때만)."

    def add_arguments(self, parser):
        parser.add_argument("--due", action="store_true", help="scheduler용 정기 실행")
        parser.add_argument("--dry-run", action="store_true", help="만들 화분 수만 센다")

    def handle(self, *args, due=False, dry_run=False, **options):
        if not due:
            raise CommandError("--due가 필요해요.")
        run_and_report(self.stdout, dry_run=dry_run)
