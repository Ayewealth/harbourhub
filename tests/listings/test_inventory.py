from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.commerce.models import (
    CartItem, CheckoutSession, Order, Payment, Refund,
)
from apps.commerce.serializers import CartItemCreateSerializer, QuoteRequestCreateSerializer
from apps.commerce.services.orders import transition
from apps.commerce.services.payments import finalize_payment
from apps.commerce.services.refunds import (
    finalize_refund, handle_payment_failure_after_charge,
)
from apps.commerce.tasks import reconcile_pending_payments_task
from apps.commerce.webhooks import PaystackWebhookView
from apps.listings.filters import ListingFilter
from apps.listings.inventory import (
    InsufficientStock, InventoryError, decrement_stock, restore_order_stock, restore_stock, validate_quantity,
)
from apps.listings.models import Listing
from apps.notifications.models import Notification
from tests.factories import (
    CartItemFactory, ListingFactory, OrderFactory, OrderItemFactory,
    PaymentFactory, UserFactory,
)

# Django 4.2 exposes this as a TestCase classmethod rather than the standalone
# django.test.utils helper available in newer versions.
capture_on_commit_callbacks = TestCase.captureOnCommitCallbacks


@pytest.mark.django_db
def test_validate_quantity_rejects_below_min():
    listing = ListingFactory(min_order_quantity=2, available_quantity=10)

    with pytest.raises(InventoryError) as exc:
        validate_quantity(listing, 1, CartItem.PurchaseType.BUY)

    assert exc.value.detail["code"] == "below_min_order_quantity"


@pytest.mark.django_db
def test_validate_quantity_rejects_out_of_stock():
    listing = ListingFactory(min_order_quantity=1, available_quantity=0)

    with pytest.raises(InventoryError) as exc:
        validate_quantity(listing, 1, CartItem.PurchaseType.BUY)

    assert exc.value.detail["code"] == "out_of_stock"


@pytest.mark.django_db
def test_validate_quantity_allows_unlimited_stock():
    listing = ListingFactory(min_order_quantity=1, available_quantity=None)

    assert validate_quantity(listing, 999, CartItem.PurchaseType.BUY) == 999


@pytest.mark.django_db
def test_validate_quantity_ignores_stock_for_rent():
    listing = ListingFactory(min_order_quantity=1, available_quantity=0)

    assert validate_quantity(listing, 1, CartItem.PurchaseType.RENT) == 1


@pytest.mark.django_db
def test_decrement_and_restore_finite_stock():
    listing = ListingFactory(available_quantity=5)

    decrement_stock(listing, 2)
    listing.refresh_from_db()
    assert listing.available_quantity == 3

    restore_stock(listing, 2)
    listing.refresh_from_db()
    assert listing.available_quantity == 5


@pytest.mark.django_db
def test_decrement_stock_raises_when_stock_disappears():
    listing = ListingFactory(available_quantity=0)

    with pytest.raises(InsufficientStock):
        decrement_stock(listing, 1)


@pytest.mark.django_db
def test_restore_order_stock_is_idempotent():
    listing = ListingFactory(available_quantity=5)
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    item = OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.BUY,
        quantity=2,
        stock_decremented=True,
    )
    decrement_stock(listing, 2)

    restore_order_stock(order)
    restore_order_stock(order)

    listing.refresh_from_db()
    item.refresh_from_db()
    assert listing.available_quantity == 5
    assert item.stock_decremented is False


@pytest.mark.django_db
def test_cancel_transition_restores_stock():
    listing = ListingFactory(available_quantity=5)
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.BUY,
        quantity=2,
        stock_decremented=True,
    )
    decrement_stock(listing, 2)

    transition(order, "order_cancelled")

    listing.refresh_from_db()
    assert listing.available_quantity == 5


@pytest.mark.django_db
def test_hire_payment_does_not_decrement_stock():
    listing = ListingFactory(available_quantity=5)
    payment = PaymentFactory(amount="1000.00")
    order = OrderFactory(
        checkout_session=payment.checkout_session,
        status=Order.Status.PENDING_PAYMENT,
    )
    OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.HIRE,
        quantity=2,
    )

    finalize_payment(payment, {"amount": 100000})

    listing.refresh_from_db()
    assert listing.available_quantity == 5
    order.refresh_from_db()
    assert order.status == Order.Status.PAID


@pytest.mark.django_db
def test_listing_stock_filters():
    unlimited = ListingFactory(available_quantity=None, min_order_quantity=1)
    low = ListingFactory(available_quantity=2, min_order_quantity=4)
    empty = ListingFactory(available_quantity=0, min_order_quantity=1)

    in_stock = ListingFilter(
        {"in_stock": "true"}, queryset=Listing.objects.all()
    ).qs
    assert unlimited in in_stock and low in in_stock and empty not in in_stock

    min_qty = ListingFilter(
        {"available_quantity_min": "2"}, queryset=Listing.objects.all()
    ).qs
    assert low in min_qty and empty not in min_qty

    moq = ListingFilter(
        {"min_order_quantity_max": "1"}, queryset=Listing.objects.all()
    ).qs
    assert unlimited in moq and low not in moq


