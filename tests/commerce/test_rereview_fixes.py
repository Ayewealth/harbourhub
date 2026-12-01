"""Regression tests for the final re-review findings (N1, N2, m1, m2, m4, m5, m7)."""
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.commerce.models import CheckoutSession, Order, Payment, Refund
from apps.commerce.services.gateway_response import (
    UNMATCHED_KEY,
    UNMATCHED_LIMIT,
    unmatched_references,
)
from apps.commerce.services.refunds import finalize_refund
from apps.commerce.webhooks import PaystackWebhookView
from apps.notifications.models import Notification
from tests.factories import (
    CartFactory,
    CartItemFactory,
    CheckoutSessionFactory,
    ListingFactory,
    OrderFactory,
    OrderItemFactory,
    PaymentFactory,
    StoreFactory,
    UserFactory,
)

capture_on_commit_callbacks = TestCase.captureOnCommitCallbacks


def _client(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def _two_order_session(total="5000.00"):
    buyer = UserFactory()
    session = CheckoutSessionFactory(
        buyer=buyer, total_amount=Decimal(total), currency="NGN"
    )
    mine = OrderFactory(
        buyer=buyer, checkout_session=session,
        total_amount=Decimal("1000.00"), subtotal=Decimal("1000.00"),
    )
    other = OrderFactory(
        buyer=buyer, checkout_session=session,
        total_amount=Decimal("4000.00"), subtotal=Decimal("4000.00"),
    )
    return buyer, session, mine, other


# --- N1 ---------------------------------------------------------------------

@pytest.mark.django_db
def test_order_detail_session_total_stays_ngn_with_explicit_currency_for_usd_client():
    buyer, session, mine, _ = _two_order_session()

    body = _client(buyer).get(reverse("order-detail", args=[mine.pk])).json()

    # The order amounts are converted for a USD-preferring caller...
    assert body["currency"] == "USD"
    assert body["total_amount"] == pytest.approx(0.67, abs=0.01)
    # ...but the session total is what Paystack charges: raw NGN, labelled NGN.
    assert body["checkout_session_total"] == "5000.00"
    assert body["checkout_session_currency"] == "NGN"


@pytest.mark.django_db
def test_order_list_and_my_orders_carry_session_currency():
    buyer, session, mine, _ = _two_order_session()
    client = _client(buyer)

    listing = client.get("/commerce/orders/").json()
    mine_rows = client.get(reverse("buyer-my-orders")).json()

    for payload in (listing, mine_rows):
        rows = payload["results"] if isinstance(payload, dict) else payload
        assert rows
        for row in rows:
            assert row["checkout_session_total"] == "5000.00"
            assert row["checkout_session_currency"] == "NGN"


@pytest.mark.django_db
def test_order_without_session_has_null_session_currency():
    order = OrderFactory(checkout_session=None)

    body = _client(order.buyer).get(
        reverse("order-detail", args=[order.pk])
    ).json()

    assert body["checkout_session_currency"] is None


@pytest.mark.django_db
def test_checkout_response_carries_session_currency():
    buyer = UserFactory()
    store = StoreFactory()
    listing = ListingFactory(
        store=store, currency="NGN", price=Decimal("2000.00"),
        available_quantity=None,
    )
    cart = CartFactory(buyer=buyer)
    item = CartItemFactory(
        cart=cart, listing=listing, store=store, quantity=1,
        unit_price=Decimal("2000.00"),
    )

    with patch(
        "apps.commerce.views.initialize_transaction",
        return_value={"authorization_url": "https://pay.example/x",
                      "access_code": "ac"},
    ):
        response = _client(buyer).post(
            reverse("checkout"),
            {"cart_item_ids": [item.pk], "terms_accepted": True},
            format="json",
        )

    assert response.status_code == 201, response.json()
    body = response.json()
    assert body["checkout_session_currency"] == "NGN"
    assert Decimal(body["checkout_session_total"]) > 0


# --- m4 ---------------------------------------------------------------------

def _session_fields(row):
    return (
        row["checkout_session_total"],
        row["checkout_session_order_count"],
        row["checkout_session_currency"],
    )


@pytest.mark.django_db
def test_seller_never_sees_buyer_wide_session_data_on_detail():
    buyer, session, mine, _ = _two_order_session()

    body = _client(mine.seller).get(
        reverse("order-detail", args=[mine.pk])
    ).json()

    assert _session_fields(body) == (None, None, None)
    assert body["checkout_session_status"] == "pending"


@pytest.mark.django_db
def test_seller_never_sees_buyer_wide_session_data_on_store_orders():
    buyer, session, mine, _ = _two_order_session()

    payload = _client(mine.seller).get(reverse("seller-store-orders")).json()

    rows = payload["results"] if isinstance(payload, dict) else payload
    assert rows
    for row in rows:
        assert _session_fields(row) == (None, None, None)


@pytest.mark.django_db
def test_seller_never_sees_session_data_on_order_list():
    buyer, session, mine, _ = _two_order_session()

    payload = _client(mine.seller).get("/commerce/orders/").json()

    rows = payload["results"] if isinstance(payload, dict) else payload
    assert rows
    for row in rows:
        assert _session_fields(row) == (None, None, None)


@pytest.mark.django_db
def test_buyer_sees_session_data():
    buyer, session, mine, _ = _two_order_session()

    body = _client(buyer).get(reverse("order-detail", args=[mine.pk])).json()

    assert _session_fields(body) == ("5000.00", 2, "NGN")


@pytest.mark.django_db
def test_staff_sees_session_data():
    buyer, session, mine, _ = _two_order_session()
    staff = UserFactory(is_staff=True)

    payload = _client(staff).get("/commerce/orders/?all=true").json()

    rows = payload["results"] if isinstance(payload, dict) else payload
    assert rows
    for row in rows:
        assert _session_fields(row) == ("5000.00", 2, "NGN")


@pytest.mark.django_db
def test_other_users_order_stays_404():
    buyer, session, mine, _ = _two_order_session()

    response = _client(UserFactory()).get(
        reverse("order-detail", args=[mine.pk])
    )

    assert response.status_code == 404


# --- N2 / m5 ----------------------------------------------------------------

def _unmatched(session_id, reference="PAY-R1", **extra):
    data = {
        "reference": reference,
        "amount": 250000,
        "currency": "NGN",
        "customer": {"email": "payer@example.com"},
        "metadata": {"checkout_session_id": session_id},
    }
    data.update(extra)
    return data


@pytest.mark.django_db
def test_unmatched_record_survives_retry_and_finalize():
    UserFactory(is_staff=True, is_active=True)
    session = CheckoutSessionFactory()
    order = OrderFactory(
        buyer=session.buyer, checkout_session=session,
        status=Order.Status.PENDING_PAYMENT,
    )
    payment = PaymentFactory(
        checkout_session=session, buyer=session.buyer,
        amount=order.total_amount, reference="PAY-R2",
    )
    PaystackWebhookView()._handle_charge_success(_unmatched(session.pk))

    with patch(
        "apps.commerce.views.initialize_transaction",
        return_value={"authorization_url": "https://x/y", "access_code": "ac",
                      "reference": "PAY-R3"},
    ):
        response = _client(session.buyer).post(
            reverse("retry-payment", args=[session.pk]), {}, format="json"
        )
    assert response.status_code == 200
    payment.refresh_from_db()
    assert unmatched_references(payment.gateway_response) == ["PAY-R1"]
    assert payment.gateway_response["access_code"] == "ac"

    with capture_on_commit_callbacks(execute=True):
        PaystackWebhookView()._handle_charge_success({
            "reference": payment.reference,
            "amount": int(payment.amount * 100),
        })
    payment.refresh_from_db()
    assert payment.status == Payment.Status.SUCCESS
    assert unmatched_references(payment.gateway_response) == ["PAY-R1"]


@pytest.mark.django_db
def test_unmatched_entry_carries_reference_amount_currency_and_email():
    admin = UserFactory(is_staff=True, is_active=True)
    payment = PaymentFactory(reference="PAY-CURRENT")

    PaystackWebhookView()._handle_charge_success(
        _unmatched(payment.checkout_session_id)
    )

    payment.refresh_from_db()
    (entry,) = payment.gateway_response[UNMATCHED_KEY]
    assert entry == {
        "reference": "PAY-R1",
        "amount": "2500.00",
        "currency": "NGN",
        "customer_email": "payer@example.com",
    }
    alert = Notification.objects.get(
        recipient=admin, notification_type="payment_failed"
    )
    assert "PAY-R1" in alert.message
    assert "2500.00 NGN" in alert.message
    assert "payer@example.com" in alert.message


@pytest.mark.django_db
def test_unmatched_entry_tolerates_missing_amount_and_customer():
    UserFactory(is_staff=True, is_active=True)
    payment = PaymentFactory(reference="PAY-CURRENT")

    handled = PaystackWebhookView()._handle_charge_success({
        "reference": "PAY-BARE", "amount": "garbage",
        "metadata": {"checkout_session_id": payment.checkout_session_id},
    })

    assert handled is True
    payment.refresh_from_db()
    (entry,) = payment.gateway_response[UNMATCHED_KEY]
    assert entry["reference"] == "PAY-BARE"
    assert entry["amount"] is None
    assert entry["customer_email"] is None


@pytest.mark.django_db
def test_unmatched_list_is_capped_at_most_recent_twenty():
    UserFactory(is_staff=True, is_active=True)
    payment = PaymentFactory(reference="PAY-CURRENT")
    for index in range(UNMATCHED_LIMIT + 5):
        PaystackWebhookView()._handle_charge_success(
            _unmatched(payment.checkout_session_id, reference=f"PAY-U{index}")
        )

    payment.refresh_from_db()
    references = unmatched_references(payment.gateway_response)
    assert len(references) == UNMATCHED_LIMIT
    assert references[0] == "PAY-U5"
    assert references[-1] == f"PAY-U{UNMATCHED_LIMIT + 4}"


@pytest.mark.django_db
def test_legacy_plain_string_entries_still_dedupe_and_read():
    UserFactory(is_staff=True, is_active=True)
    payment = PaymentFactory(
        reference="PAY-CURRENT",
        gateway_response={UNMATCHED_KEY: ["PAY-OLD"]},
    )

    PaystackWebhookView()._handle_charge_success(
        _unmatched(payment.checkout_session_id, reference="PAY-OLD")
    )
    PaystackWebhookView()._handle_charge_success(
        _unmatched(payment.checkout_session_id, reference="PAY-NEW")
    )

    payment.refresh_from_db()
    assert unmatched_references(payment.gateway_response) == [
        "PAY-OLD", "PAY-NEW",
    ]
    assert Notification.objects.filter(
        notification_type="payment_failed"
    ).count() == 1


# --- m1 ---------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize(
    "closed", [CheckoutSession.Status.CANCELLED, CheckoutSession.Status.EXPIRED]
)
def test_retry_self_heal_never_rewrites_closed_session(closed):
    session = CheckoutSessionFactory(status=closed)
    PaymentFactory(
        checkout_session=session, buyer=session.buyer,
        status=Payment.Status.SUCCESS,
    )

    response = _client(session.buyer).post(
        reverse("retry-payment", args=[session.pk]), {}, format="json"
    )

    assert response.status_code == 400
    session.refresh_from_db()
    assert session.status == closed
    assert session.paid_at is None


