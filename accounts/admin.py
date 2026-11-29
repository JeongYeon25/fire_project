from django.contrib import admin

from .models import Profile

# 계정(User)을 지울 때 쓰는 관리자 화면. 여기서는 그 계정의 프로필이 함께 지워지는 것을 허용한다.
USER_DELETE_URLS = {"auth_user_delete", "auth_user_changelist"}


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    """프로필은 보기·수정만. 프로필만 지우면 그 계정이 온보딩부터 다시 하게 되므로 관리자 화면에서 지울 수 없다.

    - 목록의 '선택한 항목 삭제' 액션은 삭제 권한이 없으면 Django가 자동으로 뺀다.
    - 개별 삭제 화면(/admin/accounts/profile/<id>/delete/)은 권한이 없어 403.
    - 계정(User) 삭제는 지금처럼 되고, 그때 프로필도 함께 지워진다(CASCADE).
    """

    list_display = ["user", "crop", "onboarding_step", "condition_changed_at", "intro_seen_at"]

    def has_delete_permission(self, request, obj=None):
        match = getattr(request, "resolver_match", None)
        if match is not None and match.url_name in USER_DELETE_URLS:
            return super().has_delete_permission(request, obj)
        return False


# ── 계정(User) 삭제 때 사진 파일도 지운다 ──
# 계정을 지우면 화분·사진 행은 CASCADE로 지워지지만 파일은 디스크에 남는다. 지울 계정의 사진 파일 이름을 먼저 모아 두고,
# DB 삭제가 확정된 뒤(on_commit) 지운다(되돌려지면 파일도 남는다). 빈 자리 폴더와 사용자 폴더도 정리한다.
from django.contrib.auth import get_user_model  # noqa: E402
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin  # noqa: E402

from plants.removal import delete_owner_photo_files_on_commit  # noqa: E402

User = get_user_model()


class UserAdmin(BaseUserAdmin):
    def delete_model(self, request, obj):
        delete_owner_photo_files_on_commit([obj.pk])
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        delete_owner_photo_files_on_commit(list(queryset.values_list("pk", flat=True)))
        super().delete_queryset(request, queryset)


if admin.site.is_registered(User):
    admin.site.unregister(User)
admin.site.register(User, UserAdmin)
