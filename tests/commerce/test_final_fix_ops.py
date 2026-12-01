"""Final-review fixes: M11, M1, M2, M4, M10, I9."""
import importlib
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.apps import apps as django_apps
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.commerce.models import CheckoutSession, Order, Payment
from apps.commerce.paystack import (
    PaystackWebhookRegistrationError,
    register_webhook,
)
from apps.commerce.services.gateway_response import unmatched_references
from apps.commerce.tasks import reconcile_pending_payments_task
from apps.commerce.webhooks import PaystackWebhookView
from apps.notifications.models import Notification
from tests.factories import (
    CheckoutSessionFactory,
    OrderFactory,
    PaymentFactory,
    UserFactory,
)


def _client(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


# --- M11 ------------------------------------------------------------------

@pytest.mark.django_db
def test_invoice_pdf_is_404_for_non_participants():
    order = OrderFactory(status="paid")
    outsider = UserFactory()

    response = _client(outsider).get(
        reverse("order-invoice-pdf", args=[order.order_number])
    )
    missing = _client(outsider).get(
        reverse("order-invoice-pdf", args=["ORD-DOES-NOT-EXIST"])
    )

    assert response.status_code == 404
    assert missing.status_code == 404
    assert response.json() == missing.json()


@pytest.mark.django_db
def test_invoice_pdf_still_served_to_buyer_and_admin():
    order = OrderFactory(status="paid")
    admin = UserFactory(role=User.Role.ADMIN, is_staff=True)

    assert _client(order.buyer).get(
        reverse("order-invoice-pdf", args=[order.order_number])
    ).status_code == 200
    assert _client(admin).get(
        reverse("order-invoice-pdf", args=[order.order_number])
    ).status_code == 200


# --- M1 -------------------------------------------------------------------

@pytest.mark.django_db
def test_session_cascade_notifies_every_sibling_seller_and_the_buyer():
    buyer = UserFactory()
    session = CheckoutSessionFactory(buyer=buyer)
    first = OrderFactory(
        buyer=buyer, checkout_session=session, status=Order.Status.PENDING_PAYMENT
    )
    second = OrderFactory(
        buyer=buyer, checkout_session=session, status=Order.Status.PENDING_PAYMENT
    )

    from django.test import TestCase

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = _client(first.seller).post(
            reverse("order-cancel", args=[first.order_number]), {}, format="json"
        )

    assert response.status_code == 200
    cancelled = Notification.objects.filter(notification_type="order_cancelled")
    # The other vendor is told, and so is the buyer, once per order.
    assert cancelled.filter(
        recipient=second.seller, related_object_id=second.pk
    ).exists()
    assert cancelled.filter(
        recipient=buyer, related_object_id=first.pk
    ).exists()
    assert cancelled.filter(
        recipient=buyer, related_object_id=second.pk
    ).exists()
    # The cancelling seller is not notified about their own action.
    assert not cancelled.filter(
        recipient=first.seller, related_object_id=first.pk
    ).exists()


# --- M2 -------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize("status", ["refunded", "partially_refunded"])
def test_backfill_treats_refunded_payments_as_paid(status):
    migration = importlib.import_module(
        "apps.commerce.migrations.0017_backfill_checkout_session_expiry"
    )
    session = CheckoutSessionFactory()
    CheckoutSession.objects.filter(pk=session.pk).update(
        expires_at=timezone.now() - timedelta(hours=2),
        status=CheckoutSession.Status.PENDING,
    )
    PaymentFactory(checkout_session=session, status=status, buyer=session.buyer)

    migration.backfill_expiry(django_apps, None)

    session.refresh_from_db()
    assert session.status == CheckoutSession.Status.PAID


# --- M4 -------------------------------------------------------------------

@pytest.mark.django_db
def test_reconciler_polls_only_payments_between_10_minutes_and_48_hours_old():
    def payment_aged(minutes):
        payment = PaymentFactory()
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes)
        )
        return payment

    fresh = payment_aged(5)
    due = payment_aged(30)
    abandoned = payment_aged(49 * 60)

    with patch(
        "apps.commerce.paystack.verify_transaction", return_value=None
    ) as verify:
        reconcile_pending_payments_task()

    polled = {call.args[0] for call in verify.call_args_list}
    assert polled == {due.reference}
    assert fresh.reference not in polled
    assert abandoned.reference not in polled


# --- M10 ------------------------------------------------------------------

