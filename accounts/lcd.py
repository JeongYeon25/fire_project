"""LCD 모드 — 라즈베리파이에 붙은 800x480 LCD에서 같은 화면을 작은 배치로 보여 준다.

기능·데이터는 웹과 완전히 같고, 배치(CSS)만 바뀐다.
  켜기: 아무 화면 주소 뒤에 ?lcd=1  (예: /home/?lcd=1)  → 이 브라우저는 계속 LCD 모드
  끄기: ?lcd=0
값은 세션에 저장하므로 브라우저(쿠키)마다 따로다. PC·휴대폰은 영향을 받지 않는다.
"""

SESSION_KEY = "lcd_mode"


class LcdModeMiddleware:
    """?lcd=1 / ?lcd=0 을 세션에 기억하고 request.lcd_mode 를 붙인다. SessionMiddleware 뒤에 둔다."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        flag = request.GET.get("lcd")
        if flag in ("0", "1"):
            request.session[SESSION_KEY] = flag == "1"
        request.lcd_mode = bool(request.session.get(SESSION_KEY, False))
        return self.get_response(request)


def lcd_mode(request):
    """템플릿에서 {% if lcd_mode %} 로 쓴다."""
    return {"lcd_mode": getattr(request, "lcd_mode", False)}
