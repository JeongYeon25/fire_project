from django.urls import path

from . import views

app_name = "diary"

urlpatterns = [
    path("diary/", views.diary, name="index"),
    path("diary/plant-diary/", views.plant_diary_make, name="plant_diary"),
    path("diary/talk/", views.plant_diary_make, name="talk"),  # 옛 주소(열려 있던 화면의 버튼용)
]
