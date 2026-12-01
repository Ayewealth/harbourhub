from django.conf import settings
from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from .models import NotificationPreference

UNSALT = "hh-unsubscribe-v1"


def make_unsubscribe_token(user):
    return signing.dumps(
        {
            "user_id": user.id,
            "category": NotificationPreference.Category.MARKETING,
            "issued_at": int(timezone.now().timestamp()),
        },
        salt=UNSALT,
    )


def read_unsubscribe_token(token):
    data = signing.loads(token, salt=UNSALT, max_age=60 * 60 * 24 * 365)
    if data.get("category") != NotificationPreference.Category.MARKETING:
        raise signing.BadSignature("Invalid category")
    return data


def _allows_email(user, event_key):
    from .services import category_for

    category = category_for(event_key)
    if category == NotificationPreference.Category.TRANSACTIONAL:
        return True  # transactional in-app and email are always on

    pref = NotificationPreference.objects.filter(
        user=user, category=category
    ).first()
    return pref is None or pref.email


def _is_marketing(event_key):
    from .services import category_for

    return category_for(event_key) == NotificationPreference.Category.MARKETING


def send_pref_email(
    user, subject, text_body, html_body=None,
    event_key="marketing_email", security=False
):
    """Send email only when NotificationPreference allows it."""
    if not security and not _allows_email(user, event_key):
        return False

    body = text_body
    headers = {}
    if not security:
        # The unsubscribe route lives on the backend, so build it from the API
        # base URL rather than SITE_URL (which may be the frontend domain).
        url = f"{settings.API_BASE_URL.rstrip('/')}/notifications/unsubscribe/?token={make_unsubscribe_token(user)}"
        if _is_marketing(event_key):
            headers["List-Unsubscribe"] = f"<{url}>"
        body = f"{text_body}\n\nUnsubscribe: {url}"
        if html_body:
            html_body = (
                f"{html_body}"
                f'<p><a href="{url}">Unsubscribe</a></p>'
            )

    message = EmailMultiAlternatives(
        subject=subject,
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
        headers=headers or None,
    )
    if html_body:
        message.attach_alternative(html_body, "text/html")
    message.send(fail_silently=False)
    return True
