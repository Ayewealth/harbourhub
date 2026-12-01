import logging
import uuid
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.financials.services import money, reverse_earning_amount
from apps.notifications.utils import notify_order_refunded

from ..models import CheckoutSession, Dispute, Order, OrderActivity, Payment, Refund
from ..paystack import initiate_refund

logger = logging.getLogger(__name__)


SHIPPED_STATUSES = frozenset({
    Order.Status.ITEM_DISPATCHED,
    Order.Status.IN_TRANSIT,
    Order.Status.DELIVERED,
    Order.Status.ACTIVE_HIRE,
    Order.Status.HIRE_ENDED,
    Order.Status.ITEM_RETURNED,
    Order.Status.FULFILLED,
})


class RefundError(ValueError):
    pass


def request_refund(payment: Payment, amount, reason: str, actor) -> Refund:
    amount = money(amount)
    if amount <= 0:
        raise RefundError("Refund amount must be greater than zero.")
    if amount > payment.amount:
        raise RefundError("Refund amount exceeds payment amount.")
    if payment.status != Payment.Status.SUCCESS:
        raise RefundError("Only successful payments can be refunded.")

    data = initiate_refund(
        payment.reference,
        amount_kobo=int(amount * 100),
        reason=reason,
    )
    if data is None:
        raise RefundError("The payment gateway rejected the refund request.")

    refund = Refund.objects.create(
        payment=payment,
        amount=amount,
        currency=payment.currency,
        reason=reason,
        reference=data.get("reference") or f"RF-{uuid.uuid4().hex[:12].upper()}",
        gateway_response=data,
        requested_by=actor if getattr(actor, "is_authenticated", False) else None,
    )
    return refund


@transaction.atomic
def finalize_refund(refund: Refund, payload: dict | None = None):
    """Apply a gateway-confirmed refund exactly once, proportionally."""
    from apps.financials.models import VendorEarning

    refund = Refund.objects.select_for_update().get(pk=refund.pk)
    if refund.status == Refund.Status.PROCESSED:
        return refund

    payment = Payment.objects.select_for_update().get(pk=refund.payment_id)
    refund.status = Refund.Status.PROCESSED
    refund.processed_at = timezone.now()
    if payload:
        refund.gateway_response = payload
    refund.save(update_fields=["status", "processed_at", "gateway_response"])

    full_refund = refund.amount >= payment.amount
    payment.status = (
        Payment.Status.REFUNDED
        if full_refund
        else Payment.Status.PARTIALLY_REFUNDED
    )
    payment.save(update_fields=["status"])

    ratio = (
        Decimal("1")
        if payment.amount == 0
        else (refund.amount / payment.amount)
    )

    if payment.checkout_session_id:
        for order in payment.checkout_session.orders.select_for_update():
            earning = VendorEarning.objects.filter(order=order).first()
            if earning is not None:
                reverse_earning_amount(
                    earning,
                    money(earning.net_amount * ratio),
                    f"Refund {refund.reference} for order {order.order_number}",
                )

            if not full_refund:
                continue

            # Goods that already left the warehouse are not back on the shelf;
            # the seller restocks those manually once they are returned.
            shipped = order.status in SHIPPED_STATUSES
            order.status = Order.Status.CANCELLED
            order.cancelled_at = timezone.now()
            order.cancellation_reason = refund.reason
            order.save(
                update_fields=[
                    "status", "cancelled_at", "cancellation_reason"
                ]
            )

            if not shipped:
                from apps.listings.inventory import restore_order_stock

                restore_order_stock(order)

            dispute = (
                Dispute.objects.select_for_update()
                .filter(order=order)
                .first()
            )
            if dispute is not None and dispute.status in (
                Dispute.Status.OPEN,
                Dispute.Status.UNDER_REVIEW,
            ):
                dispute.status = Dispute.Status.REFUNDED
                dispute.resolved_at = timezone.now()
                dispute.resolution_notes = (
                    f"Refund {refund.reference} completed for "
                    f"{order.order_number}."
                )
                dispute.save(
                    update_fields=[
                        "status", "resolved_at", "resolution_notes"
                    ]
                )

            OrderActivity.objects.create(
                order=order,
                event_type=OrderActivity.EventType.ORDER_REFUNDED,
                message=f"Refunded: {refund.reason}",
            )
            transaction.on_commit(
                lambda order=order, refund=refund: notify_order_refunded(
                    order, refund.amount, refund.reason
                )
            )

    return refund


def _mark_deferred_refund_failed(refund_id, error):
    """Record an attempted-but-failed gateway refund without retrying it."""
    with transaction.atomic():
        refund = Refund.objects.select_for_update().filter(pk=refund_id).first()
        if refund is None or refund.status != Refund.Status.PENDING:
            return
        refund.status = Refund.Status.FAILED
        refund.gateway_response = {
            **(refund.gateway_response or {}),
            "status": "failed",
            "error": error,
            "gateway_call_attempted": True,
        }
        refund.save(update_fields=["status", "gateway_response"])


