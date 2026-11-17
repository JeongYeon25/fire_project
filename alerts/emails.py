"""알림 메일.

- 새로 만든 알림(물 부족·빛 부족·센서 연결 점검)을 화분 주인의 User.email로 보낸다.
  하루 요약(summary)은 아직 만들지 않아서 보내지 않는다.
- 받을 사람·제목·본문은 부르는 쪽(요청 처리 중)에서 만들고, SMTP 전송만 백그라운드 스레드에서 한다(DB를 쓰지 않음).
  센서 수신 API는 DB 저장이 끝난 뒤에 부르고, 메일이 늦거나 실패해도 응답에 영향을 주지 않는다.
- 실패는 삼키고 로그에는 알림 번호·종류·예외 이름만 남긴다(주소·본문·예외 메시지는 남기지 않음 — SMTP 오류 문장에 주소가 들어갈 수 있다).
"""

import logging
import threading
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMessage, get_connection
from django.urls import reverse
from django.utils import timezone

from plants.text import josa

logger = logging.getLogger("alerts.email")

SUBJECT_PREFIX = "[심어스]"
SUBJECT_TAILS = {
    "water": "목이 말라요",
    "light": "햇빛이 부족해요",
    "sensor": "센서 연결을 확인해 주세요",
}
OFF_NOTE = "알림 설정에서 끌 수 있어요"


@dataclass(frozen=True)
class Outgoing:
    """보낼 메일 한 통. ref는 로그용(알림 번호 등, 개인 정보 없음)."""

    to: str
    subject: str
    body: str
    ref: str


def site_links():
    """PUBLIC_BASE_URL이 있으면 홈·알림 설정 주소. 없으면 None."""
    base = settings.PUBLIC_BASE_URL
    if not base:
        return None
    return base + reverse("plants:home"), base + reverse("alerts:settings")


def footer():
    links = site_links()
    if links is None:
        return f"{OFF_NOTE}."
    home, alerts = links
    return f"내 화분 보기: {home}\n{OFF_NOTE}: {alerts}"


def alert_subject(alert):
    return f"{SUBJECT_PREFIX} {josa(alert.plant.title, '이', '가')} {SUBJECT_TAILS[alert.kind]}"


def alert_body(alert):
    return f"{alert.message}\n\n{footer()}"


def outgoing_for(alert):
    """이 알림을 메일로 보낼 수 있으면 Outgoing, 아니면 None."""
    if alert.kind not in SUBJECT_TAILS or alert.is_demo:
        return None
    to = (alert.plant.owner.email or "").strip()
    if not to:
        return None
    return Outgoing(to=to, subject=alert_subject(alert), body=alert_body(alert), ref=f"alert={alert.pk} kind={alert.kind}")


def deliver(items):
    """실제 전송. 예외를 밖으로 내보내지 않는다. 보낸 개수를 돌려준다."""
    sent = 0
    try:
        connection = get_connection()
    except Exception as e:  # noqa: BLE001 — 설정 오류도 수신 API를 막으면 안 된다
        logger.warning("알림 메일 연결 준비 실패: %s", type(e).__name__)
        return 0
    try:
        for item in items:
            try:
                message = EmailMessage(item.subject, item.body, settings.DEFAULT_FROM_EMAIL, [item.to], connection=connection)
                sent += message.send()
            except Exception as e:  # noqa: BLE001
                logger.warning("알림 메일 발송 실패: %s %s", item.ref, type(e).__name__)
    finally:
        try:
            connection.close()
        except Exception:  # noqa: BLE001
            pass
    return sent


def dispatch(items, background=None):
    """background가 None이면 settings.ALERT_EMAIL_ASYNC를 따른다."""
    if not items:
        return
    if background is None:
        background = settings.ALERT_EMAIL_ASYNC
    if background:
        threading.Thread(target=deliver, args=(list(items),), name="alert-email", daemon=True).start()
    else:
        deliver(items)


def send_alert_emails(alerts, background=None):
    """새로 만든 AlertLog 목록을 주인에게 메일로 보낸다. 어떤 경우에도 예외를 내보내지 않는다.

    관리 명령처럼 곧 끝나는 프로세스에서는 background=False로 불러야 한다(데몬 스레드는 프로세스와 함께 끝난다).
    """
    try:
        items = []
        for alert in alerts:
            try:
                item = outgoing_for(alert)
            except Exception as e:  # noqa: BLE001
                logger.warning("알림 메일 준비 실패: alert=%s %s", getattr(alert, "pk", None), type(e).__name__)
                continue
            if item is not None:
                items.append(item)
        dispatch(items, background)
    except Exception as e:  # noqa: BLE001
        logger.warning("알림 메일 처리 실패: %s", type(e).__name__)


# 테스트 메일 (알림 설정 화면, 주소 오타 확인용) ---------------------------------------------

TEST_SUBJECT = f"{SUBJECT_PREFIX} 테스트 메일이에요"


def test_body():
    return (
        "알림 메일이 이 주소로 잘 도착했어요.\n"
        "흙이 마르거나 햇빛이 부족하거나 센서 연결이 끊기면 이 주소로 알려 드려요.\n\n"
        f"{footer()}"
    )


def _test_keys(user, today):
    return f"alerts:test-email:last:{user.pk}", f"alerts:test-email:count:{user.pk}:{today.isoformat()}"


def test_email_block_reason(user, now=None):
    """보낼 수 없으면 이유 문구, 보낼 수 있으면 None."""
    now = now or timezone.now()
    last_key, count_key = _test_keys(user, timezone.localdate(now))
    if cache.get(count_key, 0) >= settings.TEST_EMAIL_DAILY_LIMIT:
        return f"테스트 메일은 하루 {settings.TEST_EMAIL_DAILY_LIMIT}통까지 보낼 수 있어요. 내일 다시 시도해 주세요."
    last = cache.get(last_key)
    if last is not None and now - last < timedelta(seconds=settings.TEST_EMAIL_MIN_INTERVAL_SECONDS):
        return "테스트 메일은 1분에 한 번 보낼 수 있어요. 잠시 뒤에 다시 시도해 주세요."
    return None


def send_test_email(user, now=None):
    """바로(요청 안에서) 보낸다. 보냈으면 True. 실패해도 횟수에는 센다."""
    now = now or timezone.now()
    last_key, count_key = _test_keys(user, timezone.localdate(now))
    cache.set(last_key, now, settings.TEST_EMAIL_MIN_INTERVAL_SECONDS)
    try:
        cache.incr(count_key)
    except ValueError:
        cache.set(count_key, 1, 60 * 60 * 25)
    item = Outgoing(to=user.email, subject=TEST_SUBJECT, body=test_body(), ref=f"test user={user.pk}")
    return deliver([item]) == 1
