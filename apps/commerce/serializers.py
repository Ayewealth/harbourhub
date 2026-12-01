import uuid
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from rest_framework import serializers

from drf_spectacular.utils import extend_schema_field, inline_serializer
from apps.core.currency import (
    CurrencyConverterMixin,
    CurrencyRateUnavailable,
    SUPPORTED_CURRENCIES,
    UnsupportedCurrency,
    convert_money,
    get_preferred_currency,
)
from apps.financials.services import money
from apps.listings.inventory import MAX_QUANTITY, guard_line_amount, validate_quantity
from apps.listings.models import Listing

from .models import Cart, CartItem, Order, OrderItem, OrderActivity, Payment, QuoteRequest


class QuoteRequestCreateSerializer(serializers.ModelSerializer):
    purchase_type = serializers.ChoiceField(
        choices=QuoteRequest.PurchaseType.choices
    )
    from apps.accounts.models import DeliveryDetail
    delivery_detail = serializers.PrimaryKeyRelatedField(
        queryset=DeliveryDetail.objects.all(), 
        required=False, 
        allow_null=True
    )

    class Meta:
        model = QuoteRequest
        fields = (
            "listing",
            "store",
            "purchase_type",
            "quantity",
            "duration_days",
            "preferred_delivery_date",
            "delivery_location",
            "delivery_detail",
            "notes",
        )
        extra_kwargs = {
            "quantity": {"min_value": 1, "max_value": MAX_QUANTITY},
        }

    def validate_listing(self, value):
        if value.status != Listing.Status.PUBLISHED:
            raise serializers.ValidationError("Listing must be published.")
        return value

    def validate(self, attrs):
        quantity = validate_quantity(
            attrs["listing"],
            attrs.get("quantity", 1),
            attrs.get("purchase_type"),
        )
        guard_line_amount(
            attrs["listing"],
            quantity,
            attrs.get("purchase_type"),
            attrs.get("duration_days"),
        )
        return attrs

    def create(self, validated_data):
        validated_data["buyer"] = self.context["request"].user
        return super().create(validated_data)


class QuoteRequestSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["standard_price", "total_quote_price"]
    total_quote_price = serializers.DecimalField(
        max_digits=14, decimal_places=2, read_only=True)
    listing_title = serializers.CharField(
        source="listing.title", read_only=True)
    buyer_email = serializers.EmailField(source="buyer.email", read_only=True)
    store_name = serializers.CharField(source="store.name", read_only=True)
    store_slug = serializers.CharField(source="store.slug", read_only=True)
    currency = serializers.CharField(source="listing.currency", read_only=True)
    delivery_detail_data = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = QuoteRequest
        fields = (
            "id",
            "listing",
            "listing_title",
            "buyer",
            "buyer_email",
            "store",
            "store_name",
            "store_slug",
            "purchase_type",
            "quantity",
            "duration_days",
            "preferred_delivery_date",
            "delivery_location",
            "delivery_detail",
            "delivery_detail_data",
            "notes",
            "standard_price",
            "adjustments",
            "total_quote_price",
            "vendor_notes",
            "currency",
            "status",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("buyer", "status", "created_at", "updated_at", "total_quote_price", "standard_price")
        extra_kwargs = {
            "quantity": {"min_value": 1, "max_value": MAX_QUANTITY},
        }

    @extend_schema_field(inline_serializer(name='QuoteDeliveryDetail', fields={'id': serializers.IntegerField(), 'contact_person': serializers.CharField(), 'address': serializers.CharField(), 'city': serializers.CharField(), 'state': serializers.CharField(), 'country': serializers.CharField(), 'phone': serializers.CharField()}))
    def get_delivery_detail_data(self, obj):
        if obj.delivery_detail:
            return {
                "id": obj.delivery_detail.id,
                "contact_person": obj.delivery_detail.contact_person,
                "address": obj.delivery_detail.address,
                "city": obj.delivery_detail.city,
                "state": obj.delivery_detail.state,
                "country": obj.delivery_detail.country,
                "phone": obj.delivery_detail.phone,
            }
        return None

    def to_representation(self, instance):
        ret = super().to_representation(instance)

        # ``super`` converted the headline amounts and set the display currency.
        target_curr = ret.get("currency", "USD")
        source_curr = (
            (instance.listing.currency or "USD").upper()
            if getattr(instance, "listing", None)
            else "USD"
        )

        if ret.get("adjustments"):
            new_adjustments = []
            for adj in ret["adjustments"]:
                if not isinstance(adj, dict) or "amount" not in adj:
                    new_adjustments.append(adj)
                    continue
                adj_copy = dict(adj)
                try:
                    adj_copy["amount"] = str(
                        convert_money(adj["amount"], source_curr, target_curr)
                    )
                    adj_copy["currency"] = target_curr
                except (
                    CurrencyRateUnavailable,
                    InvalidOperation,
                    TypeError,
                    ValueError,
                ):
                    # Keep the stored number and label it with its real
                    # currency instead of mislabelling it.
                    adj_copy["amount"] = str(adj["amount"])
                    adj_copy["currency"] = source_curr
                    ret["conversion_error"] = (
                        "Exchange rates are unavailable; adjustments are "
                        f"shown in {source_curr}."
                    )
                new_adjustments.append(adj_copy)
            ret["adjustments"] = new_adjustments

        return ret

    def validate(self, attrs):
        instance = self.instance
        listing = attrs.get("listing", getattr(instance, "listing", None))
        quantity = attrs.get("quantity", getattr(instance, "quantity", 1) or 1)
        purchase_type = attrs.get(
            "purchase_type", getattr(instance, "purchase_type", None)
        )
        quantity = validate_quantity(listing, quantity, purchase_type)
        duration_days = attrs.get(
            "duration_days", getattr(instance, "duration_days", None)
        ) or 1
        guard_line_amount(listing, quantity, purchase_type, duration_days)
        return attrs

    def update(self, instance, validated_data):
        listing = validated_data.get("listing", instance.listing)
        quantity = validated_data.get("quantity", instance.quantity) or 1
        duration_days = (
            validated_data.get("duration_days", instance.duration_days) or 1
        )
        purchase_type = validated_data.get("purchase_type", instance.purchase_type)

        base_price = listing.price or 0
        if purchase_type in ("rent", "lease"):
            instance.standard_price = money(base_price * quantity * duration_days)
        else:
            instance.standard_price = money(base_price * quantity)
        return super().update(instance, validated_data)


class QuoteRequestVendorUpdateSerializer(serializers.ModelSerializer):
    """Vendor-only update: counter-offer price and notes.

    Adjustment amounts carry a currency. Send ``currency`` once for the whole
    list, or ``currency`` on an individual adjustment to override it. The server
    converts each amount into the quote's currency (the listing currency) and
    keeps the number the vendor typed alongside it, so "100 Naira" can no longer
    be stored as "100 Dollars".

    If no currency is sent, amounts are treated as being in the currency the
    caller is shown (their preferred currency), because that is the number the
    seller typed. Older clients that never changed currency see the listing
    currency and are unaffected.
    """

    currency = serializers.CharField(
        write_only=True, required=False, allow_blank=False
    )

    class Meta:
        model = QuoteRequest
        fields = ("adjustments", "vendor_notes", "currency")

    def validate(self, attrs):
        validate_quantity(
            self.instance.listing,
            self.instance.quantity,
            self.instance.purchase_type,
        )

        adjustments = attrs.get("adjustments")
        if adjustments is None:
            return attrs

        if not isinstance(adjustments, list):
            raise serializers.ValidationError(
                {"adjustments": "Expected a list of adjustments."}
            )

        quote_currency = (
            (self.instance.listing.currency or "NGN").upper().strip()
        )
        request = self.context.get("request")
        requested_currency = attrs.pop("currency", None)
        typed_default_currency = (
            requested_currency
            or (get_preferred_currency(request) if request else None)
            or quote_currency
        ).upper().strip()
        if typed_default_currency not in SUPPORTED_CURRENCIES:
            raise serializers.ValidationError(
                {"currency": f"Unsupported currency: {typed_default_currency}."}
            )

        # A client that round-trips the stored list unchanged sends stored
        # amounts (already in the quote currency) without a currency field.
        # Those must not be converted a second time.
        stored_signatures = set()
        for stored in self.instance.adjustments or []:
            if isinstance(stored, dict):
                stored_signatures.add(
                    (
                        stored.get("name"),
                        stored.get("type"),
                        str(stored.get("amount")),
                    )
                )

        normalised = []
        for index, adjustment in enumerate(adjustments):
            if not isinstance(adjustment, dict):
                raise serializers.ValidationError(
                    {"adjustments": f"Adjustment {index} must be an object."}
                )

            raw_amount = adjustment.get("amount")
            if raw_amount in (None, ""):
                raise serializers.ValidationError(
                    {"adjustments": f"Adjustment {index} has no amount."}
                )
            try:
                amount = Decimal(str(raw_amount))
            except (InvalidOperation, TypeError, ValueError):
                raise serializers.ValidationError(
                    {"adjustments": f"Adjustment {index} amount is not a number."}
                )
            if amount < 0:
                raise serializers.ValidationError(
                    {"adjustments": f"Adjustment {index} amount cannot be negative."}
                )

            explicit_currency = (
                adjustment.get("currency") or requested_currency
            )
            if explicit_currency:
                entry_currency = explicit_currency.upper().strip()
            else:
                signature = (
                    adjustment.get("name"),
                    adjustment.get("type"),
                    str(raw_amount),
                )
                entry_currency = (
                    quote_currency
                    if signature in stored_signatures
                    else typed_default_currency
                )
            if entry_currency not in SUPPORTED_CURRENCIES:
                raise serializers.ValidationError(
                    {"adjustments": f"Adjustment {index} has an unsupported currency."}
                )

            try:
                # Keep more precision than cents: this value is converted again
                # when the buyer checks out, so 2dp here would compound error.
                converted = convert_money(
                    amount, entry_currency, quote_currency, decimals=6
                )
            except (UnsupportedCurrency, CurrencyRateUnavailable) as exc:
                raise serializers.ValidationError(
                    {"adjustments": f"Adjustment {index}: {exc}"}
                )

            item = dict(adjustment)
            item["amount"] = str(converted)
            item.pop("currency", None)
            if entry_currency != quote_currency:
                item["entered_amount"] = str(amount)
                item["entered_currency"] = entry_currency
            else:
                item.pop("entered_amount", None)
                item.pop("entered_currency", None)
            normalised.append(item)

        attrs["adjustments"] = normalised
        return attrs


class OrderActivitySerializer(serializers.ModelSerializer):
    event_type_display = serializers.CharField(
        source='get_event_type_display', read_only=True
    )

    class Meta:
        model = OrderActivity
        fields = (
            'id',
            'order',
            'event_type',
            'event_type_display',
            'message',
            'created_at',
        )
        read_only_fields = ('id', 'order', 'created_at')


class OrderItemSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["unit_price", "subtotal"]

    listing_title = serializers.CharField(source='listing.title', read_only=True)
    primary_image = serializers.SerializerMethodField()
    subtotal = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    delivery_detail_data = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = (
            'id', 'quote_request', 'listing', 'listing_title', 'primary_image', 
            'purchase_type', 'quantity', 'unit_price', 'subtotal',
            'rental_start_date', 'rental_end_date', 'duration_days', 'pickup_scheduled_date',
            'delivery_detail', 'delivery_detail_data'
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_primary_image(self, obj):
        if not obj.listing:
            return None
        # List views prefetch the primary images; fall back for detail views.
        prefetched = getattr(obj.listing, "primary_images", None)
        if prefetched is not None:
            primary = prefetched[0] if prefetched else None
        else:
            primary = obj.listing.images.filter(is_primary=True).first()
        if primary:
            request = self.context.get('request')
            return request.build_absolute_uri(primary.image.url) if request else primary.image.url
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_delivery_detail_data(self, obj):
        if obj.delivery_detail:
            return {
                "id": obj.delivery_detail.id,
                "contact_person": obj.delivery_detail.contact_person,
                "address": obj.delivery_detail.address,
                "city": obj.delivery_detail.city,
                "state": obj.delivery_detail.state,
                "phone": obj.delivery_detail.phone,
            }
        return None


class CheckoutSessionSummaryMixin:
    """Read-only checkout session summary shared by order serializers.

    Reads the select_related session and the ``session_order_count`` annotation
    (see ``with_checkout_session_summary``) so list pages stay free of N+1
    queries. Every value is null when the order has no checkout session.

    The session total and order count describe the buyer's whole checkout, so
    they are served only to the buyer and to staff; a seller sees null and never
    learns what the buyer spent with other vendors. The total is the amount
    Paystack charges, in ``checkout_session_currency`` (NGN); it is never
    converted to the caller's preferred currency.
    """

    def _can_see_session_totals(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return False
        return user.pk == obj.buyer_id or bool(user.is_staff)

    def _session(self, obj):
        if obj.checkout_session_id is None:
            return None
        return obj.checkout_session

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_checkout_session_status(self, obj):
        session = self._session(obj)
        return session.status if session else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_checkout_session_expires_at(self, obj):
        session = self._session(obj)
        if session is None or session.expires_at is None:
            return None
        return serializers.DateTimeField().to_representation(session.expires_at)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_checkout_session_total(self, obj):
        session = self._session(obj)
        if session is None or not self._can_see_session_totals(obj):
            return None
        return str(money(session.total_amount))

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_checkout_session_currency(self, obj):
        session = self._session(obj)
        if session is None or not self._can_see_session_totals(obj):
            return None
        return session.currency

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_checkout_session_order_count(self, obj):
        session = self._session(obj)
        if session is None or not self._can_see_session_totals(obj):
            return None
        annotated = getattr(obj, "session_order_count", None)
        if annotated is not None:
            return annotated
        return session.orders.count()


CHECKOUT_SESSION_SUMMARY_FIELDS = (
    "checkout_session_status",
    "checkout_session_expires_at",
    "checkout_session_total",
    "checkout_session_currency",
    "checkout_session_order_count",
)


class OrderSerializer(
    CheckoutSessionSummaryMixin, CurrencyConverterMixin, serializers.ModelSerializer
):
    monetary_fields = [
        "subtotal", "delivery_fee", "escrow_fee", "commission_amount",
        "total_amount",
    ]

    order_id = serializers.IntegerField(source="id", read_only=True)
    checkout_session_id = serializers.IntegerField(read_only=True, allow_null=True)
    checkout_session_status = serializers.SerializerMethodField()
    checkout_session_expires_at = serializers.SerializerMethodField()
    checkout_session_total = serializers.SerializerMethodField()
    checkout_session_currency = serializers.SerializerMethodField()
    checkout_session_order_count = serializers.SerializerMethodField()
    activities = OrderActivitySerializer(many=True, read_only=True)
    order_items = OrderItemSerializer(source='items', many=True, read_only=True)
    store_name = serializers.CharField(source="store.name", read_only=True)
    store_slug = serializers.CharField(source="store.slug", read_only=True)
    carrier = serializers.CharField(source="delivery_carrier", read_only=True)

    class Meta:
        model = Order
        fields = (
            "id",
            "order_id",
            "order_number",
            "checkout_session_id",
            *CHECKOUT_SESSION_SUMMARY_FIELDS,
            "buyer",
            "seller",
            "store",
            "store_name",
            "store_slug",
            "currency",
            "subtotal",
            "delivery_fee",
            "escrow_fee",
            "commission_rate",
            "commission_amount",
            "total_amount",
            "status",
            "placed_at",
            "tracking_id",
            "delivery_address",
            "delivery_contact_name",
            "delivery_contact_phone",
            "delivery_carrier",
            "expected_delivery_date",
            "carrier",
            "order_items",
            "activities",
            "extra",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id", "order_id", "order_number", "checkout_session_id",
            *CHECKOUT_SESSION_SUMMARY_FIELDS,
            "commission_rate", "commission_amount", "created_at", "updated_at",
        )


class OrderCreateSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["total_amount"]

    status = serializers.ChoiceField(
        choices=Order.Status.choices,
        required=False,
    )

    class Meta:
        model = Order
        fields = (
            "buyer",
            "seller",
            "store",
            "currency",
            "total_amount",
            "status",
            "placed_at",
            "extra",
        )

    def validate(self, attrs):
        # auto-set buyer from request
        attrs['buyer'] = self.context['request'].user

        # if created from a quote, validate it belongs to this buyer
        quote = attrs.get('quote_request')
        if quote and quote.buyer != attrs['buyer']:
            raise serializers.ValidationError("Quote does not belong to you.")
        return attrs

    def create(self, validated_data):
        validated_data.setdefault(
            "order_number", f"ORD-{uuid.uuid4().hex[:12].upper()}")
        if not validated_data.get("placed_at") and validated_data.get("status") not in (Order.Status.DRAFT,):
            validated_data["placed_at"] = timezone.now()
        return super().create(validated_data)


class CartItemSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["listing_price", "unit_price", "subtotal", "locked_subtotal"]

    listing_title = serializers.CharField(
        source='listing.title', read_only=True)
    listing_price = serializers.DecimalField(
        source='listing.price',
        max_digits=14, decimal_places=2,
        read_only=True
    )
    primary_image = serializers.SerializerMethodField()
    store_name = serializers.CharField(
        source='store.name', read_only=True)
    subtotal = serializers.DecimalField(
        max_digits=14, decimal_places=2,
        read_only=True
    )

    class Meta:
        model = CartItem
        fields = (
            'id', 'listing', 'listing_title', 'listing_price',
            'primary_image', 'store', 'store_name',
            'purchase_type', 'quantity', 'duration_days',
            'unit_price', 'subtotal', 'locked_subtotal', 'quote_request', 'delivery_detail', 'created_at',
        )
        read_only_fields = ('id', 'unit_price', 'subtotal', 'created_at')

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_primary_image(self, obj):
        primary = obj.listing.images.filter(is_primary=True).first()
        if primary:
            request = self.context.get('request')
            return request.build_absolute_uri(
                primary.image.url) if request else primary.image.url
        return None


class CartItemCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = CartItem
        fields = (
            'listing', 'purchase_type',
            'quantity', 'duration_days', 'delivery_detail',
        )
        extra_kwargs = {
            'quantity': {'min_value': 1, 'max_value': MAX_QUANTITY},
        }

    def validate_listing(self, value):
        from apps.listings.models import Listing
        if value.status != Listing.Status.PUBLISHED:
            raise serializers.ValidationError(
                "This listing is not available.")
        return value

    def validate(self, attrs):
        listing = attrs['listing']
        purchase_type = attrs.get('purchase_type', CartItem.PurchaseType.BUY)

        quantity = validate_quantity(
            listing, attrs.get('quantity', 1), purchase_type
        )
        guard_line_amount(
            listing, quantity, purchase_type, attrs.get('duration_days')
        )

        # Validate duration for rent/lease
        if purchase_type in [
            CartItem.PurchaseType.RENT,
            CartItem.PurchaseType.LEASE
        ] and not attrs.get('duration_days'):
            raise serializers.ValidationError(
                "duration_days is required for rent/lease.")

        delivery_detail = attrs.get('delivery_detail')
        if (
            delivery_detail is not None
            and delivery_detail.user_id != self.context['request'].user.id
        ):
            raise serializers.ValidationError(
                {'delivery_detail': 'Delivery address not found.'}
            )

        # Set unit price from listing
        attrs['unit_price'] = listing.price or 0
        attrs['store'] = listing.store
        return attrs

    def create(self, validated_data):
        cart = self.context['cart']
        listing = validated_data['listing']
        purchase_type = validated_data.get(
            'purchase_type', CartItem.PurchaseType.BUY)

        # Update if exists
        item, created = CartItem.objects.update_or_create(
            cart=cart,
            listing=listing,
            purchase_type=purchase_type,
            defaults={
                'quantity': validated_data.get('quantity', 1),
                'duration_days': validated_data.get('duration_days'),
                'unit_price': validated_data['unit_price'],
                'store': validated_data.get('store'),
                'delivery_detail': validated_data.get('delivery_detail'),
            }
        )
        return item


class CartSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)
    total = serializers.SerializerMethodField()
    item_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Cart
        fields = ('id', 'items', 'total', 'item_count', 'updated_at')

    @extend_schema_field(serializers.DecimalField(
        max_digits=14, decimal_places=2, allow_null=True))
    def get_total(self, obj):
        """Sum the cart in one currency.

        A cart can hold listings priced in different currencies; adding those
        raw numbers would be meaningless. Each line is converted from its
        listing currency into the caller's preferred currency.
        """
        request = self.context.get("request")
        target = get_preferred_currency(request)
        total = Decimal("0")
        for item in obj.items.all():
            source = (item.listing.currency or "USD").upper().strip()
            try:
                total += convert_money(item.subtotal, source, target)
            except (CurrencyRateUnavailable, InvalidOperation, TypeError, ValueError):
                return None
        return total

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        # ``total`` is already summed in the display currency, so its own
        # source currency is the same one it is displayed in.
        ret["source_currency"] = ret.get("currency")
        if ret.get("total") is None:
            ret["conversion_error"] = (
                "Exchange rates are unavailable; the cart total cannot be "
                "shown in a single currency."
            )
        return ret


class CheckoutSerializer(serializers.Serializer):
    """Converts cart items into an order and initiates payment."""
    cart_item_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="IDs of cart items to checkout"
    )
    payment_method = serializers.ChoiceField(
        choices=[('paystack', 'Paystack')],
        default='paystack'
    )
    terms_accepted = serializers.BooleanField()

    def validate_terms_accepted(self, value):
        if not value:
            raise serializers.ValidationError(
                "You must accept the terms and conditions.")
        return value

    def validate_cart_item_ids(self, value):
        if not value:
            raise serializers.ValidationError(
                "At least one cart item is required.")
        return value

    def validate(self, attrs):
        user = self.context['request'].user
        cart_item_ids = attrs['cart_item_ids']

        try:
            cart = Cart.objects.get(buyer=user)
        except Cart.DoesNotExist:
            raise serializers.ValidationError("Cart is empty.")

        items = cart.items.filter(
            id__in=cart_item_ids
        ).select_related('listing', 'store')

        if not items.exists():
            raise serializers.ValidationError(
                "No valid cart items found.")

        attrs['cart_items'] = items
        return attrs


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = (
            'id', 'checkout_session', 'amount', 'currency',
            'status', 'reference', 'authorization_url',
            'paid_at', 'created_at',
        )
        read_only_fields = fields


class DisputeSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = __import__('apps.commerce.models', fromlist=['Dispute']).Dispute
        fields = (
            'id', 'order', 'order_number', 'buyer', 'reason',
            'description', 'status', 'status_display',
            'resolution_notes', 'resolved_at', 'created_at',
            'updated_at'
        )
        read_only_fields = ('buyer', 'status', 'resolution_notes', 'resolved_at', 'created_at', 'updated_at')

    def create(self, validated_data):
        validated_data['buyer'] = self.context['request'].user
        return super().create(validated_data)


class DisputeResolutionSerializer(serializers.Serializer):
    """Admin-only: resolve, refund or cancel a dispute."""

    action = serializers.ChoiceField(choices=["resolve", "refund", "cancel"])
    resolution_notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs["action"] in ("resolve", "refund") and not attrs.get(
            "resolution_notes"
        ):
            raise serializers.ValidationError(
                {"resolution_notes": ["This field is required."]}
            )
        return attrs


class DisputeCancelSerializer(serializers.Serializer):
    """Buyer-only: cancel an open dispute."""

    resolution_notes = serializers.CharField(required=False, allow_blank=True)


# ─── Order Tracking & Timelines Serializers ──────────────────────────────────
from apps.core.currency import CurrencyConverterMixin


class OrderTrackingTimelineSerializer(serializers.ModelSerializer):
    event = serializers.CharField(source="event_type")
    label = serializers.CharField(source="get_event_type_display")
    description = serializers.CharField(source="message")
    actor = serializers.SerializerMethodField()
    actor_name = serializers.SerializerMethodField()
    timestamp = serializers.DateTimeField(source="created_at")
    is_current = serializers.SerializerMethodField()

    class Meta:
        model = OrderActivity
        fields = (
            "event",
            "label",
            "description",
            "actor",
            "actor_name",
            "timestamp",
            "is_current",
        )

    @extend_schema_field(serializers.CharField())
    def get_actor(self, obj):
        evt = obj.event_type
        if evt in ['order_placed', 'dispute_opened', 'item_returned']:
            return "buyer"
        elif evt in ['order_confirmed', 'item_dispatched', 'in_transit', 'delivered']:
            return "seller"
        elif evt in ['dispute_resolved', 'order_refunded']:
            return "admin"
        else:
            return "system"

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_actor_name(self, obj):
        actor = self.get_actor(obj)
        if actor == "buyer":
            return obj.order.buyer.full_name or obj.order.buyer.email
        elif actor == "seller":
            return obj.order.store.name if obj.order.store else (obj.order.seller.full_name or obj.order.seller.email)
        elif actor == "admin":
            return "Platform Admin"
        return None

    @extend_schema_field(serializers.BooleanField())
    def get_is_current(self, obj):
        # We set this dynamically in the view to true for the most recent timeline entry only
        return getattr(obj, "is_current", False)


class OrderTrackingDetailSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["total_amount", "subtotal", "delivery_fee", "escrow_fee"]

    order_id = serializers.IntegerField(source="id", read_only=True)
    listing_title = serializers.SerializerMethodField()
    buyer = serializers.SerializerMethodField()
    seller = serializers.SerializerMethodField()
    estimated_delivery = serializers.SerializerMethodField()
    dispute = serializers.SerializerMethodField()
    timeline = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = (
            "order_id",
            "order_number",
            "status",
            "listing_title",
            "buyer",
            "seller",
            "total_amount",
            "subtotal",
            "delivery_fee",
            "escrow_fee",
            "created_at",
            "estimated_delivery",
            "expected_delivery_date",
            "delivery_address",
            "delivery_contact_name",
            "delivery_contact_phone",
            "dispute",
            "timeline",
            "tracking_id",
            "delivery_carrier",
        )

    @extend_schema_field(serializers.CharField())
    def get_listing_title(self, obj):
        item = obj.items.select_related("listing").first()
        return item.listing.title if item and item.listing else ""

    @extend_schema_field(inline_serializer(name='OrderBuyer', fields={'name': serializers.CharField(), 'email': serializers.EmailField()}))
    def get_buyer(self, obj):
        return {
            "name": obj.buyer.full_name or obj.buyer.username,
            "email": obj.buyer.email
        }

    @extend_schema_field(inline_serializer(name='OrderSeller', fields={'name': serializers.CharField(), 'store_slug': serializers.CharField()}))
    def get_seller(self, obj):
        return {
            "name": obj.store.name if obj.store else (obj.seller.full_name or obj.seller.username),
            "store_slug": obj.store.slug if obj.store else ""
        }

    @extend_schema_field(inline_serializer(name='OrderDispute', fields={'id': serializers.IntegerField(), 'status': serializers.CharField(), 'opened_at': serializers.DateTimeField(allow_null=True)}, allow_null=True))
    def get_dispute(self, obj):
        disp = obj.disputes.first()
        if disp:
            return {
                "id": disp.id,
                "status": disp.status,
                "opened_at": disp.created_at
            }
        return None

    @extend_schema_field(OrderTrackingTimelineSerializer(many=True))
    def get_timeline(self, obj):
        activities = list(obj.activities.all().order_by("created_at"))
        if activities:
            # Mark the last one as current
            for act in activities:
                act.is_current = False
            activities[-1].is_current = True
        return OrderTrackingTimelineSerializer(activities, many=True).data

    @extend_schema_field(serializers.DateField(allow_null=True))
    def get_estimated_delivery(self, obj):
        """The seller's expected date when set, otherwise a 7-day estimate."""
        from datetime import timedelta
        if obj.expected_delivery_date:
            return obj.expected_delivery_date
        if obj.created_at:
            return (obj.created_at + timedelta(days=7)).date()
        return None


class AdminOrderTrackingSerializer(OrderTrackingDetailSerializer):
    escrow_status = serializers.SerializerMethodField()
    vendor_earning_status = serializers.SerializerMethodField()
    dispute_detail = serializers.SerializerMethodField()
    internal_notes = serializers.SerializerMethodField()

    class Meta(OrderTrackingDetailSerializer.Meta):
        fields = OrderTrackingDetailSerializer.Meta.fields + (
            "escrow_status",
            "vendor_earning_status",
            "dispute_detail",
            "internal_notes",
        )

    @extend_schema_field(serializers.CharField())
    def get_escrow_status(self, obj):
        disp = obj.disputes.first()
        if disp:
            if disp.status in ['resolved', 'refunded']:
                return "released"
            return "held"
        if obj.status == Order.Status.FULFILLED:
            return "released"
        return "held"

    @extend_schema_field(serializers.CharField())
    def get_vendor_earning_status(self, obj):
        if hasattr(obj, "earning"):
            return obj.earning.status
        return "pending"

    @extend_schema_field(inline_serializer(name='AdminDisputeDetail', fields={'id': serializers.IntegerField(), 'status': serializers.CharField(), 'reason': serializers.CharField(), 'opened_by': serializers.CharField(), 'opened_at': serializers.DateTimeField(), 'resolution': serializers.CharField(allow_null=True)}, allow_null=True))
    def get_dispute_detail(self, obj):
        disp = obj.disputes.first()
        if disp:
            return {
                "id": disp.id,
                "status": disp.status,
                "reason": disp.reason,
                "opened_by": disp.buyer.full_name or disp.buyer.email,
                "opened_at": disp.created_at,
                "resolution": disp.resolution_notes or None,
            }
        return None

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_internal_notes(self, obj):
        # Admin can add notes, let's return from disputes or order activities
        notes = []
        disp = obj.disputes.first()
        if disp and disp.resolution_notes:
            notes.append(f"Dispute resolution note: {disp.resolution_notes}")
        return notes


class OrderListTrackingSummarySerializer(
    CheckoutSessionSummaryMixin, serializers.ModelSerializer
):
    order_id = serializers.IntegerField(source="id", read_only=True)
    id = serializers.IntegerField(read_only=True)
    checkout_session_id = serializers.IntegerField(read_only=True, allow_null=True)
    checkout_session_status = serializers.SerializerMethodField()
    checkout_session_expires_at = serializers.SerializerMethodField()
    checkout_session_total = serializers.SerializerMethodField()
    checkout_session_currency = serializers.SerializerMethodField()
    checkout_session_order_count = serializers.SerializerMethodField()
    purchase_type = serializers.SerializerMethodField()
    listing_title = serializers.SerializerMethodField()
    seller_name = serializers.CharField(source="store.name", default="")
    buyer_name = serializers.CharField(source="buyer.full_name", default="")
    last_event = serializers.SerializerMethodField()
    last_event_at = serializers.SerializerMethodField()
    carrier = serializers.CharField(source="delivery_carrier", read_only=True)
    quantity = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = (
            "order_id",
            "id",
            "checkout_session_id",
            *CHECKOUT_SESSION_SUMMARY_FIELDS,
            "purchase_type",
            "order_number",
            "listing_title",
            "seller_name",
            "buyer_name",
            "status",
            "total_amount",
            "currency",
            "quantity",
            "last_event",
            "last_event_at",
            "created_at",
            "tracking_id",
            "delivery_carrier",
            "carrier",
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_purchase_type(self, obj):
        item = next(iter(obj.items.all()), None)
        return item.purchase_type if item else None

    @extend_schema_field(serializers.CharField())
    def get_listing_title(self, obj):
        # P2 changes the order grain; read through the (prefetched) items.
        item = next(iter(obj.items.all()), None)
        return item.listing.title if item and item.listing else ""

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_last_event(self, obj):
        activities = list(obj.activities.all())
        return activities[0].message if activities else "Order Placed"

    @extend_schema_field(serializers.IntegerField())
    def get_quantity(self, obj):
        # P2 grain is one item per order; sum anyway so multi-item rows stay correct.
        return sum(item.quantity for item in obj.items.all())

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_event_at(self, obj):
        activities = list(obj.activities.all())
        return activities[0].created_at if activities else obj.created_at

