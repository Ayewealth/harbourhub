"""Regression tests for the final-review money fixes (C1, I1, I3, I2, M8)."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.commerce.models import CheckoutSession, Order, Payment, Refund
from apps.commerce.services.payments import (
    CheckoutSessionClosed,
    StockUnavailableAtPayment,
    finalize_payment,
)
from apps.commerce.webhooks import PaystackWebhookView
from apps.listings.inventory import InsufficientStock, decrement_stock
from tests.factories import (
    ListingFactory,
    OrderFactory,
    OrderItemFactory,
    PaymentFactory,
)

capture_on_commit_callbacks = TestCase.captureOnCommitCallbacks


def _stock_failure_setup():
    listing = ListingFactory(available_quantity=1)
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    OrderItemFactory(order=order, listing=listing, quantity=2)
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.checkout_session.buyer,
        amount=order.total_amount,
    )
    return listing, order, payment


def _client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def _retry(payment):
    return _client_for(payment.buyer).post(
        reverse("retry-payment", args=[payment.checkout_session_id]),
        {},
        format="json",
    )


# --- C1 -------------------------------------------------------------------

@pytest.mark.django_db
def test_stock_failure_cancels_checkout_session():
    listing, order, payment = _stock_failure_setup()

    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"reference": "RF-X"},
    ), capture_on_commit_callbacks(execute=True):
        handled = PaystackWebhookView()._handle_charge_success(
            {"reference": payment.reference}
        )

    assert handled is True
    session = order.checkout_session
    session.refresh_from_db()
    assert session.status == CheckoutSession.Status.CANCELLED
    assert session.cancelled_at is not None


@pytest.mark.django_db
def test_retry_after_stock_failure_is_rejected_and_second_charge_is_not_success():
    listing, order, payment = _stock_failure_setup()

    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"reference": "RF-X"},
    ) as gateway, capture_on_commit_callbacks(execute=True):
        PaystackWebhookView()._handle_charge_success(
            {"reference": payment.reference}
        )

    with patch("apps.commerce.views.initialize_transaction") as init:
        response = _retry(payment)
    assert response.status_code == 400
    assert response.data["code"] == "checkout_session_cancelled"
    init.assert_not_called()

    # A second charge.success on the same payment is routed to the refund
    # helper (idempotent), never to SUCCESS.
    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"reference": "RF-Y"},
    ), capture_on_commit_callbacks(execute=True):
        handled = PaystackWebhookView()._handle_charge_success(
            {"reference": payment.reference}
        )
    payment.refresh_from_db()
    assert handled is True
    assert payment.status == Payment.Status.FAILED
    assert Refund.objects.filter(payment=payment).count() == 1
    assert gateway.call_count == 1


@pytest.mark.django_db
def test_finalize_payment_without_pending_orders_raises_closed():
    order = OrderFactory(status=Order.Status.CANCELLED)
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.checkout_session.buyer,
        amount=order.total_amount,
    )

    with pytest.raises(CheckoutSessionClosed):
        finalize_payment(payment, {"amount": int(payment.amount * 100)})

    payment.refresh_from_db()
    assert payment.status == Payment.Status.PENDING


@pytest.mark.django_db
def test_retry_refused_when_payment_has_refund():
    payment = PaymentFactory(checkout_session__status=CheckoutSession.Status.PENDING)
    Refund.objects.create(
        payment=payment, amount=payment.amount, currency="NGN", reason="x"
    )

    with patch("apps.commerce.views.initialize_transaction") as init:
        response = _retry(payment)

    assert response.status_code == 400
    assert response.data["code"] == "checkout_session_not_retryable"
    init.assert_not_called()


@pytest.mark.django_db
def test_retry_refused_when_payment_has_settlement_failure_reason():
    payment = PaymentFactory(
        checkout_session__status=CheckoutSession.Status.PENDING,
        gateway_response={"settlement_failure_reason": "stock"},
    )

    with patch("apps.commerce.views.initialize_transaction") as init:
        response = _retry(payment)

    assert response.status_code == 400
    assert response.data["code"] == "checkout_session_not_retryable"
    init.assert_not_called()


# --- I3 -------------------------------------------------------------------

@pytest.mark.django_db
def test_decrement_stock_raises_internal_insufficient_stock():
    listing = ListingFactory(available_quantity=1)

    with pytest.raises(InsufficientStock):
        decrement_stock(listing, 2)


@pytest.mark.django_db
def test_finalize_payment_converts_only_insufficient_stock():
    listing, order, payment = _stock_failure_setup()

    with pytest.raises(StockUnavailableAtPayment):
        finalize_payment(payment, {"amount": int(payment.amount * 100)})


@pytest.mark.django_db
def test_non_stock_db_error_propagates_and_is_not_refunded():
    listing, order, payment = _stock_failure_setup()
    listing.available_quantity = 10
    listing.save(update_fields=["available_quantity"])

    from django.db import OperationalError

    with patch(
        "apps.commerce.services.payments.decrement_stock",
        side_effect=OperationalError("deadlock detected"),
    ):
        with pytest.raises(OperationalError):
            PaystackWebhookView()._handle_charge_success(
                {"reference": payment.reference}
            )

    payment.refresh_from_db()
    order.refresh_from_db()
    assert payment.status == Payment.Status.PENDING
    assert order.status == Order.Status.PENDING_PAYMENT
    assert not Refund.objects.filter(payment=payment).exists()


@pytest.mark.django_db
def test_finalize_payment_locks_listings_in_listing_id_order():
    low = ListingFactory(available_quantity=5)
    high = ListingFactory(available_quantity=5)
    order_a = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order_a.checkout_session
    order_b = OrderFactory(
        status=Order.Status.PENDING_PAYMENT, checkout_session=session
    )
    # Attach the higher id to the first order so natural order is unsorted.
    OrderItemFactory(order=order_a, listing=high, quantity=1)
    OrderItemFactory(order=order_b, listing=low, quantity=1)
    payment = PaymentFactory(
        checkout_session=session, buyer=session.buyer, amount=session.total_amount
    )

    seen = []
    real = decrement_stock

    def spy(listing, quantity):
        seen.append(listing.pk)
        return real(listing, quantity)

    with patch("apps.commerce.services.payments.decrement_stock", side_effect=spy):
        finalize_payment(payment, {"amount": int(payment.amount * 100)})

    assert seen == sorted(seen)


# --- I1 -------------------------------------------------------------------

@pytest.mark.django_db
def test_retry_racing_a_webhook_never_overwrites_a_successful_payment():
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.expires_at = timezone.now() + timedelta(minutes=20)
    session.save(update_fields=["expires_at"])
    payment = PaymentFactory(
        checkout_session=session,
        buyer=session.buyer,
        amount=order.total_amount,
        reference="PAY-ORIGINAL",
    )

    def webhook_finalizes_during_gateway_call(**kwargs):
        finalize_payment(
            Payment.objects.get(pk=payment.pk),
            {"amount": int(payment.amount * 100)},
        )
        return {"authorization_url": "https://pay.example/new", "access_code": "x"}

    with patch(
        "apps.commerce.views.initialize_transaction",
        side_effect=webhook_finalizes_during_gateway_call,
    ):
        response = _retry(payment)

    assert response.status_code == 400
    assert response.data["code"] == "checkout_session_not_retryable"
    payment.refresh_from_db()
    assert payment.status == Payment.Status.SUCCESS
    assert payment.reference == "PAY-ORIGINAL"


# --- I2 / B8 / B9 ----------------------------------------------------------

@pytest.mark.django_db
def test_retry_rejects_expired_session_by_expires_at_with_code():
    payment = PaymentFactory(
        checkout_session__status=CheckoutSession.Status.PENDING,
        checkout_session__expires_at=timezone.now() - timedelta(seconds=1),
    )

    with patch("apps.commerce.views.initialize_transaction") as init:
        response = _retry(payment)

    assert response.status_code == 400
    assert response.data["code"] == "checkout_session_expired"
    init.assert_not_called()


@pytest.mark.django_db
def test_retry_rejects_expired_status_paid_status_with_distinct_codes():
    expired = PaymentFactory(checkout_session__status=CheckoutSession.Status.EXPIRED)
    paid = PaymentFactory(checkout_session__status=CheckoutSession.Status.PAID)

    assert _retry(expired).data["code"] == "checkout_session_expired"
    assert _retry(paid).data["code"] == "checkout_session_paid"


@pytest.mark.django_db
def test_retry_never_extends_expires_at():
    expires = timezone.now() + timedelta(minutes=5)
    payment = PaymentFactory(
        checkout_session__status=CheckoutSession.Status.PENDING,
        checkout_session__expires_at=expires,
    )

    with patch(
        "apps.commerce.views.initialize_transaction",
        return_value={"authorization_url": "https://pay.example/x", "access_code": "a"},
    ):
        response = _retry(payment)

    assert response.status_code == 200
    payment.checkout_session.refresh_from_db()
    assert payment.checkout_session.expires_at == expires


@pytest.mark.django_db
def test_order_endpoints_expose_checkout_session_summary():
    session_order = OrderFactory(
        status=Order.Status.PENDING_PAYMENT,
        checkout_session__expires_at=timezone.now() + timedelta(minutes=30),
        checkout_session__total_amount="2500.00",
    )
    OrderFactory(
        checkout_session=session_order.checkout_session,
        buyer=session_order.buyer,
        status=Order.Status.PENDING_PAYMENT,
    )
    client = _client_for(session_order.buyer)

    detail = client.get(reverse("order-detail", args=[session_order.pk])).data
    listing = client.get("/commerce/orders/").data
    mine = client.get(reverse("buyer-my-orders")).data

    rows = listing["results"] if isinstance(listing, dict) else listing
    my_rows = mine["results"] if isinstance(mine, dict) else mine
    for row in (detail, rows[0], my_rows[0]):
        assert row["checkout_session_status"] == "pending"
        assert row["checkout_session_expires_at"]
        assert row["checkout_session_total"] == "2500.00"
        assert row["checkout_session_order_count"] == 2


@pytest.mark.django_db
def test_order_without_session_has_null_session_summary():
    order = OrderFactory(checkout_session=None)
    client = _client_for(order.buyer)

    detail = client.get(reverse("order-detail", args=[order.pk])).data

    assert detail["checkout_session_status"] is None
    assert detail["checkout_session_expires_at"] is None
    assert detail["checkout_session_total"] is None
    assert detail["checkout_session_order_count"] is None


# --- M8 -------------------------------------------------------------------

@pytest.mark.django_db
def test_verify_reports_refund_pending_after_post_charge_failure():
    listing, order, payment = _stock_failure_setup()
    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"reference": "RF-X"},
    ), capture_on_commit_callbacks(execute=True):
        PaystackWebhookView()._handle_charge_success(
            {"reference": payment.reference}
        )

    payment.refresh_from_db()
    response = _client_for(payment.buyer).get(
        reverse("payment-verify", args=[payment.reference])
    )

    assert response.status_code == 200
    assert response.data["status"] == "refund_pending"
    assert response.data["code"] == "refund_pending"
    assert response.data["checkout_session_id"] == payment.checkout_session_id
