# apps/commerce/tasks.py
import logging
from django.utils import timezone
from celery import shared_task
from django.db import transaction
from apps.commerce.models import Order, OrderActivity
from apps.notifications.utils import dispatch_tracking_notification

logger = logging.getLogger(__name__)

@shared_task(name="apps.commerce.tasks.advance_rental_order_statuses_task")
def advance_rental_order_statuses_task():
    """
    Periodic task running hourly to auto-advance rental/lease orders statuses:
    1. Query all orders in 'paid' status where order_type is 'rental' or 'lease' and rental_start <= now.
       Advance status to 'active_hire', create OrderActivity, send notifications.
    2. Query all orders in 'hire_started' status where rental_end <= now.
       Advance status to 'hire_ended', create OrderActivity, notify stakeholders.
    """
    now = timezone.now().date()
    logger.info("Starting advance_rental_order_statuses_task for date: %s", now)

    # 1. Paid -> Hire Started
    paid_rentals = Order.objects.filter(
        items__purchase_type__in=[Order.OrderType.HIRE, Order.OrderType.LEASE],
        status=Order.Status.PAID,
        items__rental_start_date__lte=now
    ).distinct()
    for order in paid_rentals:
        try:
            with transaction.atomic():
                order.status = Order.Status.ACTIVE_HIRE
                order.save(update_fields=['status'])

                OrderActivity.objects.create(
                    order=order,
                    event_type=OrderActivity.EventType.HIRE_STARTED,
                    message="Rental/lease period has officially started."
                )
                dispatch_tracking_notification(OrderActivity.EventType.HIRE_STARTED, order)
                logger.info("Successfully advanced order %s to ACTIVE_HIRE.", order.order_number)
        except Exception as exc:
            logger.exception("Failed to advance order %s to ACTIVE_HIRE: %s", order.order_number, exc)

    # 2. Hire Started -> Hire Ended
    ended_rentals = Order.objects.filter(
        items__purchase_type__in=[Order.OrderType.HIRE, Order.OrderType.LEASE],
        status=Order.Status.ACTIVE_HIRE,
        items__rental_end_date__lte=now
    ).distinct()
    for order in ended_rentals:
        try:
            with transaction.atomic():
                order.status = Order.Status.HIRE_ENDED
                order.save(update_fields=['status'])

                OrderActivity.objects.create(
                    order=order,
                    event_type=OrderActivity.EventType.HIRE_ENDED,
                    message="Rental/lease period has officially ended. Please arrange item return."
                )
                dispatch_tracking_notification(OrderActivity.EventType.HIRE_ENDED, order)
                logger.info("Successfully advanced order %s to HIRE_ENDED.", order.order_number)
        except Exception as exc:
            logger.exception("Failed to advance order %s to HIRE_ENDED: %s", order.order_number, exc)


@shared_task(name="apps.commerce.tasks.reconcile_pending_payments_task")
def reconcile_pending_payments_task():
    """Safety net for lost webhooks. Never double-credits because finalize is idempotent."""
    from datetime import timedelta

    from apps.commerce.models import Payment
    from apps.commerce.paystack import verify_transaction
    from apps.commerce.services.payments import (
        CheckoutSessionClosed,
        StockUnavailableAtPayment,
        finalize_payment,
    )
    from apps.commerce.services.refunds import handle_payment_failure_after_charge

    now = timezone.now()
    # Give the webhook 10 minutes, and stop polling after 48 hours so abandoned
    # payments do not grow the per-run gateway calls without bound.
    cutoff = now - timedelta(minutes=10)
    oldest = now - timedelta(hours=48)
    reconciled = 0
    candidates = Payment.objects.filter(
        status=Payment.Status.PENDING,
        created_at__lt=cutoff,
        created_at__gte=oldest,
    ).select_related("checkout_session")

    for payment in candidates.iterator():
        data = verify_transaction(payment.reference)
        if not data or data.get("status") != "success":
            continue
        try:
            finalize_payment(payment, data)
        except (StockUnavailableAtPayment, CheckoutSessionClosed) as exc:
            handle_payment_failure_after_charge(payment, str(exc))
            continue
        reconciled += 1

    return reconciled


@shared_task(name="apps.commerce.tasks.expire_checkout_sessions_task")
def expire_checkout_sessions_task():
    """Expire stale checkout sessions and cancel their pending orders."""
    from apps.commerce.models import CheckoutSession, Order, Payment
    from apps.commerce.services.orders import transition
    from apps.notifications.utils import notify_order_cancelled

    now = timezone.now()
    stale = CheckoutSession.objects.filter(
        status=CheckoutSession.Status.PENDING,
        expires_at__lte=now,
    )

    with transaction.atomic():
        for session in stale.select_for_update():
            # A successful gateway charge must never be cancelled by expiry.
            if Payment.objects.filter(
                checkout_session=session, status=Payment.Status.SUCCESS
            ).exists():
                session.status = CheckoutSession.Status.PAID
                session.paid_at = now
                session.save(update_fields=["status", "paid_at"])
                continue

            session.status = CheckoutSession.Status.EXPIRED
            session.cancelled_at = now
            session.save(update_fields=["status", "cancelled_at"])

            for order in session.orders.filter(status=Order.Status.PENDING_PAYMENT):
                transition(
                    order,
                    "order_cancelled",
                    reason="Checkout session expired.",
                    message="Order cancelled because the checkout session expired.",
                )
                notify_order_cancelled(order, None)