@pytest.mark.django_db
def test_buy_payment_decrements_stock_and_marks_item():
    listing = ListingFactory(available_quantity=5)
    payment = PaymentFactory(amount="1000.00")
    order = OrderFactory(
        checkout_session=payment.checkout_session,
        status=Order.Status.PENDING_PAYMENT,
    )
    item = OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.BUY,
        quantity=2,
    )

    finalize_payment(payment, {"amount": 100000})

    listing.refresh_from_db()
    item.refresh_from_db()
    assert listing.available_quantity == 3
    assert item.stock_decremented is True


@pytest.mark.django_db
def test_charge_success_after_session_closed_refunds_and_cancels_order():
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.status = CheckoutSession.Status.EXPIRED
    session.save(update_fields=["status"])
    payment = PaymentFactory(
        checkout_session=session,
        buyer=session.buyer,
        amount=order.total_amount,
    )

    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"reference": "RF-LATE"},
    ):
        handled = PaystackWebhookView()._handle_charge_success(
            {"reference": payment.reference}
        )

    payment.refresh_from_db()
    order.refresh_from_db()
    assert handled is True
    assert payment.status == Payment.Status.FAILED
    assert payment.gateway_response["settlement_failure_reason"]
    assert Refund.objects.filter(payment=payment).exists()
    assert order.status == Order.Status.CANCELLED


@pytest.mark.django_db
def test_reconcile_closed_session_charge_refunds_and_cancels_order():
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.status = CheckoutSession.Status.EXPIRED
    session.save(update_fields=["status"])
    payment = PaymentFactory(
        checkout_session=session,
        buyer=session.buyer,
        amount=order.total_amount,
    )
    Payment.objects.filter(pk=payment.pk).update(
        created_at=timezone.now() - timedelta(minutes=30)
    )

    with patch(
        "apps.commerce.paystack.verify_transaction",
        return_value={"status": "success"},
    ), patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"reference": "RF-RECONCILE"},
    ):
        reconcile_pending_payments_task()

    payment.refresh_from_db()
    order.refresh_from_db()
    assert payment.status == Payment.Status.FAILED
    assert Refund.objects.filter(payment=payment).exists()
    assert order.status == Order.Status.CANCELLED


@pytest.mark.django_db
def test_full_refund_restores_decremented_stock():
    listing = ListingFactory(available_quantity=5)
    order = OrderFactory(status=Order.Status.PAID)
    item = OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.BUY,
        quantity=2,
        stock_decremented=True,
    )
    decrement_stock(listing, 2)
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.buyer,
        amount=order.total_amount,
        status=Payment.Status.SUCCESS,
    )
    refund = Refund.objects.create(
        payment=payment,
        amount=payment.amount,
        currency=payment.currency,
        reason="Returned",
    )

    finalize_refund(refund)

    listing.refresh_from_db()
    item.refresh_from_db()
    assert listing.available_quantity == 5
    assert item.stock_decremented is False


@pytest.mark.django_db
def test_quote_create_rejects_below_min_order_quantity():
    listing = ListingFactory(min_order_quantity=3, available_quantity=10)

    serializer = QuoteRequestCreateSerializer(data={
        "listing": listing.pk,
        "purchase_type": "buy",
        "quantity": 2,
    })

    with pytest.raises(InventoryError) as exc:
        serializer.is_valid()
    assert exc.value.detail["code"] == "below_min_order_quantity"


@pytest.mark.django_db
def test_cart_create_rejects_insufficient_stock():
    listing = ListingFactory(available_quantity=1)

    serializer = CartItemCreateSerializer(data={
        "listing": listing.pk,
        "purchase_type": "buy",
        "quantity": 2,
    })

    with pytest.raises(InventoryError) as exc:
        serializer.is_valid()
    assert exc.value.detail["code"] == "exceeds_available_quantity"


def _late_failure_payment():
    admin = UserFactory(is_staff=True, is_active=True)
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.status = CheckoutSession.Status.EXPIRED
    session.save(update_fields=["status"])
    payment = PaymentFactory(
        checkout_session=session,
        buyer=session.buyer,
        amount=order.total_amount,
    )
    return payment, order, admin


