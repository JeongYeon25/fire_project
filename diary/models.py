from django.conf import settings
from django.db import models
from django.utils import timezone


class DiaryEntry(models.Model):
    """나만 보는 식물 일기. is_auto면 서비스가 남긴 자동 기록.

    source="talk"는 예전 대화 일기(더 만들지 않음). '식물이 쓴 일기'(companion.PlantDiary)로 복사됐고, 내 다이어리 목록에는
    보이지 않는다(행은 남김, 정리는 따로 승인한 뒤). 직접 쓴 일기(source="")는 diary_date를 쓰지 않는다.
    """

    SOURCE_TALK = "talk"
    SOURCE_CHOICES = [("", "직접 씀"), (SOURCE_TALK, "식물과 대화")]

    # 계정을 지우면 그 사람의 다이어리도 함께 지워진다.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="diary_entries", verbose_name="주인")
    plant = models.ForeignKey("plants.Plant", on_delete=models.SET_NULL, null=True, blank=True, related_name="diary_entries")
    content = models.TextField("내용", max_length=1000)
    is_auto = models.BooleanField("자동 기록", default=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    source = models.CharField("만든 방법", max_length=10, choices=SOURCE_CHOICES, blank=True, default="")
    diary_date = models.DateField("일기 날짜", null=True, blank=True)  # 대화 일기의 서울 날짜

    class Meta:
        ordering = ["-created_at"]
        verbose_name = verbose_name_plural = "다이어리"
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "plant", "diary_date"], condition=models.Q(source="talk"), name="unique_talk_diary_per_day"
            )
        ]

    @property
    def is_talk(self):
        return self.source == self.SOURCE_TALK


class TalkDiaryUsage(models.Model):
    """대화 일기 하루(서울 날짜) 만들기 횟수. 버튼 한 번 = 1회(실패도 셈). 일기를 지워도 줄지 않는다."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="talk_diary_usage", verbose_name="주인")
    date = models.DateField("날짜")
    count = models.PositiveIntegerField("횟수", default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "date"], name="unique_talk_diary_usage_owner_date")]
        verbose_name = verbose_name_plural = "대화 일기 횟수"

    def __str__(self):
        return f"{self.owner} {self.date} {self.count}회"


class TalkDiaryRun(models.Model):
    """(예전 기록, 더 쓰지 않음) 대화 일기 자동 생성 시도 기록. 대화 일기가 '식물이 쓴 일기'로 합쳐져 지금은 companion.PlantDiaryRun을 쓴다.
    정리 단계(따로 승인)에서 표와 함께 지운다. 화분·날짜마다 한 줄.
    같은 날 다시 시도하지 않게(실패도 TALK_DIARY_AUTO_MAX_ATTEMPTS번까지) 하고, 전체 하루 한도에 자동 시도 수(attempts)를 더한다.
    사용자 수동 버튼 한도(TalkDiaryUsage)와는 따로 센다. 30일 지나면 지운다."""

    plant = models.ForeignKey("plants.Plant", on_delete=models.CASCADE, related_name="talk_diary_runs", verbose_name="화분")
    date = models.DateField("날짜")
    attempts = models.PositiveIntegerField("시도 수", default=0)
    ok = models.BooleanField("성공", default=False)
    error_kind = models.CharField("실패 종류", max_length=30, blank=True)
    updated_at = models.DateTimeField("마지막 시도", auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["plant", "date"], name="unique_talk_diary_run_plant_date")]
        verbose_name = verbose_name_plural = "대화 일기 자동 생성 기록"

    def __str__(self):
        return f"{self.plant_id} {self.date} {self.attempts}회"
