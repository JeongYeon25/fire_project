from django.urls import path

from . import api

app_name = "companion"

urlpatterns = [
    # Pi는 슬래시 없이 보낸다. APPEND_SLASH 리다이렉트(POST 본문 손실)를 피하려고 둘 다 연결한다.
    path("api/visits", api.receive_visits, name="visits"),
    path("api/visits/", api.receive_visits),
    path("api/diary/latest", api.latest_diary, name="diary_latest"),
    path("api/diary/latest/", api.latest_diary),
]
