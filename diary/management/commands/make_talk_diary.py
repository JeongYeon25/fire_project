"""식물과 대화로 쓰는 일기 자동 생성(scheduler용).

  python manage.py make_talk_diary --due            TALK_DIARY_HOUR(서울) 이후, 그날 정상 대화가 있고 대화 일기가 없는 화분만 만든다
  python manage.py make_talk_diary --due --dry-run  만들 화분 수만 센다(LLM 호출·저장 없음)

출력에는 건수와 실패 종류만 쓴다(대화·일기 본문, 화분 이름, 사용자 정보는 쓰지 않는다).
"""

from django.core.management.base import BaseCommand, CommandError

from diary.talk_diary import run_due

STOPPED = {
    "quota": "LLM 사용량 한도라 오늘은 남은 화분을 건너뛰어요.",
    "auth": "LLM 키 오류라 오늘은 남은 화분을 건너뛰어요.",
    "global_limit": "오늘 전체 대화 일기 한도에 닿아 멈췄어요.",
}


class Command(BaseCommand):
    help = "식물과 대화로 쓰는 일기를 자동으로 만든다(21시 이후, 그날 대화가 있고 일기가 없는 화분만)."

    def add_arguments(self, parser):
        parser.add_argument("--due", action="store_true", help="scheduler용 정기 실행")
        parser.add_argument("--dry-run", action="store_true", help="만들 화분 수만 센다")

    def handle(self, *args, due=False, dry_run=False, **options):
        if not due:
            raise CommandError("--due가 필요해요.")
        summary = run_due(dry_run=dry_run)
        if dry_run:
            if summary.stopped in ("early", "disabled", "stopped"):
                self.stdout.write(f"지금은 만들지 않아요({summary.stopped}).")
            else:
                self.stdout.write(f"만들 화분 {summary.made}개")
            return
        if summary.made or summary.failed:
            line = f"대화 일기 만듦 {summary.made}개, 실패 {summary.failed}개, 건너뜀 {summary.skipped}개"
            if summary.errors:
                line += " (" + ", ".join(f"{k} {v}" for k, v in sorted(summary.errors.items())) + ")"
            self.stdout.write(line)
        if summary.stopped in STOPPED:
            self.stdout.write(STOPPED[summary.stopped])