@pytest.mark.django_db
def test_late_failure_gateway_failure_records_attempt_and_notifies_admin():
    payment, order, admin = _late_failure_payment()

    with patch(
        "apps.commerce.services.refunds.initiate_refund", return_value=None
    ) as gateway, capture_on_commit_callbacks(execute=True):
        assert handle_payment_failure_after_charge(payment, "stock vanished") is True

    refund = Refund.objects.get(payment=payment)
    payment.refresh_from_db()
    order.refresh_from_db()
    notification = Notification.objects.get(
        recipient=admin, notification_type="payment_failed"
    )

    assert gateway.call_count == 1
    assert refund.status == Refund.Status.FAILED
    assert refund.gateway_response["gateway_call_attempted"] is True
    assert refund.gateway_response["error"]
    assert payment.status == Payment.Status.FAILED
    assert payment.gateway_response["settlement_failure_reason"] == "stock vanished"
    assert payment.gateway_response["refund_reference"] == refund.reference
    assert order.status == Order.Status.CANCELLED
    assert "refund request was recorded" in notification.message
    assert "must be verified" in notification.message
    assert "already been refunded" not in notification.message


@pytest.mark.django_db
def test_late_failure_gateway_success_adopts_reference_and_updates_payment():
    payment, order, admin = _late_failure_payment()
    gateway_data = {
        "status": "success",
        "reference": "RF-GATEWAY-1",
        "message": "Refund queued",
    }

    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value=gateway_data,
    ) as gateway, capture_on_commit_callbacks(execute=True):
        assert handle_payment_failure_after_charge(payment, "closed session") is True

    refund = Refund.objects.get(payment=payment)
    payment.refresh_from_db()
    order.refresh_from_db()

    assert gateway.call_args.args == (payment.reference,)
    assert gateway.call_args.kwargs == {
        "amount_kobo": int(payment.amount * 100),
        "reason": "closed session",
    }
    assert refund.status == Refund.Status.PENDING
    assert refund.reference == "RF-GATEWAY-1"
    assert refund.gateway_response["gateway_call_attempted"] is True
    assert refund.gateway_response["reference"] == "RF-GATEWAY-1"
    assert payment.status == Payment.Status.FAILED
    assert payment.gateway_response["refund_reference"] == "RF-GATEWAY-1"
    assert order.status == Order.Status.CANCELLED
    assert Notification.objects.filter(
        recipient=admin, notification_type="payment_failed"
    ).exists()


@pytest.mark.django_db
def test_late_failure_gateway_reference_collision_keeps_local_reference():
    payment, order, admin = _late_failure_payment()
    other_payment = PaymentFactory()
    Refund.objects.create(
        payment=other_payment,
        amount=other_payment.amount,
        currency=other_payment.currency,
        reason="Other refund",
        reference="RF-GATEWAY-1",
    )
    gateway_data = {"status": "success", "reference": "RF-GATEWAY-1"}

    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value=gateway_data,
    ), capture_on_commit_callbacks(execute=True):
        handle_payment_failure_after_charge(payment, "duplicate gateway reference")

    refund = Refund.objects.get(payment=payment)
    payment.refresh_from_db()
    order.refresh_from_db()

    assert refund.reference.startswith("RF-")
    assert refund.reference != "RF-GATEWAY-1"
    assert refund.gateway_response["reference"] == "RF-GATEWAY-1"
    assert payment.gateway_response["refund_reference"] == refund.reference
    assert order.status == Order.Status.CANCELLED
    assert Notification.objects.filter(
        recipient=admin, notification_type="payment_failed"
    ).exists()


@pytest.mark.django_db
def test_late_failure_duplicate_callback_is_idempotent():
    payment, order, admin = _late_failure_payment()

    with patch(
        "apps.commerce.services.refunds.initiate_refund",
        return_value={"status": "success", "reference": "RF-ONCE"},
    ) as gateway, capture_on_commit_callbacks(execute=True):
        assert handle_payment_failure_after_charge(payment, "stock vanished") is True
        assert handle_payment_failure_after_charge(payment, "stock vanished") is True

    assert Refund.objects.filter(payment=payment).count() == 1
    assert gateway.call_count == 1
    payment.refresh_from_db()
    order.refresh_from_db()
    assert payment.status == Payment.Status.FAILED
    assert order.status == Order.Status.CANCELLED
    assert Notification.objects.filter(
        recipient=admin, notification_type="payment_failed"
    ).count() == 1


@pytest.mark.django_db
def test_cart_patch_persists_normalized_quantity_from_validator(auth_client):
    listing = ListingFactory(available_quantity=10)
    item = CartItemFactory(listing=listing, quantity=1)
    client = auth_client(item.cart.buyer)

    # The distinctive return value proves the view persists the validator's
    # normalized result, which a DB-truncating float like 2.9 would otherwise mask.
    with patch("apps.listings.inventory.validate_quantity", return_value=7) as validator:
        response = client.patch(
            reverse("cart-item-detail", args=[item.pk]),
            {"quantity": 2.9},
            format="json",
        )

    assert response.status_code == 200
    validator.assert_called_once_with(listing, 2.9, CartItem.PurchaseType.BUY)
    item.refresh_from_db()
    assert item.quantity == 7
