from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from django_celery_beat.models import PeriodicTask

from apps.commerce.models import (
    CheckoutSession,
    Order,
    OrderActivity,
    Payment,
)
from apps.commerce.services.payments import (
    CheckoutSessionClosed,
    finalize_payment,
)
from apps.commerce.tasks import expire_checkout_sessions_task
from tests.factories import OrderFactory, PaymentFactory


@pytest.mark.django_db
def test_expire_task_marks_session_and_cancels_pending_order():
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.expires_at = timezone.now() - timedelta(minutes=1)
    session.status = CheckoutSession.Status.PENDING
    session.save(update_fields=["expires_at", "status"])

    expire_checkout_sessions_task()

    session.refresh_from_db()
    order.refresh_from_db()
    assert session.status == CheckoutSession.Status.EXPIRED
    assert session.cancelled_at is not None
    assert order.status == Order.Status.CANCELLED
    assert OrderActivity.objects.filter(order=order).exists()


@pytest.mark.django_db
def test_expire_task_does_not_cancel_a_paid_session():
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.expires_at = timezone.now() - timedelta(minutes=1)
    session.save(update_fields=["expires_at"])
    PaymentFactory(
        checkout_session=session,
        buyer=session.buyer,
        amount=order.total_amount,
        status=Payment.Status.SUCCESS,
    )

    expire_checkout_sessions_task()

    session.refresh_from_db()
    order.refresh_from_db()
    assert session.status == CheckoutSession.Status.PAID
    assert session.paid_at is not None
    assert session.cancelled_at is None
    assert order.status == Order.Status.PENDING_PAYMENT


@pytest.mark.django_db
def test_expire_task_leaves_unexpired_session_untouched():
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.expires_at = timezone.now() + timedelta(minutes=30)
    session.save(update_fields=["expires_at"])

    expire_checkout_sessions_task()

    session.refresh_from_db()
    order.refresh_from_db()
    assert session.status == CheckoutSession.Status.PENDING
    assert order.status == Order.Status.PENDING_PAYMENT


@pytest.mark.django_db
def test_finalize_payment_marks_checkout_session_paid():
    order = OrderFactory()
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.checkout_session.buyer,
        amount=order.total_amount,
    )

    assert finalize_payment(payment, {"amount": int(payment.amount * 100)}) is True

    order.checkout_session.refresh_from_db()
    assert order.checkout_session.status == CheckoutSession.Status.PAID
    assert order.checkout_session.paid_at is not None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status", [CheckoutSession.Status.EXPIRED, CheckoutSession.Status.CANCELLED]
)
def test_finalize_payment_rejects_closed_checkout_session(status):
    order = OrderFactory()
    session = order.checkout_session
    session.status = status
    session.save(update_fields=["status"])
    payment = PaymentFactory(
        checkout_session=session,
        buyer=session.buyer,
        amount=order.total_amount,
    )

    with pytest.raises(CheckoutSessionClosed):
        finalize_payment(payment, {"amount": int(payment.amount * 100)})

    payment.refresh_from_db()
    order.refresh_from_db()
    assert payment.status == Payment.Status.PENDING
    assert order.status == Order.Status.PENDING_PAYMENT


@pytest.mark.django_db
def test_finalize_payment_uses_committed_session_state_not_cached_relation():
    order = OrderFactory()
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.checkout_session.buyer,
        amount=order.total_amount,
    )
    payment = Payment.objects.select_related("checkout_session").get(pk=payment.pk)
    assert payment.checkout_session.status == CheckoutSession.Status.PENDING

    CheckoutSession.objects.filter(pk=payment.checkout_session_id).update(
        status=CheckoutSession.Status.EXPIRED
    )
    # The cached relation still says PENDING; finalization must not trust it.
    assert payment.checkout_session.status == CheckoutSession.Status.PENDING

    with pytest.raises(CheckoutSessionClosed):
        finalize_payment(payment, {"amount": int(payment.amount * 100)})

    payment.refresh_from_db()
    assert payment.status == Payment.Status.PENDING


@pytest.mark.django_db
def test_finalize_payment_locks_checkout_session_row():
    order = OrderFactory()
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.checkout_session.buyer,
        amount=order.total_amount,
    )

    with CaptureQueriesContext(connection) as queries:
        finalize_payment(payment, {"amount": int(payment.amount * 100)})

    locked_session_queries = [
        query["sql"]
        for query in queries.captured_queries
        if "checkout_sessions" in query["sql"] and "FOR UPDATE" in query["sql"]
    ]
    assert locked_session_queries, "finalize_payment must lock the checkout session row"


@pytest.mark.django_db
def test_checkout_expiry_periodic_task_is_registered():
    task = PeriodicTask.objects.get(
        name="expire-checkout-sessions-every-minute"
    )
    assert task.task == "apps.commerce.tasks.expire_checkout_sessions_task"
    assert task.enabled is True