@pytest.mark.django_db
def test_retry_self_heals_pending_session_with_successful_payment():
    session = CheckoutSessionFactory(status=CheckoutSession.Status.PENDING)
    PaymentFactory(
        checkout_session=session, buyer=session.buyer,
        status=Payment.Status.SUCCESS,
    )

    response = _client(session.buyer).post(
        reverse("retry-payment", args=[session.pk]), {}, format="json"
    )

    assert response.status_code == 400
    assert response.json()["code"] == "checkout_session_paid"
    session.refresh_from_db()
    assert session.status == CheckoutSession.Status.PAID
    assert session.paid_at is not None


# --- m2 ---------------------------------------------------------------------

@pytest.mark.django_db
def test_verify_reports_refunded_once_the_refund_is_processed():
    listing = ListingFactory(available_quantity=1)
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    OrderItemFactory(order=order, listing=listing, quantity=2)
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.checkout_session.buyer, amount=order.total_amount,
    )
    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"reference": "RF-X"},
    ), capture_on_commit_callbacks(execute=True):
        PaystackWebhookView()._handle_charge_success(
            {"reference": payment.reference}
        )
    url = reverse("payment-verify", args=[payment.reference])
    client = _client(payment.buyer)

    assert client.get(url).json()["status"] == "refund_pending"

    refund = Refund.objects.get(payment=payment)
    with capture_on_commit_callbacks(execute=True):
        finalize_refund(refund, {"status": "processed"})
    payment.refresh_from_db()
    assert payment.status == Payment.Status.REFUNDED

    body = client.get(url).json()
    assert body["status"] == "refunded"
    assert body["code"] == "refunded"
    assert body["checkout_session_id"] == payment.checkout_session_id


