from datetime import timedelta
from importlib import import_module

import pytest
from django.apps import apps as global_apps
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
def test_backfill_reconciles_paid_sessions_and_expires_stale_unpaid_ones():
    backfill_expiry = import_module(
        "apps.commerce.migrations.0017_backfill_checkout_session_expiry"
    ).backfill_expiry

    old = timezone.now() - timedelta(hours=2)
    paid_order = OrderFactory()
    paid_session = paid_order.checkout_session
    CheckoutSession.objects.filter(pk=paid_session.pk).update(
        created_at=old,
        expires_at=None,
        status=CheckoutSession.Status.PENDING,
    )
    paid_at = old + timedelta(minutes=5)
    PaymentFactory(
        checkout_session=paid_session,
        buyer=paid_session.buyer,
        amount=paid_order.total_amount,
        status=Payment.Status.SUCCESS,
        paid_at=paid_at,
    )

    stale_order = OrderFactory()
    stale_session = stale_order.checkout_session
    CheckoutSession.objects.filter(pk=stale_session.pk).update(
        created_at=old,
        expires_at=old + timedelta(minutes=30),
        status=CheckoutSession.Status.PENDING,
    )

    backfill_expiry(global_apps, None)

    paid_session.refresh_from_db()
    stale_session.refresh_from_db()
    paid_order.refresh_from_db()
    stale_order.refresh_from_db()

    assert paid_session.status == CheckoutSession.Status.PAID
    assert paid_session.paid_at == paid_at
    assert paid_session.expires_at == old + timedelta(minutes=30)
    assert paid_order.status == Order.Status.PENDING_PAYMENT

    assert stale_session.status == CheckoutSession.Status.EXPIRED
    assert stale_order.status == Order.Status.PENDING_PAYMENT


@pytest.mark.django_db
def test_checkout_expiry_periodic_task_is_registered():
    task = PeriodicTask.objects.get(
        name="expire-checkout-sessions-every-minute"
    )
    assert task.task == "apps.commerce.tasks.expire_checkout_sessions_task"
    assert task.enabled is True
