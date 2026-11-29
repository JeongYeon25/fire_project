from django import forms
from django.conf import settings
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.decorators import app_view
from advisor import llm
from companion.models import DeviceDiary
from companion.services import diary_plant_for
from plants.models import SensorDevice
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

    entries = DiaryEntry.objects.filter(owner=request.user).select_related("plant")
    if slot:
        entries = entries.filter(plant__slot=slot)
    # 기기(LCD)용으로 서버가 쓴 식물 일기. 읽기 전용이고 내 다이어리 목록·개수와는 따로 보여 준다.
    plant_diaries = DeviceDiary.objects.filter(device__owner=request.user).select_related("plant")
    if slot:
        plant_diaries = plant_diaries.filter(plant__slot=slot)
    # "오늘 일기 지금 만들기": 내(보관하지 않은) 기기 중 일기 쓸 화분이 있는 것만. 주소·동작은 내 기기 화면 버튼과 같다.
    diary_devices = [d for d in SensorDevice.objects.filter(owner=request.user, archived_at__isnull=True) if diary_plant_for(d)]
    context = {
        "form": form,
        "entries": entries[:60],
        "diary_devices": diary_devices,
        "diary_next": request.get_full_path() + "#plant-diary-title",
        "cooldown": settings.DIARY_COOLDOWN_MINUTES,
        "plant_diaries": plant_diaries.order_by("-date", "-created_at")[:30],
        "plants": my_plants(request.user),
        "talk_diary_on": llm.is_enabled(),
        "talk_diary_plant": my_plants(request.user).filter(slot=slot).first() if slot else None,
        "ai_company": talk_diary.provider_label(),
        "slot": slot,
        "nav": "diary",
    }
    return render(request, "diary/diary.html", context)


TALK_DIARY_MESSAGES = {
    talk_diary.NO_TALK: ("info", "오늘 나눈 대화가 없어요. 홈의 식물과 대화에서 먼저 이야기해 보세요."),
    talk_diary.DISABLED: ("info", "대화 일기는 준비 중이에요."),
    talk_diary.LIMIT: ("error", "오늘 대화 일기는 여기까지 쓸 수 있어요. 내일 다시 써 주세요."),
    talk_diary.GLOBAL_LIMIT: ("error", "오늘은 대화 일기 요청이 많아 여기까지 받을게요. 내일 다시 써 주세요."),
    talk_diary.FAILED: ("error", "일기를 쓰지 못했어요. 잠시 후 다시 눌러 주세요. 전에 쓴 일기는 그대로 있어요."),
}
TALK_DIARY_QUOTA = ("error", "대화 일기의 이번 사용량이 모두 찼어요. 관리자에게 알려 주세요. 전에 쓴 일기는 그대로 있어요.")


@app_view
@require_POST
def talk_diary_make(request):
    """오늘 식물과 나눈 대화로 일기 쓰기(식물 말투). 내 화분만(다른 사람 화분은 404). 끝나면 그 화분의 다이어리로."""
    pk = request.POST.get("plant", "")
    plant = get_object_or_404(my_plants(request.user).select_related("crop"), pk=pk if pk.isdigit() else 0)
    result = talk_diary.write_talk_diary(request.user, plant)
    if result.status == talk_diary.MADE:
        messages.success(request, "오늘 대화로 쓴 일기를 바꿨어요." if result.replaced else "오늘 대화로 일기를 썼어요.")
    else:
        if result.status == talk_diary.FAILED and result.error == "quota":
            level, text = TALK_DIARY_QUOTA
        else:
            level, text = TALK_DIARY_MESSAGES.get(result.status, TALK_DIARY_MESSAGES[talk_diary.FAILED])
        getattr(messages, level)(request, text)
    return redirect(reverse("diary:index") + f"?plant={plant.slot}")
