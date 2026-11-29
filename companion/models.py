"""Pi LCD 절전 화면용: 방문 기록(PIR), 식물 시점 일기, 일기 생성 실행 기록.

- 모두 기기(SensorDevice)에 붙는다. 기기 API는 그 기기의 키로만 읽고 쓴다.
- 방문은 시각만 저장하고 30일 뒤 지운다(settings.VISIT_KEEP_DAYS).
- 일기는 성공한 것만 저장한다(기기·날짜마다 하나). 실패하면 전날 일기가 그대로 최신이다.
"""

from django.conf import settings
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


class PlantDiary(models.Model):
    """식물이 쓴 일기(화분 기준, 화분·날짜마다 하나). 그날 센서 기록 + 그날 식물과 나눈 대화를 재료로 한 번에 쓴다.
    lines = {"happy": [...], "sad": [...], "angry": [...]} (LCD 화면용 기분별 짧은 문장).
    origin: ""=새로 쓴 일기, device_import=예전 기기 일기(DeviceDiary)를 복사, talk_import=예전 대화 일기(DiaryEntry source=talk)를 복사.
    화분을 지우면 함께 지워지고, 화분을 다른 계정으로 옮기면 함께 따라간다."""

    ORIGIN_NEW, ORIGIN_DEVICE, ORIGIN_TALK = "", "device_import", "talk_import"
    ORIGINS = [(ORIGIN_NEW, "새로 씀"), (ORIGIN_DEVICE, "기기 일기에서 복사"), (ORIGIN_TALK, "대화 일기에서 복사")]

    plant = models.ForeignKey("plants.Plant", on_delete=models.CASCADE, related_name="plant_diaries", verbose_name="화분")
    date = models.DateField("날짜")  # 서울 날짜
    diary = models.TextField("일기")
    lines = models.JSONField("기분별 문장", default=dict, blank=True)
    used_talk = models.BooleanField("대화 반영", default=False)
    used_sensor = models.BooleanField("센서 기록 반영", default=False)
    origin = models.CharField("출처", max_length=20, choices=ORIGINS, blank=True, default="")
    model = models.CharField("모델", max_length=60, blank=True)
    created_at = models.DateTimeField("만든 시각", default=timezone.now)

    class Meta:
        ordering = ["-date", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["plant", "date"], name="unique_plant_diary_date")]
        verbose_name = verbose_name_plural = "식물이 쓴 일기"

    def __str__(self):
        return f"{self.plant_id} {self.date}"

    @property
    def has_lines(self):
        """LCD에 띄울 기분별 문장이 모두 있는지(복사한 대화 일기는 없다)."""
        lines = self.lines if isinstance(self.lines, dict) else {}
        return all(isinstance(lines.get(m), list) and lines.get(m) for m in ("happy", "sad", "angry"))


class PlantDiaryRun(models.Model):
    """식물 일기 생성 시도 한 번(화분 기준). 하루 호출 상한·사용자 버튼 횟수·자동 시도 횟수·중복 실행 방지·실패 기록용.
    본문은 남기지 않는다. 화분을 지워도 기록은 남겨(화분 칸만 비움) 그날 한도가 다시 늘지 않게 한다. 30일 뒤 지운다."""

    SCHEDULE, MANUAL, WEB = "schedule", "manual", "web"
    TRIGGERS = [(SCHEDULE, "매일 자동"), (MANUAL, "관리 명령"), (WEB, "화면 버튼")]

    plant = models.ForeignKey(
        "plants.Plant", on_delete=models.SET_NULL, null=True, blank=True, related_name="plant_diary_runs", verbose_name="화분"
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="plant_diary_runs", verbose_name="누른 사람"
    )
    date = models.DateField("날짜")
    trigger = models.CharField("실행 방법", max_length=10, choices=TRIGGERS)
    llm_calls = models.PositiveSmallIntegerField("LLM 호출 수", default=0)
    ok = models.BooleanField("성공", default=False)
    error_kind = models.CharField("실패 종류", max_length=30, blank=True)
    started_at = models.DateTimeField("시작", default=timezone.now)
    finished_at = models.DateTimeField("끝", null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["date", "plant"], name="plant_diary_run_date_plant")]
        verbose_name = verbose_name_plural = "식물 일기 생성 기록"

    def __str__(self):
        return f"{self.plant_id} {self.date} {self.trigger}"
