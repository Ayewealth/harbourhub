from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class QuoteRequest(models.Model):
    """Request-a-quote flow (listing + vendor context, date-range friendly)."""

    class PurchaseType(models.TextChoices):
        BUY = "buy", _("Buy")
        RENT = "rent", _("Rent")

    class DurationBucket(models.TextChoices):
        D1_50 = "1_50_days", _("1 – 50 days")
        D50_100 = "50_100_days", _("50 – 100 days")
        D100_150 = "100_150_days", _("100 – 150 days")

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        RESPONDED = "responded", _("Responded")
        CANCELLED = "cancelled", _("Cancelled")
        CONVERTED = "converted", _("Converted to order")

    listing = models.ForeignKey(
        "listings.Listing",
        on_delete=models.CASCADE,
        related_name="quote_requests",
    )
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="quote_requests",
    )
    store = models.ForeignKey(
        "store.Store",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_requests",
        help_text=_("Vendor store receiving the quote"),
    )
    purchase_type = models.CharField(
        max_length=10,
        choices=PurchaseType.choices,
    )
    quantity = models.PositiveIntegerField(default=1)
    duration_bucket = models.CharField(
        max_length=32,
        choices=DurationBucket.choices,
        blank=True,
    )
    preferred_delivery_date = models.DateField(null=True, blank=True)
    duration_days = models.PositiveIntegerField(null=True, blank=True)
    delivery_location = models.CharField(max_length=500, blank=True)
    notes = models.TextField(blank=True)
    standard_price = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_("Standard calculated price before adjustments"),
    )
    adjustments = models.JSONField(
        default=list,
        blank=True,
        help_text=_("List of adjustments (name, amount, type: addition|subtraction)"),
    )
    delivery_detail = models.ForeignKey(
        "accounts.DeliveryDetail",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quote_requests",
    )
    vendor_notes = models.TextField(
        blank=True,
        help_text=_("Additional notes from the vendor to the buyer"),
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "quote_requests"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "-created_at"]),
        ]

    def __str__(self):
        return f"Quote {self.pk} for listing {self.listing_id}"

    @property
    def total_quote_price(self):
        if self.standard_price is None:
            return None
        from decimal import Decimal, InvalidOperation
        total = Decimal(str(self.standard_price))
        for adj in self.adjustments:
            if not isinstance(adj, dict):
                continue
            try:
                amt_str = str(adj.get('amount', 0)).strip()
                if not amt_str:
                    continue
                amt = Decimal(amt_str)
                adj_type = adj.get('type')
                if adj_type == 'addition':
                    total += amt
                elif adj_type == 'subtraction':
                    total -= amt
            except (ValueError, TypeError, InvalidOperation):
                pass
        return total



