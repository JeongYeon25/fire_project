from django.urls import path

from . import views

app_name = "diary"

urlpatterns = [
    path("diary/", views.diary, name="index"),
    path("diary/talk/", views.talk_diary_make, name="talk"),
]
