from django import forms
from django.conf import settings
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import app_view
from advisor import llm
from companion import services as diary_service
from companion.models import PlantDiary, PlantDiaryRun
from plants.views import my_plants

from . import talk_diary
from .models import DiaryEntry


class DiaryForm(forms.ModelForm):
    class Meta:
        model = DiaryEntry
        fields = ["plant", "content"]
        widgets = {"content": forms.Textarea(attrs={"rows": 6, "maxlength": 1000, "placeholder": "오늘 식물은 어땠나요?"})}

    def __init__(self, *args, owner=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plant"].queryset = my_plants(owner)
        self.fields["plant"].required = False
        self.fields["plant"].empty_label = "화분 전체"
        self.fields["plant"].label_from_instance = lambda p: p.title
        self.fields["plant"].label = "화분"


@app_view
def diary(request):
    """나만 보는 식물 일기."""
    slot = request.GET.get("plant", "")
    if request.method == "POST":
        form = DiaryForm(request.POST, owner=request.user)
        if form.is_valid():
            entry = form.save(commit=False)
            entry.owner = request.user
            entry.save()
            messages.success(request, "다이어리에 남겼어요.")
            suffix = f"?plant={entry.plant.slot}" if entry.plant else ""
            return redirect(reverse("diary:index") + suffix)
    else:
        initial = {}
        write = request.GET.get("write", "")
        selected = my_plants(request.user).filter(pk=write).first() if write.isdigit() else None
        if selected:
            initial["plant"] = selected
        form = DiaryForm(initial=initial, owner=request.user)

    # 내 다이어리 = 사람이 직접 쓴 글만. 예전 대화 일기(source="talk")는 '식물이 쓴 일기'로 복사돼 여기서는 숨긴다(행은 남김).
    entries = DiaryEntry.objects.filter(owner=request.user, source="").select_related("plant")
    if slot:
        entries = entries.filter(plant__slot=slot)
    # 식물이 쓴 일기(화분 기준, 센서 기록 + 그날 대화). 내 화분 것만. 내 다이어리 목록·개수와는 따로 보여 준다.
    plant_diaries = PlantDiary.objects.filter(plant__owner=request.user).select_related("plant")
    if slot:
        plant_diaries = plant_diaries.filter(plant__slot=slot)
    plants = my_plants(request.user)
    context = {
        "form": form,
        "entries": entries[:60],
        "plant_diaries": plant_diaries.order_by("-date", "-created_at")[:30],
        "plants": plants,
        "plant_diary_on": llm.is_enabled(),
        "plant_diary_plant": plants.filter(slot=slot).first() if slot else None,
        "plant_diary_left": diary_service.presses_left(request.user, timezone.localdate()),
        "cooldown": settings.PLANT_DIARY_COOLDOWN_MINUTES,
        "ai_company": talk_diary.provider_label(),
        "slot": slot,
        "nav": "diary",
    }
    return render(request, "diary/diary.html", context)


PLANT_DIARY_MESSAGES = {
    diary_service.NO_MATERIAL: ("info", "오늘 센서 기록도 식물과 나눈 대화도 없어서 일기를 쓰지 않았어요. 홈의 식물과 대화에서 먼저 이야기해 보세요."),
    diary_service.DISABLED: ("info", "식물 일기는 준비 중이에요."),
    diary_service.COOLDOWN: ("info", f"같은 화분의 일기는 {settings.PLANT_DIARY_COOLDOWN_MINUTES}분에 한 번만 쓸 수 있어요. 잠시 뒤 다시 눌러 주세요."),
    diary_service.LIMIT: ("error", "오늘 식물 일기는 여기까지 쓸 수 있어요. 내일 다시 써 주세요."),
    diary_service.GLOBAL_LIMIT: ("error", "오늘은 식물 일기 요청이 많아 여기까지 받을게요. 내일 다시 써 주세요."),
    diary_service.BUSY: ("info", "일기를 쓰는 중이에요. 잠시 뒤 다시 확인해 주세요."),
    diary_service.FAILED: ("error", "일기를 쓰지 못했어요. 잠시 후 다시 눌러 주세요. 전에 쓴 일기는 그대로 있어요."),
}
PLANT_DIARY_QUOTA = ("error", "식물 일기의 이번 사용량이 모두 찼어요. 관리자에게 알려 주세요. 전에 쓴 일기는 그대로 있어요.")


def plant_diary_message(result):
    if result.status == diary_service.MADE:
        return "success", ("오늘 식물 일기를 새로 썼어요." if result.replaced else "오늘 식물 일기를 썼어요.")
    if result.status == diary_service.FAILED and result.error_kind == "quota":
        return PLANT_DIARY_QUOTA
    return PLANT_DIARY_MESSAGES.get(result.status, PLANT_DIARY_MESSAGES[diary_service.FAILED])


@app_view
@require_POST
def plant_diary_make(request):
    """오늘 식물 일기 쓰기(센서 기록 + 오늘 나눈 대화). 내 화분만(다른 사람 화분은 404). 끝나면 다이어리의 그 화분 '식물이 쓴 일기'로.
    다이어리 '식물이 쓴 일기' 칸의 "오늘 일기 쓰기"와 식물과 대화 창의 "식물 일기 쓰기"가 부른다(옛 주소 /diary/talk/도 같음)."""
    pk = request.POST.get("plant", "")
    plant = get_object_or_404(my_plants(request.user).select_related("crop", "owner"), pk=pk if pk.isdigit() else 0)
    result = diary_service.generate_plant_diary(plant, trigger=PlantDiaryRun.WEB, user=request.user)
    level, text = plant_diary_message(result)
    getattr(messages, level)(request, text)
    return redirect(reverse("diary:index") + f"?plant={plant.slot}#plant-diary")
