"""화분 측정값 지문(읽기 전용): 화분마다 --at 이전·이후 값의 개수와 해시(SHA-256 앞 16자리)만 출력한다.

환산식·채널 연결을 바꾸기 전후로 실행해, 바뀌면 안 되는 값(예: 옮기기 전 화분 기간)이 그대로인지 확인한다.
측정값·키는 출력하지 않는다. DB를 바꾸지 않는다.

    python manage.py reading_fingerprint --device pi-01 --at 2026-11-21T06:00 --save docker_test/fp_before.json
    python manage.py reading_fingerprint --device pi-01 --at 2026-11-21T06:00 --compare docker_test/fp_before.json
"""

import hashlib
import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from plants.devices import RowError, parse_time
from plants.models import Plant, SensorDevice, SensorReading

FIELDS = ("measured_at", "moisture", "light", "temp", "humidity", "device_reading_id")


def fingerprint(qs):
    digest = hashlib.sha256()
    count = 0
    for row in qs.order_by("measured_at", "device_reading_id", "id").values_list(*FIELDS).iterator():
        digest.update(repr(row).encode())
        count += 1
    return {"count": count, "hash": digest.hexdigest()[:16]}


class Command(BaseCommand):
    help = "화분마다 --at 이전·이후 측정값의 개수와 해시만 출력한다(읽기 전용)."

    def add_arguments(self, parser):
        parser.add_argument("--device", required=True, help="기기 ID (이 기기 주인의 화분 전부)")
        parser.add_argument("--at", required=True, help="나누는 시각 YYYY-MM-DDTHH:MM (시간대가 없으면 서울 시각)")
        parser.add_argument("--save", help="결과를 JSON 파일로 저장")
        parser.add_argument("--compare", help="저장해 둔 JSON과 비교해 같음/다름을 출력")

    def handle(self, *args, **opts):
        device = SensorDevice.objects.filter(device_id=opts["device"]).first()
        if device is None:
            raise CommandError(f"기기 {opts['device']}가 없어요.")
        try:
            at = parse_time(opts["at"])
        except RowError as exc:
            raise CommandError(str(exc)) from None

        result = {}
        for plant in Plant.objects.filter(owner=device.owner).order_by("slot"):
            qs = SensorReading.objects.filter(plant=plant)
            result[plant.slot] = {
                "before": fingerprint(qs.filter(measured_at__lt=at)),
                "after": fingerprint(qs.filter(measured_at__gte=at)),
            }

        old = None
        if opts["compare"]:
            try:
                with open(opts["compare"], encoding="utf-8") as f:
                    old = json.load(f)["plants"]
            except (OSError, ValueError, KeyError):
                raise CommandError(f"비교할 파일을 읽을 수 없어요: {opts['compare']}") from None

        when = timezone.localtime(at).strftime("%Y-%m-%d %H:%M")
        self.stdout.write(f"{device.device_id} 주인의 화분 측정값 지문 (기준 {when} 서울)")
        for slot, parts in result.items():
            line = []
            for key, label in (("before", "이전"), ("after", "이후")):
                fp = parts[key]
                text = f"{label} {fp['count']:,}행 {fp['hash']}"
                if old is not None:
                    prev = (old.get(slot) or {}).get(key)
                    if prev is None:
                        text += " [비교 대상 없음]"
                    elif prev == fp:
                        text += " [같음]"
                    elif prev["count"] == fp["count"]:
                        text += " [개수 같음·해시 다름]"
                    else:
                        text += f" [개수 다름: {prev['count']:,}→{fp['count']:,}]"
                line.append(text)
            self.stdout.write(f"  {slot} 화분: " + " / ".join(line))

        if opts["save"]:
            with open(opts["save"], "w", encoding="utf-8") as f:
                json.dump({"device": device.device_id, "at": at.isoformat(), "plants": result}, f, ensure_ascii=False, indent=1)
            self.stdout.write(f"저장했어요: {opts['save']}")
