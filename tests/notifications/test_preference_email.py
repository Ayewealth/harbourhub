import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.urls import reverse

from apps.notifications.email import make_unsubscribe_token, send_pref_email
from apps.notifications.models import NotificationPreference


@pytest.mark.django_db
def test_marketing_email_skipped_when_opted_out():
    user = get_user_model().objects.create_user(
        email="nopromo@example.com", password="pw"
    )
    pref = NotificationPreference.objects.get(
        user=user, category=NotificationPreference.Category.MARKETING
    )
    pref.email = False
    pref.save(update_fields=["email"])

    assert send_pref_email(
        user, "Promo", "Buy nothing", event_key="marketing_email"
    ) is False
    assert len(mail.outbox) == 0


@pytest.mark.django_db
def test_unsubscribe_link_sets_marketing_email_false():
    user = get_user_model().objects.create_user(
        email="unsub@example.com", password="pw"
    )
    token = make_unsubscribe_token(user)
    client = Client()

    response = client.get(reverse("notification-unsubscribe"), {"token": token})

    assert response.status_code == 200
    pref = NotificationPreference.objects.get(
        user=user, category=NotificationPreference.Category.MARKETING
    )
    assert pref.email is False
    assert b"unsubscribed" in response.content.lower()


@pytest.mark.django_db
def test_transactional_email_is_forced_on():
    user = get_user_model().objects.create_user(
        email="orders@example.com", password="pw"
    )
    pref = NotificationPreference.objects.get(
        user=user, category=NotificationPreference.Category.TRANSACTIONAL
    )
    pref.email = False
    pref.save(update_fields=["email"])

    assert send_pref_email(
        user, "Order paid", "Your order was paid.", event_key="order_paid"
    ) is True
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_security_email_exception_ignores_preference():
    user = get_user_model().objects.create_user(
        email="otp@example.com", password="pw"
    )
    for category in NotificationPreference.Category.values:
        pref, _ = NotificationPreference.objects.get_or_create(
            user=user, category=category
        )
        pref.email = False
        pref.save(update_fields=["email"])

    result = send_pref_email(
        user, "Your code", "123456", event_key="otp_email", security=True
    )

    assert result is True
    assert len(mail.outbox) == 1
