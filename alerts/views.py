import json

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from accounts.decorators import app_view
from accounts.forms import EmailForm
from plants.views import my_alerts, my_plants, plant_rows, waiting_summary

from .emails import send_test_email, test_email_block_reason
from .models import UserSetting

# 홈의 이메일 안내에서 "나중에"를 누르면 이 세션 동안 홈에서만 숨긴다(알림·설정 화면에서는 계속 보임).
EMAIL_PROMPT_LATER = "email_prompt_later"

TOGGLES = [
    ("notify_water", "물 부족", "흙 촉촉함이 물주기 기준 아래로 내려가면 알려요"),
    ("notify_light", "빛 부족", "낮(09~18시) 햇빛이 기준보다 약하면 저녁 6시 이후 한 번 알려요"),
    ("notify_sensor", "센서 연결 점검", "24시간 넘게 센서 값이 들어오지 않으면 알려요"),
    ("notify_summary", "하루 한 번 요약", "매일 아침 화분 상태를 모아서 보내요"),
]


@app_view
def settings_page(request, email_form=None):
    setting, _ = UserSetting.objects.get_or_create(user=request.user)
    slot = request.GET.get("plant", "")
    context = {
        "alerts": my_alerts(request.user, slot=slot or None, limit=80),
        "plants": my_plants(request.user),
        "slot": slot,
        "setting": setting,
        "toggles": [{"name": n, "label": l, "help": h, "on": getattr(setting, n)} for n, l, h in TOGGLES],
        "email_form": email_form or EmailForm(initial={"email": request.user.email}),
        "has_email": bool(request.user.email),
        # 알림이 없을 때 '센서 연결하기' 안내를 띄울 화분(연결 전·끊김)
        "first_waiting": waiting_summary(plant_rows(request.user))["first_waiting"],
        "nav": "alerts",
    }
    return render(request, "alerts/settings.html", context)


@app_view
@require_POST
def save_setting(request):
    """토글을 바꿀 때마다 저장한다. JSON {field, value}. 알림 받을 곳은 이메일 하나라 고르지 않는다."""
    setting, _ = UserSetting.objects.get_or_create(user=request.user)
    try:
        data = json.loads(request.body.decode("utf-8"))
        field, value = data["field"], data["value"]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "잘못된 요청이에요."}, status=400)
    if field in {n for n, _, _ in TOGGLES}:
        setattr(setting, field, bool(value))
    else:
        return JsonResponse({"error": "바꿀 수 없는 항목이에요."}, status=400)
    setting.save()
    return JsonResponse({"field": field, "value": getattr(setting, field)})


@app_view
@require_POST
def save_email(request):
    """알림 받을 이메일 저장(내 계정만)."""
    form = EmailForm(request.POST)
    if not form.is_valid():
        return settings_page(request, email_form=form)
    request.user.email = form.cleaned_data["email"]
    request.user.save(update_fields=["email"])
    messages.success(request, "알림 받을 이메일을 저장했어요.")
    return redirect("alerts:settings")


@app_view
@require_POST
def test_email(request):
    """주소 오타 확인용 테스트 메일. 1분에 한 번, 하루 5통."""
    if not request.user.email:
        messages.error(request, "알림 받을 이메일을 먼저 저장해 주세요.")
        return redirect("alerts:settings")
    if not settings.EMAIL_HOST:
        # 메일 서버 설정이 없으면 터미널 출력(console)만 되므로 보냈다고 하지 않는다. 횟수에도 세지 않는다.
        messages.error(request, "메일 발송이 아직 설정되지 않았어요.")
        return redirect("alerts:settings")
    reason = test_email_block_reason(request.user)
    if reason:
        messages.error(request, reason)
    elif send_test_email(request.user):
        messages.success(request, "테스트 메일을 보냈어요. 메일함(스팸함 포함)을 확인해 주세요.")
    else:
        messages.error(request, "메일을 보내지 못했어요. 주소를 확인하거나 잠시 뒤에 다시 시도해 주세요.")
    return redirect("alerts:settings")


@app_view
@require_POST
def email_prompt_later(request):
    """홈의 이메일 안내 '나중에': 이 세션 동안 홈에서 숨긴다."""
    request.session[EMAIL_PROMPT_LATER] = True
    return redirect("plants:home")
