import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.commerce.models import CheckoutSession, Order, OrderActivity, Payment
from tests.factories import (
    CheckoutSessionFactory,
    OrderFactory,
    PaymentFactory,
    UserFactory,
)


@pytest.mark.django_db
def test_retry_rejects_cancelled_session_with_error_body():
    payment = PaymentFactory(
        checkout_session__status=CheckoutSession.Status.CANCELLED
    )
    client = APIClient()
    client.force_authenticate(payment.buyer)

    response = client.post(
        reverse("retry-payment", args=[payment.checkout_session_id]),
        {},
        format="json",
    )

    assert response.status_code == 400
    assert response.data["code"] == "checkout_session_cancelled"
    assert response.data["error"]


@pytest.mark.django_db
def test_retry_rejects_successful_payment_with_error_body():
    payment = PaymentFactory(
        status=Payment.Status.SUCCESS,
        checkout_session__status=CheckoutSession.Status.PENDING,
    )
    client = APIClient()
    client.force_authenticate(payment.buyer)

    response = client.post(
        reverse("retry-payment", args=[payment.checkout_session_id]),
        {},
        format="json",
    )

    assert response.status_code == 400
    assert response.data == {
        "error": "Payment already successful.",
        "code": "checkout_session_paid",
    }


@pytest.mark.django_db
def test_payment_verify_404_includes_null_checkout_session_id():
    client = APIClient()
    client.force_authenticate(PaymentFactory().buyer)

    response = client.get(reverse("payment-verify", args=["PAY-MISSING"]))

    assert response.status_code == 404
    assert "checkout_session_id" in response.data
    assert response.data["checkout_session_id"] is None


@pytest.mark.django_db
def test_order_detail_accepts_order_number():
    order = OrderFactory(status="paid")
    client = APIClient()
    client.force_authenticate(order.buyer)

    response = client.get(reverse("order-detail", args=[order.order_number]))

    assert response.status_code == 200
    assert response.data["id"] == order.id


@pytest.mark.django_db
def test_admin_can_fetch_invoice_for_unrelated_order_by_order_number():
    order = OrderFactory(status="paid")
    admin = UserFactory(role=User.Role.ADMIN, is_staff=True)
    client = APIClient()
    client.force_authenticate(admin)

    response = client.get(
        reverse("order-invoice-pdf", args=[order.order_number])
    )

    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")


@pytest.mark.django_db
def test_admin_can_fetch_activity_for_unrelated_order_by_order_number():
    order = OrderFactory(status="paid")
    OrderActivity.objects.create(
        order=order,
        event_type=OrderActivity.EventType.OTHER,
        message="Admin-visible event.",
    )
    admin = UserFactory(role=User.Role.ADMIN)
    client = APIClient()
    client.force_authenticate(admin)

    response = client.get(reverse("order-activity", args=[order.order_number]))

    assert response.status_code == 200
    assert [entry["message"] for entry in response.data["results"]] == [
        "Admin-visible event."
    ]


@pytest.mark.django_db
def test_non_party_cannot_reach_unrelated_order_by_order_number():
    order = OrderFactory(status="paid")
    outsider = UserFactory()
    client = APIClient()
    client.force_authenticate(outsider)

    invoice = client.get(
        reverse("order-invoice-pdf", args=[order.order_number])
    )
    activity = client.get(reverse("order-activity", args=[order.order_number]))

    # The invoice view resolves through an unfiltered queryset and relies on
    # its explicit participant check, which answers 404 so order numbers
    # cannot be probed; the activity view scopes its queryset.
    assert invoice.status_code == 404
    assert activity.status_code == 404


@pytest.mark.django_db
def test_cancelling_one_unpaid_order_cancels_its_siblings_and_session():
    buyer = UserFactory()
    session = CheckoutSessionFactory(buyer=buyer)
    first = OrderFactory(
        buyer=buyer,
        checkout_session=session,
        status=Order.Status.PENDING_PAYMENT,
    )
    second = OrderFactory(
        buyer=buyer,
        checkout_session=session,
        status=Order.Status.PENDING_PAYMENT,
    )
    client = APIClient()
    client.force_authenticate(buyer)

    response = client.post(
        reverse("order-cancel", args=[first.order_number]),
        {},
        format="json",
    )

    assert response.status_code == 200
    assert response.data == {
        "message": "Order and checkout session cancelled successfully"
    }
    first.refresh_from_db()
    second.refresh_from_db()
    session.refresh_from_db()
    assert first.status == Order.Status.CANCELLED
    assert second.status == Order.Status.CANCELLED
    assert session.status == CheckoutSession.Status.CANCELLED
