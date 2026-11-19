from django.contrib import admin
from django.urls import include, path

from plants.views import root

urlpatterns = [
    path("", root, name="root"),
    path("admin/", admin.site.urls),
    path("", include("accounts.urls")),
    path("", include("plants.urls")),
    path("", include("diary.urls")),
    path("", include("alerts.urls")),
    path("", include("advisor.urls")),
    path("", include("companion.urls")),
]

# 사진(media)은 공개 주소로 내보내지 않고 plants:photo_file(화분 주인만)로만 본다.