@pytest.mark.django_db
def test_verify_reports_refunded_when_only_the_payment_is_refunded():
    payment = PaymentFactory(
        status=Payment.Status.REFUNDED,
        gateway_response={"settlement_failure_reason": "stock"},
    )

    body = _client(payment.buyer).get(
        reverse("payment-verify", args=[payment.reference])
    ).json()

    assert body["status"] == "refunded"
    assert body["code"] == "refunded"


# --- m7 ---------------------------------------------------------------------

def _notified(order, recipient):
    return list(
        Notification.objects.filter(
            recipient=recipient, notification_type="order_cancelled",
            related_object_id=order.pk,
        ).values_list("message", flat=True)
    )


@pytest.mark.django_db
def test_seller_cancelling_gives_origin_order_normal_wording_to_buyer():
    buyer, session, mine, other = _two_order_session()
    for order in (mine, other):
        order.status = Order.Status.PENDING_PAYMENT
        order.save(update_fields=["status"])

    with capture_on_commit_callbacks(execute=True):
        response = _client(mine.seller).post(
            reverse("order-detail", args=[mine.pk]), {}, format="json"
        )

    assert response.status_code == 200, response.json()
    (origin_msg,) = _notified(mine, buyer)
    assert "because another item" not in origin_msg
    assert f"#{mine.order_number} has been cancelled" in origin_msg
    (sibling_msg,) = _notified(other, buyer)
    assert "because another item in the same checkout was cancelled" in sibling_msg
    (sibling_seller_msg,) = _notified(other, other.seller)
    assert "because another item in the same checkout" in sibling_seller_msg
    # The seller who acted is not told about the order they cancelled.
    assert _notified(mine, mine.seller) == []