def _attempt_deferred_refund(refund_id, payment_id, reason):
    """Call Paystack after commit; the persisted Refund is the recovery signal."""
    try:
        with transaction.atomic():
            refund = Refund.objects.select_for_update().get(pk=refund_id)
            payment = Payment.objects.select_for_update().only("reference").get(
                pk=payment_id
            )
            if (
                refund.status != Refund.Status.PENDING
                or refund.gateway_response.get("gateway_call_attempted")
            ):
                return
            refund.gateway_response = {
                **(refund.gateway_response or {}),
                "gateway_call_attempted": True,
            }
            refund.save(update_fields=["gateway_response"])
            payment_reference = payment.reference
            amount_kobo = int(refund.amount * 100)
    except Refund.DoesNotExist:
        logger.error("Refund %s no longer exists; skipping gateway call", refund_id)
        return
    except Exception:
        logger.exception(
            "Could not record refund gateway attempt for refund %s", refund_id
        )
        return

    try:
        data = initiate_refund(
            payment_reference,
            amount_kobo=amount_kobo,
            reason=reason,
        )
    except Exception as exc:
        logger.exception("Refund gateway call failed for refund %s", refund_id)
        _mark_deferred_refund_failed(refund_id, f"{type(exc).__name__}: {exc}")
        return

    if data is None:
        message = "The payment gateway rejected the refund request."
        logger.error("Refund gateway call failed for refund %s: %s", refund_id, message)
        _mark_deferred_refund_failed(refund_id, message)
        return

    with transaction.atomic():
        refund = Refund.objects.select_for_update().get(pk=refund_id)
        if refund.status != Refund.Status.PENDING:
            return
        response = {
            **(refund.gateway_response or {}),
            **data,
            "gateway_call_attempted": True,
        }
        gateway_reference = str(data.get("reference") or "").strip()
        if gateway_reference and not Refund.objects.filter(
            reference=gateway_reference
        ).exclude(pk=refund.pk).exists():
            refund.reference = gateway_reference
        refund.gateway_response = response
        refund.save(update_fields=["reference", "gateway_response"])

        payment = Payment.objects.select_for_update().get(pk=payment_id)
        payment.gateway_response = {
            **(payment.gateway_response or {}),
            "refund_reference": refund.reference,
        }
        payment.save(update_fields=["gateway_response"])


@transaction.atomic
def handle_payment_failure_after_charge(payment, reason):
    """Record a refund locally, then request it only after the DB commits."""
    from apps.commerce.services.orders import transition
    from apps.notifications.utils import _admin_recipients, create_notification

    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if payment.refunds.exists():
        return True

    refund = Refund.objects.create(
        payment=payment,
        amount=money(payment.amount),
        currency=payment.currency,
        reason=reason,
        status=Refund.Status.PENDING,
        reference=f"RF-{uuid.uuid4().hex[:12].upper()}",
        gateway_response={
            "status": "pending",
            "gateway_call_attempted": False,
        },
        requested_by=None,
    )

    payment.status = Payment.Status.FAILED
    payment.gateway_response = {
        **(payment.gateway_response or {}),
        "settlement_failure_reason": reason,
        "refund_reference": refund.reference,
    }
    payment.save(update_fields=["status", "gateway_response"])

    # Close the session in the same transaction as the orders so a retry or a
    # second charge can never be accepted against a session that cannot settle.
    session = CheckoutSession.objects.select_for_update().get(
        pk=payment.checkout_session_id
    )
    if session.status == CheckoutSession.Status.PENDING:
        session.status = CheckoutSession.Status.CANCELLED
        session.cancelled_at = timezone.now()
        session.save(update_fields=["status", "cancelled_at"])

    for order in session.orders.filter(status=Order.Status.PENDING_PAYMENT):
        transition(
            order,
            "order_cancelled",
            reason=reason,
            message="Order cancelled because payment could not settle.",
        )

    for admin in _admin_recipients():
        create_notification(
            recipient=admin,
            notification_type="payment_failed",
            title="Payment failed after charge",
            message=(
                f"Payment {payment.reference} could not settle: {reason}. "
                f"A refund request was recorded (reference {refund.reference}) "
                "and must be verified with the gateway; the order was cancelled."
            ),
            priority="high",
            action_url="/admin/payments",
            related_object_type="payment",
            related_object_id=payment.id,
        )

    transaction.on_commit(
        lambda: _attempt_deferred_refund(refund.pk, payment.pk, reason)
    )
    return True