@pytest.mark.django_db
def test_unmatched_charge_with_session_metadata_alerts_admin_without_refunding():
    admin = UserFactory(is_staff=True, is_active=True)
    payment = PaymentFactory(reference="PAY-CURRENT")
    session_id = payment.checkout_session_id

    with patch("apps.commerce.services.refunds.initiate_refund") as gateway:
        handled = PaystackWebhookView()._handle_charge_success({
            "reference": "PAY-SUPERSEDED",
            "amount": 100000,
            "metadata": {"checkout_session_id": session_id},
        })

    assert handled is True
    gateway.assert_not_called()
    payment.refresh_from_db()
    assert payment.status == Payment.Status.PENDING
    assert unmatched_references(payment.gateway_response) == [
        "PAY-SUPERSEDED"
    ]
    alert = Notification.objects.get(
        recipient=admin, notification_type="payment_failed"
    )
    assert "PAY-SUPERSEDED" in alert.message
    assert str(session_id) in alert.message


@pytest.mark.django_db
def test_unmatched_charge_alert_is_recorded_once():
    UserFactory(is_staff=True, is_active=True)
    payment = PaymentFactory(reference="PAY-CURRENT")
    data = {
        "reference": "PAY-SUPERSEDED",
        "metadata": {"checkout_session_id": payment.checkout_session_id},
    }

    PaystackWebhookView()._handle_charge_success(dict(data))
    PaystackWebhookView()._handle_charge_success(dict(data))

    payment.refresh_from_db()
    assert unmatched_references(payment.gateway_response) == [
        "PAY-SUPERSEDED"
    ]
    assert Notification.objects.filter(
        notification_type="payment_failed"
    ).count() == 1


@pytest.mark.django_db
def test_unmatched_charge_without_resolvable_session_is_still_ignored():
    handled = PaystackWebhookView()._handle_charge_success({
        "reference": "PAY-NOWHERE",
        "metadata": {"checkout_session_id": 987654},
    })
    garbage = PaystackWebhookView()._handle_charge_success({
        "reference": "PAY-NOWHERE-2", "metadata": "not-a-dict",
    })

    assert handled is False
    assert garbage is False


# --- I9 -------------------------------------------------------------------

def _owner_client(django_user_model):
    owner = django_user_model.objects.create_superuser(
        email="owner9@example.com", password="pw"
    )
    return _client(owner)


@pytest.mark.django_db
def test_register_webhook_failure_returns_clean_502(django_user_model):
    client = _owner_client(django_user_model)

    with patch(
        "apps.admin_panel.views.register_webhook",
        side_effect=PaystackWebhookRegistrationError("boom"),
    ):
        response = client.post(
            reverse("admin-webhook-register"),
            {"url": "https://api.example.test/hook/"},
            format="json",
        )

    assert response.status_code == 502
    assert response.json() == {
        "error": (
            "Paystack did not accept the webhook registration. Set the URL "
            "in the Paystack Dashboard instead."
        ),
        "code": "paystack_webhook_registration_failed",
    }


def _http_response(ok=True, json_value=None, json_error=False):
    response = MagicMock()
    response.ok = ok
    if json_error:
        response.json.side_effect = json.JSONDecodeError("x", "", 0)
    else:
        response.json.return_value = json_value
    return response


@pytest.mark.parametrize(
    "response",
    [
        _http_response(ok=False, json_value={"status": False}),
        _http_response(ok=True, json_error=True),
        _http_response(ok=True, json_value={"status": False, "message": "no"}),
        _http_response(ok=True, json_value=["not", "a", "dict"]),
    ],
)
def test_register_webhook_guards_bad_responses(response):
    with patch("apps.commerce.paystack.requests.post", return_value=response):
        with pytest.raises(PaystackWebhookRegistrationError):
            register_webhook("https://api.example.test/hook/")


def test_register_webhook_guards_network_errors():
    with patch(
        "apps.commerce.paystack.requests.post",
        side_effect=requests.ConnectionError("down"),
    ):
        with pytest.raises(PaystackWebhookRegistrationError):
            register_webhook("https://api.example.test/hook/")


def test_register_webhook_returns_data_on_success():
    response = _http_response(ok=True, json_value={"status": True, "data": {"id": 7}})
    with patch("apps.commerce.paystack.requests.post", return_value=response):
        assert register_webhook("https://api.example.test/hook/") == {"id": 7}