@pytest.mark.django_db
def test_buyer_cancelling_gives_origin_seller_normal_wording():
    buyer, session, mine, other = _two_order_session()
    for order in (mine, other):
        order.status = Order.Status.PENDING_PAYMENT
        order.save(update_fields=["status"])

    with capture_on_commit_callbacks(execute=True):
        response = _client(buyer).post(
            reverse("order-detail", args=[mine.pk]), {}, format="json"
        )

    assert response.status_code == 200, response.json()
    (origin_msg,) = _notified(mine, mine.seller)
    assert "because another item" not in origin_msg
    (sibling_msg,) = _notified(other, other.seller)
    assert "because another item in the same checkout" in sibling_msg
    assert _notified(mine, buyer) == []


# --- F5 (docs claims) ---------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize("quantity", [0, 1_000_001])
def test_quote_create_out_of_range_quantity_is_a_field_error(quantity):
    listing = ListingFactory(available_quantity=None)

    response = _client(UserFactory()).post(
        reverse("quote-list-create"),
        {"listing": listing.pk, "store": listing.store_id,
         "purchase_type": "buy", "quantity": quantity},
        format="json",
    )

    assert response.status_code == 400
    assert list(response.json()) == ["quantity"]


@pytest.mark.django_db
def test_cart_patch_out_of_range_quantity_returns_the_inventory_body():
    item = CartItemFactory(listing=ListingFactory(available_quantity=None))

    response = _client(item.cart.buyer).patch(
        reverse("cart-item-detail", args=[item.pk]),
        {"quantity": 1_000_001}, format="json",
    )

    assert response.status_code == 400
    assert response.json()["code"] == "amount_overflow"
