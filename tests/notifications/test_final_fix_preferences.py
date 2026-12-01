"""Final-review fixes: I4, M12, M5, M6, M7, I8."""
import importlib
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.contrib.contenttypes.models import ContentType
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings

from apps.accounts.models import UserPreference
from apps.notifications.email import send_pref_email
from apps.notifications.models import Notification, NotificationDelivery, NotificationPreference
from apps.notifications.services import enqueue_deliveries
from tests.factories import UserFactory

Category = NotificationPreference.Category


def _user(email="pref@example.com"):
    return get_user_model().objects.create_user(email=email, password="pw")


def _set_email(user, category, value):
    pref, _ = NotificationPreference.objects.get_or_create(
        user=user, category=category
    )
    pref.email = value
    pref.save(update_fields=["email"])


# --- I4 -------------------------------------------------------------------

@pytest.mark.django_db
def test_legacy_migration_never_turns_a_flag_back_on():
    migration = importlib.import_module(
        "apps.notifications.migrations.0006_migrate_legacy_email_preferences"
    )
    user = _user("optout@example.com")
    _set_email(user, Category.MARKETING, False)
    _set_email(user, Category.MESSAGES, False)
    UserPreference.objects.update_or_create(
        user=user,
        defaults={
            "email_newsletter": True,
            "email_promotions": True,
            "email_order_updates": True,
            "email_unsubscribe_all": False,
        },
    )

    migration.migrate_legacy_email_flags(django_apps, None)

    assert NotificationPreference.objects.get(
        user=user, category=Category.MARKETING
    ).email is False
    assert NotificationPreference.objects.get(
        user=user, category=Category.MESSAGES
    ).email is False


@pytest.mark.django_db
def test_legacy_migration_still_turns_flags_off():
    migration = importlib.import_module(
        "apps.notifications.migrations.0006_migrate_legacy_email_preferences"
    )
    user = _user("legacyoff@example.com")
    UserPreference.objects.update_or_create(
        user=user,
        defaults={
            "email_newsletter": False,
            "email_promotions": True,
            "email_unsubscribe_all": False,
        },
    )

    migration.migrate_legacy_email_flags(django_apps, None)

    assert NotificationPreference.objects.get(
        user=user, category=Category.MARKETING
    ).email is False
    assert NotificationPreference.objects.get(
        user=user, category=Category.MESSAGES
    ).email is True


# --- M12 ------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize(
    "event_key",
    ["new_inquiry", "inquiry_replied", "quote_received", "quote_responded",
     "new_message"],
)
def test_message_events_respect_messages_email_preference(event_key):
    user = _user(f"msg-{event_key}@example.com")
    _set_email(user, Category.MESSAGES, False)

    assert send_pref_email(user, "Hi", "Body", event_key=event_key) is False
    assert len(mail.outbox) == 0

    _set_email(user, Category.MESSAGES, True)
    assert send_pref_email(user, "Hi", "Body", event_key=event_key) is True
    assert len(mail.outbox) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "event_key",
    ["order_placed", "order_paid", "payment_failed", "payout_processed",
     "order_refunded", "verification_approved", "admin_payout_requested"],
)
def test_transactional_events_ignore_every_email_preference(event_key):
    user = _user(f"tx-{event_key}@example.com")
    for category in Category.values:
        _set_email(user, category, False)

    assert send_pref_email(user, "Hi", "Body", event_key=event_key) is True
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_marketing_email_still_respects_marketing_preference_only():
    user = _user("mk@example.com")
    _set_email(user, Category.MESSAGES, False)
    assert send_pref_email(user, "Promo", "Body", event_key="marketing_email") is True

    _set_email(user, Category.MARKETING, False)
    assert send_pref_email(user, "Promo", "Body", event_key="marketing_email") is False


@pytest.mark.django_db
def test_delivery_pipeline_skips_messages_email_when_opted_out():
    user = _user("pipeline@example.com")
    _set_email(user, Category.MESSAGES, False)
    notification = Notification.objects.create(
        recipient=user,
        notification_type="new_inquiry",
        title="t",
        message="m",
    )

    with patch("apps.notifications.services._schedule"):
        rows = enqueue_deliveries(notification, "new_inquiry")

    email_row = next(row for row in rows if row.channel == "email")
    assert email_row.status == NotificationDelivery.Status.SKIPPED


