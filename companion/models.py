"""Pi LCD 절전 화면용: 방문 기록(PIR), 식물 시점 일기, 일기 생성 실행 기록.

- 모두 기기(SensorDevice)에 붙는다. 기기 API는 그 기기의 키로만 읽고 쓴다.
- 방문은 시각만 저장하고 30일 뒤 지운다(settings.VISIT_KEEP_DAYS).
- 일기는 성공한 것만 저장한다(기기·날짜마다 하나). 실패하면 전날 일기가 그대로 최신이다.
"""

from django.db import models
from django.utils import timezone


class DeviceVisit(models.Model):
    device = models.ForeignKey("plants.SensorDevice", on_delete=models.CASCADE, related_name="visits", verbose_name="기기")
    time = models.DateTimeField("방문 시각")
    received_at = models.DateTimeField("받은 시각", default=timezone.now)

    class Meta:
        ordering = ["-time"]
        constraints = [models.UniqueConstraint(fields=["device", "time"], name="unique_device_visit_time")]
        verbose_name = verbose_name_plural = "방문 기록"

    def __str__(self):
        return f"{self.device} {timezone.localtime(self.time):%Y-%m-%d %H:%M:%S}"


class DeviceDiary(models.Model):
    """식물 시점 일기 + 기분별 짧은 문장. lines = {"happy": [...], "sad": [...], "angry": [...]}."""

    device = models.ForeignKey("plants.SensorDevice", on_delete=models.CASCADE, related_name="diaries", verbose_name="기기")
    # 화분을 지우면 그 화분의 일기도 함께 지운다(plants/removal.py). SET_NULL은 다른 경로 대비.
    plant = models.ForeignKey(
        "plants.Plant", on_delete=models.SET_NULL, null=True, blank=True, related_name="device_diaries", verbose_name="화분"
    )
    date = models.DateField("날짜")  # 서울 날짜
    diary = models.TextField("일기")
    lines = models.JSONField("기분별 문장", default=dict)
    model = models.CharField("모델", max_length=60, blank=True)
    created_at = models.DateTimeField("만든 시각", default=timezone.now)

    class Meta:
        ordering = ["-date"]
        constraints = [models.UniqueConstraint(fields=["device", "date"], name="unique_device_diary_date")]
        verbose_name = verbose_name_plural = "식물 일기(LCD)"

    def __str__(self):
        return f"{self.device} {self.date}"


class DiaryRun(models.Model):
    """일기 생성 시도 한 번. 하루 호출 상한·중복 실행 방지·실패 기록용(본문은 남기지 않는다)."""

    TRIGGERS = [("schedule", "매일 자동"), ("manual", "관리 명령"), ("web", "내 기기 화면")]

    device = models.ForeignKey("plants.SensorDevice", on_delete=models.CASCADE, related_name="diary_runs", verbose_name="기기")
    date = models.DateField("날짜")
    attempt = models.PositiveSmallIntegerField("회차")
    trigger = models.CharField("실행 방법", max_length=10, choices=TRIGGERS)
    llm_calls = models.PositiveSmallIntegerField("LLM 호출 수", default=0)
    ok = models.BooleanField("성공", default=False)
    error_kind = models.CharField("실패 종류", max_length=30, blank=True)
    started_at = models.DateTimeField("시작", default=timezone.now)
    finished_at = models.DateTimeField("끝", null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]
        constraints = [models.UniqueConstraint(fields=["device", "date", "attempt"], name="unique_diary_run_attempt")]
        verbose_name = verbose_name_plural = "일기 생성 기록"

    def __str__(self):
        return f"{self.device} {self.date} #{self.attempt}"