class CheckoutSession(models.Model):
    """A single checkout session that may span multiple vendors."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"
        CANCELLED = "cancelled", "Cancelled"
        EXPIRED = "expired", "Expired"

    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="checkout_sessions",
    )
    total_amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "checkout_sessions"

class Order(models.Model):
    """Orders used for marketplace breakdown (buy / hire / lease)."""

    class OrderType(models.TextChoices):
        BUY = "buy", _("Buy transaction")
        HIRE = "hire", _("Hire booking")
        LEASE = "lease", _("Lease contract")

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        PENDING_PAYMENT = "pending_payment", _("Pending payment")
        PAID = "paid", _("Paid")
        ORDER_CONFIRMED = "order_confirmed", _("Order Confirmed")
        ITEM_DISPATCHED = "item_dispatched", _("Item Dispatched")
        IN_TRANSIT = "in_transit", _("In Transit")
        DELIVERED = "delivered", _("Delivered")
        ACTIVE_HIRE = "active_hire", _("Active Hire")
        HIRE_ENDED = "hire_ended", _("Hire Ended")
        ITEM_RETURNED = "item_returned", _("Item Returned")
        FULFILLED = "fulfilled", _("Fulfilled")
        CANCELLED = "cancelled", _("Cancelled")

    order_number = models.CharField(max_length=40, unique=True, db_index=True)
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="orders_as_buyer",
    )
    seller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="orders_as_seller",
    )
    store = models.ForeignKey(
        "store.Store",
        on_delete=models.PROTECT,
        null=False,
        related_name="orders",
    )
    checkout_session = models.ForeignKey(
        CheckoutSession,
        on_delete=models.CASCADE,
        related_name="orders",
        null=True,
        blank=True,
    )
    currency = models.CharField(max_length=3, default="USD")
    total_amount = models.DecimalField(max_digits=14, decimal_places=2)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    placed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    extra = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Delivery info
    delivery_address = models.TextField(blank=True)
    delivery_contact_name = models.CharField(max_length=100, blank=True)
    delivery_contact_phone = models.CharField(max_length=30, blank=True)
    delivery_carrier = models.CharField(max_length=100, blank=True)
    tracking_id = models.CharField(max_length=100, blank=True)
    expected_delivery_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date the seller expects the buyer to receive the item.",
    )

    # Escrow
    escrow_fee = models.DecimalField(
        max_digits=14, decimal_places=2, default=0)
    subtotal = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True)
    delivery_fee = models.DecimalField(
        max_digits=14, decimal_places=2, default=0)

    # Commission snapshot. commission_amount is platform revenue for this order.
    commission_rate = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("0.00")
    )
    commission_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )

    # Lifecycle audit timestamps.
    shipped_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)

    @property
    def listing(self):
        first_item = self.items.first()
        return first_item.listing if first_item else None

    @property
    def item(self):
        """The single item of this order (P2 grain)."""
        return self.items.first()

    @property
    def purchase_type(self):
        item = self.item
        return item.purchase_type if item else None




    class Meta:
        db_table = "commerce_orders"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["store", "status", "-created_at"]),
            models.Index(fields=["seller", "status", "-created_at"]),
            models.Index(fields=["buyer", "-created_at"]),
        ]

    def __str__(self):
        return self.order_number


class OrderItem(models.Model):
    """Individual item within a vendor order."""
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items')
    listing = models.ForeignKey('listings.Listing', on_delete=models.SET_NULL, null=True, related_name='order_items')
    quote_request = models.ForeignKey('commerce.QuoteRequest', on_delete=models.SET_NULL, null=True, blank=True)
    purchase_type = models.CharField(max_length=16, choices=Order.OrderType.choices)
    quantity = models.PositiveIntegerField(default=1)
    stock_decremented = models.BooleanField(default=False)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    original_currency = models.CharField(max_length=3, default="NGN")
    original_unit_price = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    exchange_rate = models.DecimalField(
        max_digits=18,
        decimal_places=8,
        default=Decimal("1.00000000"),
        help_text="NGN per unit of original_currency at checkout",
    )
    delivery_detail = models.ForeignKey('accounts.DeliveryDetail', on_delete=models.SET_NULL, null=True, blank=True)
    
    duration_days = models.PositiveIntegerField(null=True, blank=True)
    rental_start_date = models.DateField(null=True, blank=True)
    rental_end_date = models.DateField(null=True, blank=True)
    pickup_scheduled_date = models.DateField(null=True, blank=True)

    class Meta:
        db_table = "commerce_order_items"
        indexes = [
            models.Index(fields=["order", "purchase_type"]),
        ]

    @property
    def rental_days_total(self):
        if self.rental_start_date and self.rental_end_date:
            return (self.rental_end_date - self.rental_start_date).days
        return None

    @property
    def rental_days_elapsed(self):
        if not self.rental_start_date:
            return None
        from django.utils import timezone
        today = timezone.now().date()
        elapsed = (today - self.rental_start_date).days
        return min(elapsed, self.rental_days_total or elapsed)

    @property
    def rental_progress_percentage(self):
        total = self.rental_days_total
        elapsed = self.rental_days_elapsed
        if total and elapsed is not None:
            return round((elapsed / total) * 100, 1)
        return 0

    @property
    def subtotal(self):
        if self.purchase_type in [Order.OrderType.HIRE, Order.OrderType.LEASE]:
            return self.unit_price * self.quantity * (self.duration_days or 1)
        return self.unit_price * self.quantity


class OrderActivity(models.Model):
    """Timeline events for an order."""

    class EventType(models.TextChoices):
        # Existing choices
        ORDER_PLACED = 'order_placed', _('Order Placed')
        PAYMENT_CONFIRMED = 'payment_confirmed', _('Payment Confirmed')
        RENTAL_APPROVED = 'rental_approved', _('Rental Approved')
        READY_FOR_DISPATCH = 'ready_for_dispatch', _('Ready for Dispatch')
        SHIPPED = 'shipped', _('Shipped')
        IN_TRANSIT = 'in_transit', _('In Transit')
        DELIVERED = 'delivered', _('Delivered')
        RENTAL_PERIOD_ACTIVE = 'rental_period_active', _('Rental Period Active')
        RENTAL_PERIOD_ENDING = 'rental_period_ending', _('Rental Period Ending Soon')
        RENTAL_EXTENDED = 'rental_extended', _('Rental Extended')
        EQUIPMENT_COLLECTED = 'equipment_collected', _('Equipment Collected')
        VENDOR_CONFIRMED_RETURN = 'vendor_confirmed_return', _('Vendor Confirmed Return')
        ORDER_COMPLETED = 'order_completed', _('Order Completed')
        ORDER_CANCELLED = 'order_cancelled', _('Order Cancelled')
        
        # New choices from Section 7.5
        PAYMENT_RECEIVED = 'payment_received', _('Payment Received')
        ORDER_CONFIRMED = 'order_confirmed', _('Order Confirmed')
        ITEM_DISPATCHED = 'item_dispatched', _('Item Dispatched')
        HIRE_STARTED = 'hire_started', _('Rental Started')
        HIRE_ENDED = 'hire_ended', _('Rental Ended')
        ITEM_RETURNED = 'item_returned', _('Item Returned')
        ORDER_FULFILLED = 'order_fulfilled', _('Order Fulfilled')
        DISPUTE_OPENED = 'dispute_opened', _('Dispute Opened')
        DISPUTE_RESOLVED = 'dispute_resolved', _('Dispute Resolved')
        ORDER_REFUNDED = 'order_refunded', _('Order Refunded')
        OTHER = 'other', _('Other Event')

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='activities'
    )
    event_type = models.CharField(max_length=50, choices=EventType.choices)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'order_activities'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.event_type} for order {self.order.order_number}"


class Cart(models.Model):
    """Shopping cart for a buyer."""
    buyer = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='cart'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'carts'

    def __str__(self):
        return f"Cart for {self.buyer.email}"

    @property
    def total(self):
        return sum(item.subtotal for item in self.items.all())

    @property
    def item_count(self):
        return self.items.count()


class CartItem(models.Model):
    """Individual item in a cart."""

    class PurchaseType(models.TextChoices):
        BUY = 'buy', _('Buy')
        RENT = 'rent', _('Rent')
        LEASE = 'lease', _('Lease')

    cart = models.ForeignKey(
        Cart,
        on_delete=models.CASCADE,
        related_name='items'
    )
    listing = models.ForeignKey(
        'listings.Listing',
        on_delete=models.CASCADE,
        related_name='cart_items'
    )
    store = models.ForeignKey(
        'store.Store',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='cart_items'
    )
    purchase_type = models.CharField(
        max_length=10,
        choices=PurchaseType.choices,
        default=PurchaseType.BUY
    )
    quantity = models.PositiveIntegerField(default=1)
    duration_days = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="For rent/lease orders"
    )
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    quote_request = models.ForeignKey(
        'QuoteRequest',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='cart_items',
    )
    delivery_detail = models.ForeignKey(
        'accounts.DeliveryDetail',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='cart_items'
    )
    locked_subtotal = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text=_("Locked contract price from a quote (bypasses unit_price × qty)"),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'cart_items'
        unique_together = [['cart', 'listing', 'purchase_type']]

    @property
    def subtotal(self):
        if self.locked_subtotal is not None:
            return self.locked_subtotal
        if self.purchase_type in [self.PurchaseType.RENT, self.PurchaseType.LEASE]:
            days = self.duration_days or 1
            return self.unit_price * self.quantity * days
        return self.unit_price * self.quantity

    def __str__(self):
        return f"{self.listing.title} in cart"


class Payment(models.Model):
    """Payment record linked to an order."""

    class Status(models.TextChoices):
        PENDING = 'pending', _('Pending')
        SUCCESS = 'success', _('Success')
        FAILED = 'failed', _('Failed')
        PARTIALLY_REFUNDED = 'partially_refunded', _('Partially refunded')
        REFUNDED = 'refunded', _('Refunded')

    class Gateway(models.TextChoices):
        PAYSTACK = 'paystack', _('Paystack')

    checkout_session = models.OneToOneField(
        'CheckoutSession',
        on_delete=models.CASCADE,
        related_name='payment',
        null=True, blank=True
    )
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='payments'
    )
    gateway = models.CharField(
        max_length=20,
        choices=Gateway.choices,
        default=Gateway.PAYSTACK
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default='USD')
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True
    )
    reference = models.CharField(
        max_length=100, unique=True,
        help_text="Paystack payment reference"
    )
    paystack_access_code = models.CharField(max_length=100, blank=True)
    authorization_url = models.URLField(blank=True)
    gateway_response = models.JSONField(default=dict, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'payments'
        ordering = ['-created_at']

    def __str__(self):
        return f"Payment {self.reference} - {self.status}"


class RentalExtension(models.Model):
    """A payable extension of one hire/lease item.

    The item's dates change only when the payment is finalised.
    """

    class Status(models.TextChoices):
        PENDING_PAYMENT = "pending_payment", _("Pending payment")
        PAID = "paid", _("Paid")
        CANCELLED = "cancelled", _("Cancelled")

    order_item = models.ForeignKey(
        OrderItem, on_delete=models.PROTECT, related_name="extensions"
    )
    additional_days = models.PositiveIntegerField()
    previous_end_date = models.DateField()
    new_end_date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="NGN")
    payment = models.OneToOneField(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rental_extension",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING_PAYMENT,
        db_index=True,
    )
    applied_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "rental_extensions"
        ordering = ["-created_at"]

    def __str__(self):
        return (
            f"Extension {self.additional_days}d for item "
            f"{self.order_item_id}"
        )


class WebhookEvent(models.Model):
    """Idempotency ledger for gateway webhooks."""

    class Status(models.TextChoices):
        PROCESSED = "processed", _("Processed")
        IGNORED = "ignored", _("Ignored")
        FAILED = "failed", _("Failed")

    provider = models.CharField(max_length=30, default="paystack")
    event_type = models.CharField(max_length=80)
    gateway_event_id = models.CharField(max_length=120)
    status = models.CharField(
        max_length=20, choices=Status.choices,
        default=Status.PROCESSED, db_index=True,
    )
    payload = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "webhook_events"
        unique_together = [("provider", "event_type", "gateway_event_id")]
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.provider}:{self.event_type}:{self.gateway_event_id}"


class Refund(models.Model):
    """A gateway refund against a payment."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PROCESSED = "processed", _("Processed")
        FAILED = "failed", _("Failed")

    payment = models.ForeignKey(
        Payment, on_delete=models.PROTECT, related_name="refunds")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="NGN")
    reason = models.TextField(blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices,
        default=Status.PENDING, db_index=True,
    )
    reference = models.CharField(max_length=100, unique=True, blank=True)
    gateway_response = models.JSONField(default=dict, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True,
    )
    processed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "refunds"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Refund {self.reference} - {self.amount} {self.currency}"


class Dispute(models.Model):
    """A dispute opened by a buyer against an order."""

    class Status(models.TextChoices):
        OPEN = 'open', _('Open')
        UNDER_REVIEW = 'under_review', _('Under Review')
        RESOLVED = 'resolved', _('Resolved (Funds Released)')
        REFUNDED = 'refunded', _('Refunded (Funds Returned)')
        CANCELLED = 'cancelled', _('Cancelled')

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='disputes'
    )
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='disputes_opened'
    )
    reason = models.CharField(max_length=255)
    description = models.TextField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True
    )
    resolution_notes = models.TextField(blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'disputes'
        ordering = ['-created_at']

    def __str__(self):
        return f"Dispute on {self.order.order_number} - {self.status}"
