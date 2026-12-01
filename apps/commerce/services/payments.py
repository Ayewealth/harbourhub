import logging
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.financials.services import accrue_earning, money
from apps.listings.inventory import InsufficientStock, decrement_stock
from apps.notifications.utils import notify_order_paid

from ..models import CheckoutSession, Order, OrderActivity, Payment
from .gateway_response import replace_gateway_response

logger = logging.getLogger(__name__)


class PaymentAmountMismatch(ValueError):
    pass


class CheckoutSessionClosed(ValueError):
    """A successful charge arrived after the session expired or was cancelled."""


class StockUnavailableAtPayment(ValueError):
    """Stock ran out between checkout and the successful charge."""


def _normalise_payload(payload: dict) -> dict:
    if isinstance(payload, dict) and "data" in payload and isinstance(payload["data"], dict):
        return payload["data"]
    return payload or {}


@transaction.atomic
def finalize_payment(payment, gateway_payload: dict):
    """The only function allowed to mark a payment successful.

    Returns True when this call performed the transition, False when the payment
    was already successful.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if payment.status == Payment.Status.SUCCESS:
        return False

    # Lock the session row so an expiry that holds the lock must commit before
    # this charge is judged; never trust a stale cached relation here.
    checkout_session = None
    if payment.checkout_session_id is not None:
        checkout_session = CheckoutSession.objects.select_for_update().get(
            pk=payment.checkout_session_id
        )
    if checkout_session and checkout_session.status in (
        CheckoutSession.Status.EXPIRED,
        CheckoutSession.Status.CANCELLED,
    ):
        raise CheckoutSessionClosed(
            f"Payment {payment.reference} arrived after checkout session "
            f"{checkout_session.pk} was {checkout_session.status}."
        )

    payload = _normalise_payload(gateway_payload)
    gateway_amount = payload.get("amount")
    if gateway_amount not in (None, 0, "0"):
        expected = int(money(payment.amount) * 100)
        if int(gateway_amount) != expected:
            raise PaymentAmountMismatch(
                f"Gateway amount {gateway_amount} != expected {expected} "
                f"for {payment.reference}"
            )

    payment.status = Payment.Status.SUCCESS
    payment.paid_at = timezone.now()
    replace_gateway_response(payment, gateway_payload or {})
    payment.save(update_fields=["status", "paid_at", "gateway_response"])

    if checkout_session:
        pending_orders = [
            order
            for order in checkout_session.orders.select_for_update().order_by("pk")
            if order.status == Order.Status.PENDING_PAYMENT
        ]
        if not pending_orders:
            # Nothing left to fulfil (orders were cancelled by a failed
            # settlement, a seller or an expiry): the charge must be refunded,
            # never recorded as a successful sale.
            raise CheckoutSessionClosed(
                f"Payment {payment.reference} arrived but checkout session "
                f"{checkout_session.pk} has no orders awaiting payment."
            )

        # Decrement stock in one deterministic order across the whole session
        # (listing id), so concurrent sessions sharing listings cannot
        # deadlock by locking the same rows in opposite orders.
        buy_items_by_order = {}
        for order in pending_orders:
            buy_items_by_order[order.pk] = list(
                order.items.filter(purchase_type=Order.OrderType.BUY)
                .exclude(listing__isnull=True)
                .select_related("listing")
            )
        all_buy_items = sorted(
            (item for items in buy_items_by_order.values() for item in items),
            key=lambda item: (item.listing_id, item.pk),
        )
        for buy_item in all_buy_items:
            try:
                decrement_stock(buy_item.listing, buy_item.quantity)
            except InsufficientStock as exc:
                raise StockUnavailableAtPayment(str(exc)) from exc
            buy_item.stock_decremented = True
            buy_item.save(update_fields=["stock_decremented"])

        for order in pending_orders:
            # Snapshot the commission now: the store rate may change later and
            # must never rewrite the history of a completed sale.
            rate = order.store.commission_rate
            order.commission_rate = rate
            order.commission_amount = money(
                (order.subtotal or Decimal("0.00")) * rate / Decimal("100")
            )
            order.status = Order.Status.PAID
            order.save(
                update_fields=[
                    "status",
                    "commission_rate",
                    "commission_amount",
                ]
            )

            transaction.on_commit(
                lambda order=order: notify_order_paid(order))
            OrderActivity.objects.create(
                order=order,
                event_type=OrderActivity.EventType.PAYMENT_CONFIRMED,
                message="Payment confirmed.",
            )
            accrue_earning(order)

    if checkout_session is not None:
        checkout_session.status = CheckoutSession.Status.PAID
        checkout_session.paid_at = timezone.now()
        checkout_session.save(update_fields=["status", "paid_at"])

    extension = getattr(payment, "rental_extension", None)
    if extension is not None:
        from .rental import apply_rental_extension

        apply_rental_extension(extension)

    return True
