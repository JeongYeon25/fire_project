from django.urls import path

from . import views

app_name = "advisor"

urlpatterns = [
    path("plants/<int:pk>/chat/", views.chat_ask, name="ask"),
    path("plants/<int:pk>/chat/history/", views.chat_history, name="history"),
    path("plants/<int:pk>/chat/clear/", views.chat_clear, name="clear"),
    path("plants/<int:pk>/talk/", views.talk_ask, name="talk_ask"),
    path("plants/<int:pk>/talk/history/", views.talk_history, name="talk_history"),
    path("plants/<int:pk>/talk/clear/", views.talk_clear, name="talk_clear"),
]
