from django.urls import path

from . import views

app_name = "alerts"

urlpatterns = [
    path("alerts/", views.settings_page, name="settings"),
    path("api/settings/", views.save_setting, name="save_setting"),
    path("alerts/email/", views.save_email, name="save_email"),
    path("alerts/test-email/", views.test_email, name="test_email"),
    path("alerts/email/later/", views.email_prompt_later, name="email_prompt_later"),
]