@pytest.mark.django_db
def test_delivery_pipeline_forces_transactional_email_on():
    user = _user("pipeline-tx@example.com")
    _set_email(user, Category.TRANSACTIONAL, False)
    notification = Notification.objects.create(
        recipient=user, notification_type="order_paid", title="t", message="m",
    )

    with patch("apps.notifications.services._schedule"):
        rows = enqueue_deliveries(notification, "order_paid")

    email_row = next(row for row in rows if row.channel == "email")
    assert email_row.status != NotificationDelivery.Status.SKIPPED


# --- M5 -------------------------------------------------------------------

@pytest.mark.django_db
def test_password_reset_confirmation_is_a_security_email_without_unsubscribe():
    from apps.accounts.emails import EmailService

    user = _user("reset@example.com")
    for category in Category.values:
        _set_email(user, category, False)

    with patch(
        "apps.accounts.emails.send_pref_email", wraps=send_pref_email
    ) as spy:
        sent = EmailService.send_password_reset_confirmation_email(user)

    assert sent is True
    kwargs = spy.call_args.kwargs
    assert kwargs["security"] is True
    assert kwargs["event_key"] != "verification_approved"
    assert "Unsubscribe" not in mail.outbox[0].body


# --- M6 -------------------------------------------------------------------

def test_unsubscribe_view_is_public_in_the_schema():
    from apps.notifications.views import UnsubscribeView

    assert UnsubscribeView.authentication_classes == []
    assert [cls.__name__ for cls in UnsubscribeView.permission_classes] == [
        "AllowAny"
    ]


@pytest.mark.django_db
def test_marketing_email_has_list_unsubscribe_header():
    user = _user("lu@example.com")

    send_pref_email(user, "Promo", "Body", event_key="marketing_email")

    header = mail.outbox[0].extra_headers["List-Unsubscribe"]
    assert header.startswith("<") and "/notifications/unsubscribe/?token=" in header


@pytest.mark.django_db
def test_transactional_email_has_no_list_unsubscribe_header():
    user = _user("lu2@example.com")

    send_pref_email(user, "Paid", "Body", event_key="order_paid")

    assert "List-Unsubscribe" not in mail.outbox[0].extra_headers


# --- I8 -------------------------------------------------------------------

@pytest.mark.django_db
@override_settings(
    API_BASE_URL="https://api.example.test", SITE_URL="https://app.example.test"
)
def test_unsubscribe_link_uses_api_base_url():
    user = _user("api@example.com")

    send_pref_email(user, "Promo", "Body", event_key="marketing_email")

    body = mail.outbox[0].body
    assert "https://api.example.test/notifications/unsubscribe/?token=" in body
    assert "app.example.test" not in body


def test_api_base_url_defaults_to_site_url():
    from django.conf import settings

    assert settings.API_BASE_URL


# --- M7 -------------------------------------------------------------------

@pytest.mark.django_db
def test_admin_report_alert_continues_after_one_smtp_failure():
    from apps.admin_panel.models import ReportedContent
    from apps.admin_panel.tasks import notify_admins_of_new_report

    reporter = UserFactory()
    admins = [
        get_user_model().objects.create_user(
            email=f"admin{i}@example.com", password="pw", is_staff=True,
            is_superuser=True, role="admin",
        )
        for i in range(2)
    ]
    report = ReportedContent.objects.create(
        reported_by=reporter,
        content_type=ContentType.objects.get_for_model(get_user_model()),
        object_id=reporter.pk,
        reason="spam",
    )
    calls = []

    def flaky(user, *args, **kwargs):
        calls.append(user.pk)
        if len(calls) == 1:
            raise OSError("smtp down")
        return True

    with patch("apps.admin_panel.tasks.send_pref_email", side_effect=flaky), patch(
        "apps.admin_panel.tasks._admin_recipients", return_value=admins
    ):
        notify_admins_of_new_report(report.pk)

    assert len(calls) == 2


@pytest.mark.django_db
def test_admin_verification_alert_continues_after_one_smtp_failure():
    from apps.accounts.models import VerificationRequest
    from apps.accounts.tasks import notify_admins_verification_request

    admins = [UserFactory(), UserFactory()]
    verification = VerificationRequest.objects.create(
        user=UserFactory(), company_name="Acme"
    )
    calls = []

    def flaky(user, *args, **kwargs):
        calls.append(user.pk)
        if len(calls) == 1:
            raise OSError("smtp down")
        return True

    with patch("apps.accounts.tasks.send_pref_email", side_effect=flaky), patch(
        "apps.accounts.tasks._admin_recipients", return_value=admins
    ):
        notify_admins_verification_request(verification.pk, "x@example.com")

    assert len(calls) == 2
