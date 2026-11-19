from django.contrib import admin

from .models import DeviceDiary, DeviceVisit, DiaryRun


class ReadOnlyAdmin(admin.ModelAdmin):
    """기기가 보낸 값·서버가 만든 기록이라 관리자 화면에서는 보기만 한다."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(DeviceVisit)
class DeviceVisitAdmin(ReadOnlyAdmin):
    list_display = ["device", "time", "received_at"]
    list_filter = ["device"]
    date_hierarchy = "time"


@admin.register(DeviceDiary)
class DeviceDiaryAdmin(ReadOnlyAdmin):
    list_display = ["device", "date", "plant", "model", "created_at"]
    list_filter = ["device"]


@admin.register(DiaryRun)
class DiaryRunAdmin(ReadOnlyAdmin):
    list_display = ["device", "date", "attempt", "trigger", "llm_calls", "ok", "error_kind", "started_at", "finished_at"]
    list_filter = ["device", "ok", "trigger"]
