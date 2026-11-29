from django.core.management.base import BaseCommand

from plants.pairing import purge_expired


class Command(BaseCommand):
    help = "만료된 지 하루가 지난 기기 연결 코드를 지운다(scheduler가 10분마다 실행). 출력은 건수만."

    def handle(self, *args, **options):
        self.stdout.write(f"지운 연결 코드 {purge_expired()}개")
