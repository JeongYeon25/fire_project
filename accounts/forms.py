from django import forms
from django.contrib.auth import get_user_model, password_validation

from plants.models import Crop

User = get_user_model()


class SignupForm(forms.Form):
    nickname = forms.CharField(label="닉네임", max_length=20, widget=forms.TextInput(attrs={"autocomplete": "nickname"}))
    password = forms.CharField(
        label="비밀번호", widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="8자 이상, 숫자만으로는 만들 수 없어요.",
    )
    # 알림 받는 주소. 로그인에는 쓰지 않고, 중복도 검사하지 않는다(이미 가입된 주소인지 알려 주지 않으려고).
    email = forms.EmailField(
        label="알림 받을 이메일", max_length=254, widget=forms.EmailInput(attrs={"autocomplete": "email"}),
        help_text="물이 부족하거나 센서 연결이 끊기면 이 주소로 알려 드려요. 이메일은 알림에만 사용해요.",
        error_messages={"required": "알림 받을 이메일을 입력해 주세요.", "invalid": "이메일 형식을 확인해 주세요."},
    )

    def clean_nickname(self):
        nickname = self.cleaned_data["nickname"].strip()
        if not nickname:
            raise forms.ValidationError("닉네임을 입력해 주세요.")
        if User.objects.filter(username__iexact=nickname).exists():
            raise forms.ValidationError("이미 쓰고 있는 닉네임이에요.")
        return nickname

    def clean(self):
        data = super().clean()
        password = data.get("password")
        if password and data.get("nickname"):
            try:
                password_validation.validate_password(password, User(username=data["nickname"]))
            except forms.ValidationError as e:
                self.add_error("password", e)
        return data


class EmailForm(forms.Form):
    """알림 설정 화면에서 알림 받을 이메일 입력·수정."""

    email = forms.EmailField(
        label="알림 받을 이메일", max_length=254, widget=forms.EmailInput(attrs={"autocomplete": "email"}),
        error_messages={"required": "알림 받을 이메일을 입력해 주세요.", "invalid": "이메일 형식을 확인해 주세요."},
    )


class LoginForm(forms.Form):
    nickname = forms.CharField(label="닉네임", max_length=150, widget=forms.TextInput(attrs={"autocomplete": "username"}))
    password = forms.CharField(label="비밀번호", widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}))


class CropChoiceForm(forms.Form):
    crop = forms.ModelChoiceField(
        queryset=Crop.objects.filter(is_active=True), empty_label=None, error_messages={"required": "작물을 골라 주세요."}
    )


