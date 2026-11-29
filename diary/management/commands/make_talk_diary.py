"""옛 이름(한 배포 동안만): make_talk_diary --due = make_plant_diary --due.

대화 일기는 '식물이 쓴 일기'(화분 기준 하루 하나)로 합쳐졌다. 예전 scheduler가 이 이름을 불러도 같은 화분 일기를
하루에 두 번 만들지 않는다(그날 일기가 있으면 건너뜀).
"""

from django.core.management.base import BaseCommand, CommandError

from companion.management.commands.make_plant_diary import run_and_report


class Command(BaseCommand):
    help = "(옛 이름) make_plant_diary --due와 같다."

    def add_arguments(self, parser):
        parser.add_argument("--due", action="store_true", help="scheduler용 정기 실행")
        parser.add_argument("--dry-run", action="store_true", help="만들 화분 수만 센다")

    def handle(self, *args, due=False, dry_run=False, **options):
        if not due:
            raise CommandError("--due가 필요해요.")
        run_and_report(self.stdout, dry_run=dry_run)
