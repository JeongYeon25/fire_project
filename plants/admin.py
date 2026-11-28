from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.forms.models import BaseInlineFormSet
from django.utils import timezone

from alerts.services import release_unlinked_sensor_alerts

from .devices import ArchivedDeviceError, rebuild_device, record_link_change
from .models import ChannelPeriod, Crop, SoilCalibration, DeviceChannel, DeviceReading, Plant, PlantPhoto, SensorDevice, SensorReading, TodoCheck
from .removal import delete_photo_rows as _delete_photo_rows


@admin.register(Crop)
class CropAdmin(admin.ModelAdmin):
    list_display = ["name", "difficulty", "water_threshold", "light_threshold", "moisture_min", "moisture_max", "temp_min", "temp_max"]


@admin.register(Plant)
class PlantAdmin(admin.ModelAdmin):
    list_display = ["__str__", "owner", "slot", "name", "crop", "condition", "is_demo"]
    list_filter = ["owner", "is_demo"]
    readonly_fields = ["api_key"]


@admin.register(SensorReading)
class SensorReadingAdmin(admin.ModelAdmin):
    list_display = ["plant", "measured_at", "moisture", "light", "temp", "humidity", "device_reading"]
    list_filter = ["plant__owner", "plant__slot"]
    date_hierarchy = "measured_at"
    raw_id_fields = ["device_reading"]


class DeviceChannelFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        seen = {}
        for form in self.forms:
            if not hasattr(form, "cleaned_data") or form.cleaned_data.get("DELETE"):
                continue
            plant = form.cleaned_data.get("plant")
            if plant is None:
                continue
            if plant.pk in seen:
                raise ValidationError(f"{plant}이(가) soil{seen[plant.pk]}와 soil{form.cleaned_data['channel']}에 함께 연결돼 있어요.")
            seen[plant.pk] = form.cleaned_data["channel"]


class DeviceChannelInline(admin.TabularInline):
    model = DeviceChannel
    formset = DeviceChannelFormSet
    extra = 0
    max_num = 4
    raw_id_fields = ["plant"]


@admin.register(SensorDevice)
class SensorDeviceAdmin(admin.ModelAdmin):
    """키 원문은 DB에 없어서 여기에도 나오지 않는다. 해시·앞 6글자는 읽기만. 키 발급·재발급은 내 기기 화면이나 setup_device.
    완전 삭제(원시값·계산한 화분 값까지 함께 지워짐)는 여기서만 한다."""

    list_display = ["device_id", "name", "owner", "last_seen", "reading_count", "key_status", "archived_at"]
    list_filter = ["owner"]
    fields = ["device_id", "name", "owner", "key_status", "key_hash", "key_prefix", "key_issued_at", "last_seen", "archived_at", "reading_count", "created_at"]
    readonly_fields = ["key_status", "key_hash", "key_prefix", "key_issued_at", "last_seen", "archived_at", "reading_count", "created_at"]
    inlines = [DeviceChannelInline]

    @admin.display(description="원시값 행 수")
    def reading_count(self, obj):
        return obj.readings.count() if obj.pk else 0

    @admin.display(description="기기 키")
    def key_status(self, obj):
        if obj.is_archived:
            return "보관함(키 무효)"
        return f"발급됨({obj.key_prefix}…)" if obj.has_key else "없음 — 내 기기 화면에서 발급"

    def save_model(self, request, obj, form, change):
        # 바뀌기 전 연결(save_related에서 연결 기록을 남길 때 쓴다)
        self._links_before = dict(DeviceChannel.objects.filter(device=obj).values_list("channel", "plant_id")) if obj.pk else {}
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if any(fs.has_changed() for fs in formsets):
            device = form.instance
            before = getattr(self, "_links_before", {})
            after = dict(DeviceChannel.objects.filter(device=device).values_list("channel", "plant_id"))
            now = timezone.now()
            for channel, _ in DeviceChannel.CHANNELS:
                if before.get(channel) != after.get(channel):
                    record_link_change(device, channel, before.get(channel), now)
            try:
                made = rebuild_device(form.instance)
            except ArchivedDeviceError as exc:
                self.message_user(request, str(exc), messages.WARNING)
                return
            release_unlinked_sensor_alerts(form.instance.owner)
            self.message_user(request, f"채널 연결이 바뀌어 화분 측정값을 다시 계산했어요({made}행).", messages.INFO)


@admin.register(ChannelPeriod)
class ChannelPeriodAdmin(admin.ModelAdmin):
    """채널 연결 기록. 지난 구간의 화분이 바뀌면 rebuild_device_readings로 다시 계산해야 해서 읽기만 한다."""

    list_display = ["device", "channel", "plant", "starts_at", "ends_at"]
    list_filter = ["device"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(SoilCalibration)
class SoilCalibrationAdmin(admin.ModelAdmin):
    """기간별 토양수분 환산식. 바꾸면 그 시각 이후 값을 다시 계산해야 해서 set_soil_calibration 명령으로만 넣고 지운다."""

    list_display = ["device", "channel", "since", "air", "water", "note"]
    list_filter = ["device"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DeviceReading)
class DeviceReadingAdmin(admin.ModelAdmin):
    list_display = ["device", "time", "soil1", "soil2", "soil3", "soil4", "light", "temp", "hum", "n_samples", "note"]
    list_filter = ["device", "note"]
    date_hierarchy = "time"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PlantPhoto)
class PlantPhotoAdmin(admin.ModelAdmin):
    list_display = ["plant", "taken_at", "source", "has_animation"]
    list_filter = ["plant__owner", "plant__slot", "source"]

    @admin.display(boolean=True, description="하루 GIF")
    def has_animation(self, obj):
        return bool(obj.animation)

    def delete_model(self, request, obj):
        """관리자에서 지워도 파일(대표 사진·하루 GIF)을 함께 지운다(확정된 뒤)."""
        _delete_photo_rows([obj])

    def delete_queryset(self, request, queryset):
        _delete_photo_rows(list(queryset))


admin.site.register(TodoCheck)
