import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.commerce.models import CheckoutSession, Payment
from tests.factories import OrderFactory, PaymentFactory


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
    assert response.data == {
        "error": "This checkout session can no longer be retried."
    }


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
    assert response.data == {"error": "Payment already successful."}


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
