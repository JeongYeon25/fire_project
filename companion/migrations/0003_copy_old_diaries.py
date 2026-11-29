"""예전 일기를 식물이 쓴 일기(PlantDiary, 화분 기준)로 복사한다. 원래 행은 지우지도 바꾸지도 않는다.

1. 기기 일기(DeviceDiary) → 화분이 있는 행만. 같은 화분·날짜에 여러 기기 일기가 있으면 가장 최근 것 하나만(나머지는 건너뜀).
   origin=device_import, used_sensor=True, 기분별 문장 그대로.
2. 대화 일기(DiaryEntry source="talk") → 화분·날짜가 아직 비어 있을 때만. 이미 있으면(같은 날 기기 일기) 충돌로 세고 복사하지 않는다
   (원래 행에 남음). origin=talk_import, used_talk=True, 기분별 문장 없음(LCD API는 이런 행을 건너뛴다).
대화 일기 자동 생성 기록(TalkDiaryRun)·기기 일기 실행 기록(DiaryRun)은 복사하지 않는다.

다시 실행해도 같다(이미 있는 화분·날짜는 건드리지 않음). 되돌리면 복사한 행(origin=device_import/talk_import)만 지운다.
건수는 화면에 출력한다(복사·충돌·건너뜀만, 일기 본문·이름은 출력하지 않는다).
"""

from django.db import migrations


def copy_forward(apps, schema_editor):
    DeviceDiary = apps.get_model("companion", "DeviceDiary")
    PlantDiary = apps.get_model("companion", "PlantDiary")
    DiaryEntry = apps.get_model("diary", "DiaryEntry")

    taken = set(PlantDiary.objects.values_list("plant_id", "date"))
    counts = {"device_copied": 0, "device_skipped": 0, "talk_copied": 0, "talk_conflict": 0, "talk_skipped": 0}

    new_rows = []
    for row in DeviceDiary.objects.order_by("-created_at", "-id"):
        key = (row.plant_id, row.date)
        if row.plant_id is None or key in taken:
            counts["device_skipped"] += 1  # 화분이 없거나, 같은 화분·날짜의 더 최근 기기 일기가 이미 들어감
            continue
        taken.add(key)
        new_rows.append(PlantDiary(
            plant_id=row.plant_id, date=row.date, diary=row.diary, lines=row.lines or {}, used_sensor=True,
            used_talk=False, origin="device_import", model=row.model, created_at=row.created_at,
        ))
        counts["device_copied"] += 1

    for entry in DiaryEntry.objects.filter(source="talk").order_by("-created_at", "-id"):
        key = (entry.plant_id, entry.diary_date)
        if entry.plant_id is None or entry.diary_date is None:
            counts["talk_skipped"] += 1
            continue
        if key in taken:
            counts["talk_conflict"] += 1  # 원래 행(다이어리 일기)에 그대로 남는다
            continue
        taken.add(key)
        new_rows.append(PlantDiary(
            plant_id=entry.plant_id, date=entry.diary_date, diary=entry.content, lines={}, used_sensor=False,
            used_talk=True, origin="talk_import", created_at=entry.created_at,
        ))
        counts["talk_copied"] += 1

    PlantDiary.objects.bulk_create(new_rows)
    if any(counts.values()):
        print(
            "\n  식물이 쓴 일기로 복사: "
            f"기기 일기 복사 {counts['device_copied']}개 · 건너뜀 {counts['device_skipped']}개(화분 없음·같은 날 중복) / "
            f"대화 일기 복사 {counts['talk_copied']}개 · 충돌 {counts['talk_conflict']}개(원래 자리에 남김) · "
            f"건너뜀 {counts['talk_skipped']}개(화분·날짜 없음)"
        )


def copy_backward(apps, schema_editor):
    PlantDiary = apps.get_model("companion", "PlantDiary")
    removed = PlantDiary.objects.filter(origin__in=["device_import", "talk_import"]).delete()[0]
    if removed:
        print(f"\n  복사했던 식물 일기 {removed}개를 지웠어요(원래 행은 그대로).")


class Migration(migrations.Migration):
    dependencies = [
        ("companion", "0002_plant_diary"),
        ("diary", "0004_talk_diary_run"),
    ]

    operations = [migrations.RunPython(copy_forward, copy_backward)]
