import logging
from typing import Optional

logger = logging.getLogger(__name__)


def create_notification(
    recipient,
    notification_type: str,
    title: str,
    message: str,
    priority: str = 'medium',
    action_url: str = '',
    action_label: str = '',
    related_object_type: str = '',
    related_object_id: Optional[int] = None,
):
    """
    Create a notification for a user.
    Safe to call anywhere — catches all exceptions so it
    never breaks the main flow.
    """
    try:
        from .models import Notification
        notif = Notification.objects.create(
            recipient=recipient,
            notification_type=notification_type,
            title=title,
            message=message,
            priority=priority,
            action_url=action_url,
            action_label=action_label,
            related_object_type=related_object_type,
            related_object_id=related_object_id,
        )

        # Queue the out-of-band channels. A dispatcher failure must never
        # break the business action that produced the notification.
        from .services import enqueue_deliveries
        enqueue_deliveries(notif)
        return notif
    except Exception as exc:
        logger.exception("Failed to create notification: %s", exc)
        return None


# ─── Convenience helpers ────────────────────────────────────────────────────

def notify_order_placed(order):
    """Notify vendor that a new order was placed."""
    create_notification(
        recipient=order.seller,
        notification_type='order_placed',
        title='New Order Received',
        message=(
            f"Order #{order.order_number} has been placed "
            f"for {order.items.first().listing.title if order.items.exists() and order.items.first().listing else 'your product'}."
        ),
        priority='high',
        action_url=f"/vendor/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )


def notify_order_paid(order):
    """Notify both buyer and vendor when payment is confirmed."""
    # Notify buyer
    create_notification(
        recipient=order.buyer,
        notification_type='payment_success',
        title='Payment Confirmed',
        message=(
            f"Your payment for order #{order.order_number} "
            f"was successful. Payment received. Funds are held by Harbour "
            f"Hub until the order is completed."
        ),
        priority='high',
        action_url=f"/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )
    # Notify vendor
    create_notification(
        recipient=order.seller,
        notification_type='order_paid',
        title='Payment Received',
        message=(
            f"Payment for order #{order.order_number} has been "
            f"confirmed. Please prepare the order for shipment."
        ),
        priority='high',
        action_url=f"/vendor/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )


def notify_order_shipped(order):
    """Notify buyer that order has been shipped."""
    create_notification(
        recipient=order.buyer,
        notification_type='order_shipped',
        title='Order Shipped',
        message=(
            f"Your order #{order.order_number} has been shipped. "
            f"Tracking ID: {order.tracking_id or 'Not available yet'}."
        ),
        priority='medium',
        action_url=f"/orders/{order.id}",
        action_label="Track Order",
        related_object_type='order',
        related_object_id=order.id,
    )


def notify_order_delivered(order):
    """Notify buyer that order has been delivered."""
    create_notification(
        recipient=order.buyer,
        notification_type='order_delivered',
        title='Order Delivered',
        message=(
            f"Your order #{order.order_number} has been delivered. "
            f"Please confirm receipt."
        ),
        priority='high',
        action_url=f"/orders/{order.id}",
        action_label="Confirm Delivery",
        related_object_type='order',
        related_object_id=order.id,
    )


def notify_order_cancelled(order, cancelled_by):
    """Notify both parties when an order is cancelled."""
    other = order.seller if cancelled_by == order.buyer else order.buyer
    create_notification(
        recipient=other,
        notification_type='order_cancelled',
        title='Order Cancelled',
        message=f"Order #{order.order_number} has been cancelled.",
        priority='high',
        action_url=f"/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )


def notify_order_cancelled_everyone(order, cancelled_by, cascade=True):
    """Notify the buyer and the seller of an order, except whoever cancelled it.

    Used when a session cascade cancels a sibling order: its seller never took
    any action and must be told, not only the buyer. ``cascade`` is False for
    the order the actor cancelled directly, which gets the normal wording; only
    sibling orders say they were cancelled because of another item.
    """
    if cascade:
        message = (
            f"Order #{order.order_number} has been cancelled because "
            "another item in the same checkout was cancelled."
        )
    else:
        message = f"Order #{order.order_number} has been cancelled."
    for recipient in (order.buyer, order.seller):
        if recipient is None or recipient == cancelled_by:
            continue
        create_notification(
            recipient=recipient,
            notification_type='order_cancelled',
            title='Order Cancelled',
            message=message,
            priority='high',
            action_url=f"/orders/{order.id}",
            action_label="View Order",
            related_object_type='order',
            related_object_id=order.id,
        )


def notify_quote_received(quote):
    """Notify vendor of new quote request."""
    create_notification(
        recipient=quote.listing.user,
        notification_type='quote_received',
        title='New Quote Request',
        message=(
            f"{quote.buyer.get_full_name() or quote.buyer.email} "
            f"requested a quote for {quote.listing.title}."
        ),
        priority='high',
        action_url=f"/vendor/quotes/{quote.id}",
        action_label="View Quote",
        related_object_type='quote',
        related_object_id=quote.id,
    )


def notify_quote_responded(quote):
    """Notify buyer that vendor responded to quote."""
    create_notification(
        recipient=quote.buyer,
        notification_type='quote_responded',
        title='Quote Response Received',
        message=(
            f"The vendor has responded to your quote request "
            f"for {quote.listing.title}."
        ),
        priority='high',
        action_url=f"/quotes/{quote.id}",
        action_label="View Quote",
        related_object_type='quote',
        related_object_id=quote.id,
    )


def notify_new_inquiry(inquiry):
    """Notify listing owner of new inquiry."""
    create_notification(
        recipient=inquiry.to_user,
        notification_type='new_inquiry',
        title='New Inquiry',
        message=(
            f"{inquiry.contact_name} sent an inquiry about "
            f"{inquiry.listing.title}."
        ),
        priority='medium',
        action_url=f"/inquiries/{inquiry.id}",
        action_label="View Inquiry",
        related_object_type='inquiry',
        related_object_id=inquiry.id,
    )


def notify_inquiry_replied(inquiry):
    """Notify inquirer that their inquiry was replied to."""
    create_notification(
        recipient=inquiry.from_user,
        notification_type='inquiry_replied',
        title='Inquiry Reply Received',
        message=(
            f"You have a new reply to your inquiry about "
            f"{inquiry.listing.title}."
        ),
        priority='medium',
        action_url=f"/inquiries/{inquiry.id}",
        action_label="View Reply",
        related_object_type='inquiry',
        related_object_id=inquiry.id,
    )


def notify_new_review(review, target_user):
    """Notify vendor/seller of a new review."""
    create_notification(
        recipient=target_user,
        notification_type='new_review',
        title='New Review',
        message=(
            f"You received a {review.rating}-star review."
        ),
        priority='low',
        related_object_type='review',
        related_object_id=review.id,
    )


def notify_payout_processed(payout):
    """Notify vendor that payout was processed."""
    create_notification(
        recipient=payout.vendor,
        notification_type='payout_processed',
        title='Payout Successful',
        message=(
            f"Your payout of {payout.currency} "
            f"{payout.amount:,.2f} has been processed successfully."
        ),
        priority='high',
        action_url="/financials/payouts",
        action_label="View Payouts",
        related_object_type='payout',
        related_object_id=payout.id,
    )


def notify_payout_failed(payout):
    """Notify vendor that payout failed."""
    create_notification(
        recipient=payout.vendor,
        notification_type='payout_failed',
        title='Payout Failed',
        message=(
            f"Your payout of {payout.currency} "
            f"{payout.amount:,.2f} failed. "
            f"Reason: {payout.failure_reason or 'Unknown error'}."
        ),
        priority='high',
        action_url="/financials/payouts",
        action_label="View Payouts",
        related_object_type='payout',
        related_object_id=payout.id,
    )


def notify_admin_payout_requested(payout):
    """Alert finance staff that a vendor has requested a payout."""
    for admin in _admin_recipients():
        create_notification(
            recipient=admin,
            notification_type='admin_payout_requested',
            title='Payout requested',
            message=(
                f"{payout.vendor.email} requested "
                f"{payout.currency} {payout.amount:,.2f} from "
                f"{payout.store.name} (reference {payout.reference})."
            ),
            priority='medium',
            action_url='/admin/payments',
            action_label='Review Payouts',
            related_object_type='payout',
            related_object_id=payout.id,
        )


def notify_admin_payout_failed(payout):
    """Alert finance staff that a payout did not complete."""
    for admin in _admin_recipients():
        create_notification(
            recipient=admin,
            notification_type='admin_payout_failed',
            title='Payout failed',
            message=(
                f"{payout.vendor.email} payout of "
                f"{payout.currency} {payout.amount:,.2f} for "
                f"{payout.store.name} failed: "
                f"{payout.failure_reason or 'Unknown error'}."
            ),
            priority='high',
            action_url='/admin/payments',
            action_label='Review Payouts',
            related_object_type='payout',
            related_object_id=payout.id,
        )


def _admin_recipients():
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    User = get_user_model()
    return User.objects.filter(
        Q(is_staff=True) | Q(role__in=['admin', 'super_admin']),
        is_active=True,
    ).distinct()


def notify_verification_approved(user):
    create_notification(
        recipient=user,
        notification_type='verification_approved',
        title='Verification Approved',
        message="Your account has been verified successfully.",
        priority='high',
        action_url="/store",
        action_label="View Store",
    )


def notify_verification_rejected(user, notes=''):
    create_notification(
        recipient=user,
        notification_type='verification_rejected',
        title='Verification Rejected',
        message=(
            f"Your verification request was rejected. "
            f"{f'Reason: {notes}' if notes else ''}"
        ),
        priority='high',
    )


def notify_rental_reminder(order, days_left: int):
    """Notify buyer that rental is ending soon."""
    create_notification(
        recipient=order.buyer,
        notification_type='rental_reminder',
        title='Rental Ending Soon',
        message=(
            f"Your rental for order #{order.order_number} "
            f"ends in {days_left} day(s). "
            f"Consider extending if needed."
        ),
        priority='high',
        action_url=f"/orders/{order.id}",
        action_label="Extend Rental",
        related_object_type='order',
        related_object_id=order.id,
    )


def notify_order_refunded(order, amount=None, reason=""):
    """Notify both sides that a refund has been processed."""
    amount_text = f" of {amount}" if amount is not None else ""
    reason_text = f" Reason: {reason}" if reason else ""

    create_notification(
        recipient=order.buyer,
        notification_type='order_refunded',
        title='Refund Processed',
        message=(
            f"A refund{amount_text} for order #{order.order_number} "
            f"has been processed.{reason_text}"
        ),
        priority='high',
        action_url=f"/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )
    create_notification(
        recipient=order.seller,
        notification_type='order_refunded',
        title='Order Refunded',
        message=(
            f"Order #{order.order_number} was refunded{amount_text} "
            f"to the buyer.{reason_text}"
        ),
        priority='high',
        action_url=f"/vendor/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )


def notify_rental_extended(order, item=None):
    """Notify both sides that a paid rental extension has been applied."""
    end_date = (
        item.rental_end_date
        if item is not None
        else order.items.order_by("-rental_end_date").values_list(
            "rental_end_date", flat=True
        ).first()
    )
    suffix = f" to {end_date}" if end_date else ""

    create_notification(
        recipient=order.buyer,
        notification_type='rental_extended',
        title='Rental Extended',
        message=(
            f"Your rental for order #{order.order_number} "
            f"has been extended{suffix}."
        ),
        priority='medium',
        action_url=f"/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )
    create_notification(
        recipient=order.seller,
        notification_type='rental_extended',
        title='Rental Extended',
        message=(
            f"Order #{order.order_number} was extended{suffix} "
            f"and the extension has been paid."
        ),
        priority='medium',
        action_url=f"/vendor/orders/{order.id}",
        action_label="View Order",
        related_object_type='order',
        related_object_id=order.id,
    )


def dispatch_tracking_notification(event_type: str, order):
    """
    Dispatch order tracking notifications to stakeholders according to Section 7.7 triggers.
    """
    from django.db.models import Q
    from django.contrib.auth import get_user_model
    User = get_user_model()

    buyer = order.buyer
    seller = order.seller or (order.store.user if order.store else None)

    # Resolve notification config
    notify_buyer = False
    notify_seller = False
    notify_admin = False

    title = f"Order #{order.order_number} Update"
    message = f"Your order status is now: {event_type.replace('_', ' ').title()}"

    if event_type == 'order_placed':
        notify_buyer = True
        notify_seller = True
        title = "Order Placed"
        message = f"Order #{order.order_number} has been placed successfully."
    elif event_type == 'payment_received':
        notify_buyer = True
        notify_seller = True
        title = "Payment Confirmed"
        message = f"Payment for order #{order.order_number} was successfully received."
    elif event_type == 'order_confirmed':
        notify_buyer = True
        title = "Order Confirmed"
        message = f"Your order #{order.order_number} has been confirmed by the seller."
    elif event_type == 'item_dispatched':
        notify_buyer = True
        title = "Item Dispatched"
        message = f"Your order #{order.order_number} has been dispatched."
    elif event_type == 'in_transit':
        notify_buyer = True
        title = "In Transit"
        message = f"Your order #{order.order_number} is in transit."
    elif event_type == 'delivered':
        notify_buyer = True
        notify_seller = True
        title = "Order Delivered"
        message = f"Order #{order.order_number} has been marked as delivered."
    elif event_type == 'order_fulfilled':
        notify_buyer = True
        notify_seller = True
        title = "Order Fulfilled"
        message = f"Order #{order.order_number} has been completed and marked as fulfilled."
    elif event_type == 'dispute_opened':
        notify_buyer = True
        notify_seller = True
        notify_admin = True
        title = "Dispute Opened"
        message = f"A dispute has been opened for order #{order.order_number}."
    elif event_type == 'dispute_resolved':
        notify_buyer = True
        notify_seller = True
        title = "Dispute Resolved"
        message = f"The dispute for order #{order.order_number} has been resolved."
    elif event_type == 'order_refunded':
        notify_buyer = True
        notify_seller = True
        title = "Order Refunded"
        message = f"Your order #{order.order_number} has been refunded."
    elif event_type == 'order_cancelled':
        notify_buyer = True
        notify_seller = True
        title = "Order Cancelled"
        message = f"Order #{order.order_number} has been cancelled."
    elif event_type == 'hire_started':
        notify_buyer = True
        notify_seller = True
        title = "Rental Period Started"
        message = f"The rental period for order #{order.order_number} has started."
    elif event_type == 'hire_ended':
        notify_buyer = True
        notify_seller = True
        title = "Rental Period Ended"
        message = f"The rental period for order #{order.order_number} has ended. Please arrange return."
    elif event_type == 'item_returned':
        notify_seller = True
        title = "Item Returned"
        message = f"The buyer has returned the item for order #{order.order_number}."

    # Send notifications
    if notify_buyer and buyer:
        create_notification(
            recipient=buyer,
            notification_type=event_type,
            title=title,
            message=message,
            priority='high',
            action_url=f"/orders/{order.id}/tracking",
            action_label="Track Order",
            related_object_type='order',
            related_object_id=order.id,
        )

    if notify_seller and seller:
        create_notification(
            recipient=seller,
            notification_type=event_type,
            title=title,
            message=message,
            priority='high',
            action_url=f"/vendor/orders/{order.id}/tracking",
            action_label="Track Order",
            related_object_type='order',
            related_object_id=order.id,
        )

    if notify_admin:
        # Get all admins
        admins = User.objects.filter(Q(role__in=['admin', 'super_admin']) | Q(is_staff=True))
        for adm in admins:
            create_notification(
                recipient=adm,
                notification_type=event_type,
                title=f"Admin: {title}",
                message=message,
                priority='high',
                action_url=f"/admin/orders/{order.id}/tracking",
                action_label="Review Order",
                related_object_type='order',
                related_object_id=order.id,
            )
