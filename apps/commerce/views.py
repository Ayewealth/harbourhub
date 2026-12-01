import uuid
import logging

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from django.db import transaction
from django.db.models import Avg, Count, OuterRef, Prefetch, Q, Subquery
from django.utils.dateparse import parse_date, parse_datetime
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiExample, inline_serializer
from drf_spectacular.types import OpenApiTypes
from rest_framework import generics, permissions, status, exceptions, serializers
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.generics import get_object_or_404
from django.conf import settings
from django.utils import timezone

from apps.listings.models import ListingImage
from apps.commerce.paystack import (
    PaystackAmountLimitExceeded,
    initialize_transaction,
    max_transaction_kobo,
    verify_transaction,
)
from apps.admin_panel.auth import has_admin_module_permission, HasAdminModulePermission
from apps.admin_panel.constants import AdminModule
from apps.core.currency import (
    CurrencyRateUnavailable,
    SUPPORTED_CURRENCIES,
    UnsupportedCurrency,
    convert_money,
    convert_to_ngn,
    get_preferred_currency,
)
from apps.financials.services import money
from apps.notifications.utils import notify_order_cancelled, notify_order_cancelled_everyone, notify_order_placed, notify_order_shipped, notify_quote_received, notify_quote_responded
from apps.analytics.posthog_utils import (
    track_quote_requested, track_order_placed,
    track_item_added_to_cart
)


from .filters import OrderFilter, QuoteRequestFilter
from .models import (
    Cart,
    CartItem,
    Order,
    OrderActivity,
    OrderItem,
    Payment,
    QuoteRequest,
    Refund,
    Dispute,
    RentalExtension,
)
from .serializers import (
    CartItemCreateSerializer,
    CartItemSerializer,
    CartSerializer,
    CheckoutSerializer,
    OrderCreateSerializer,
    OrderSerializer,
    QuoteRequestCreateSerializer,
    QuoteRequestSerializer,
    OrderActivitySerializer,
    QuoteRequestVendorUpdateSerializer,
    DisputeSerializer,
    DisputeResolutionSerializer,
    DisputeCancelSerializer,
    OrderTrackingDetailSerializer,
    OrderListTrackingSummarySerializer,
)
from .services.orders import (
    InvalidTransition,
    buyer_confirm_receipt,
    transition,
)
from .services.delivery import calculate_delivery_fee
from .services.gateway_response import replace_gateway_response


# Cart purchase types use ``rent``; orders expose ``hire`` for the same thing.
PURCHASE_TYPE_MAP = {
    CartItem.PurchaseType.BUY: Order.OrderType.BUY,
    CartItem.PurchaseType.RENT: Order.OrderType.HIRE,
    CartItem.PurchaseType.LEASE: Order.OrderType.LEASE,
}

logger = logging.getLogger(__name__)

# Every field a seller may change after dispatch, mapped to its model field.
TRACKING_FIELD_MAP = {
    "tracking_id": "tracking_id",
    "carrier": "delivery_carrier",
    "delivery_carrier": "delivery_carrier",
    "expected_delivery_date": "expected_delivery_date",
    "delivery_address": "delivery_address",
    "delivery_contact_name": "delivery_contact_name",
    "delivery_contact_phone": "delivery_contact_phone",
}

# Character limits, so an overlong value is a 400 instead of a database error.
TRACKING_FIELD_LIMITS = {
    "tracking_id": (100, "tracking ID"),
    "delivery_carrier": (100, "carrier"),
    "delivery_contact_name": (100, "contact person"),
    "delivery_contact_phone": (30, "contact phone"),
}


def _parse_expected_date(raw):
    """Accept YYYY-MM-DD or a full ISO timestamp. Returns (date, error)."""
    if raw in (None, ""):
        return None, None
    text = str(raw).strip()
    parsed = parse_date(text)
    if parsed is None:
        timestamp = parse_datetime(text)
        if timestamp is not None:
            parsed = timestamp.date()
    if parsed is None:
        return None, "expected_delivery_date must be YYYY-MM-DD."
    return parsed, None


def resolve_order(pk_or_num, user, queryset=None):
    """Resolve an order by numeric id or order_number for the given user.

    An explicitly supplied queryset is already scoped by the caller; only the
    default lookup applies buyer/seller/store-user visibility filtering.
    """
    from django.db.models import Q

    if queryset is not None:
        base = queryset
    else:
        base = Order.objects.filter(
            Q(buyer=user) | Q(seller=user) | Q(store__user=user)
        )
    visible = base.distinct()
    if str(pk_or_num).isdigit():
        return get_object_or_404(visible, pk=int(pk_or_num))
    return get_object_or_404(visible, order_number=str(pk_or_num))


def validate_tracking_fields(data):
    """Validate the seller-editable delivery fields without changing anything."""
    if not hasattr(data, "keys"):
        return None

    for key, model_field in TRACKING_FIELD_MAP.items():
        if key not in data:
            continue
        raw = data.get(key)

        if model_field == "expected_delivery_date":
            _, error = _parse_expected_date(raw)
            if error:
                return error
            continue

        value = "" if raw is None else str(raw).strip()
        limit, label = TRACKING_FIELD_LIMITS.get(
            model_field, (None, model_field)
        )
        if limit is not None and len(value) > limit:
            return f"{label} must be {limit} characters or fewer."

    return None


def apply_tracking_fields(order, data):
    """Apply the seller-editable delivery fields present in ``data``.

    Returns ``(changed_fields, error)``. Nothing is written until the caller
    saves, and an invalid payload changes nothing.
    """
    changed = []
    if not hasattr(data, "keys"):
        return changed, None

    error = validate_tracking_fields(data)
    if error:
        return changed, error

    for key, model_field in TRACKING_FIELD_MAP.items():
        if key not in data:
            continue
        raw = data.get(key)

        if model_field == "expected_delivery_date":
            value, _ = _parse_expected_date(raw)
        else:
            value = "" if raw is None else str(raw).strip()

        if getattr(order, model_field) != value:
            setattr(order, model_field, value)
            if model_field not in changed:
                changed.append(model_field)

    if "delivery_carrier" in changed:
        if not isinstance(order.extra, dict):
            order.extra = {}
        if order.extra.get("carrier") != order.delivery_carrier:
            order.extra["carrier"] = order.delivery_carrier
            changed.append("extra")

    return changed, None


def paystack_limit_payload(amount_ngn, limit_kobo=None):
    """A 400 body that explains a Paystack per-transaction limit refusal."""
    limit_kobo = limit_kobo or max_transaction_kobo()
    limit_ngn = (Decimal(limit_kobo) / Decimal("100")).quantize(
        Decimal("0.01")
    )
    return {
        "error": (
            f"This payment of NGN {money(amount_ngn):,} exceeds the payment "
            f"gateway's per-transaction limit of NGN {limit_ngn:,}. "
            "Split the purchase into smaller payments or contact support to "
            "complete a bank transfer."
        ),
        "code": "payment_amount_exceeds_gateway_limit",
        "amount": str(money(amount_ngn)),
        "limit": str(limit_ngn),
        "currency": "NGN",
    }


def with_checkout_session_summary(queryset):
    """Join the session and count its orders once, for the summary fields."""
    sibling_count = (
        Order.objects.filter(checkout_session=OuterRef("checkout_session"))
        .order_by()
        .values("checkout_session")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return queryset.select_related("checkout_session").annotate(
        session_order_count=Subquery(sibling_count)
    )


def order_list_prefetches():
    """Eager-load every relation OrderSerializer walks on a list page."""
    return [
        "items__listing",
        "items__delivery_detail",
        Prefetch(
            "items__listing__images",
            queryset=ListingImage.objects.filter(is_primary=True).order_by(
                "sort_order", "id"),
            to_attr="primary_images",
        ),
        "activities",
    ]


@extend_schema_view(
    get=extend_schema(summary="List quote requests"),
    post=extend_schema(
        summary="Create quote request",
        examples=[
            OpenApiExample(
                "Buy quote request",
                value={
                    "listing": 104,
                    "store": 1,
                    "purchase_type": "buy",
                    "quantity": 2,
                    "preferred_delivery_date": "2026-04-30",
                    "delivery_location": "Port Harcourt, Rivers, Nigeria",
                    "notes": "Need urgent delivery and installation included."
                },
                request_only=True,
            ),
            OpenApiExample(
                "Rent quote request",
                value={
                    "listing": 104,
                    "store": 1,
                    "purchase_type": "rent",
                    "quantity": 1,
                    "duration_days": 65,
                    "preferred_delivery_date": "2026-05-05",
                    "delivery_location": "Abuja, FCT, Nigeria",
                    "notes": "Need it for a temporary project site."
                },
                request_only=True,
            ),
        ],
    ),
)
@extend_schema_view(
    post=extend_schema(operation_id="commerce_quotes_create"),
    get=extend_schema(operation_id="commerce_quotes_list"),
)
class QuoteRequestListCreateView(generics.ListCreateAPIView):
    filter_backends = [DjangoFilterBackend]
    filterset_class = QuoteRequestFilter

    def get_permissions(self):
        return [permissions.IsAuthenticated()]

    def get_serializer_class(self):
        if self.request.method == "POST":
            return QuoteRequestCreateSerializer
        return QuoteRequestSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return QuoteRequest.objects.none()
        user = self.request.user
        qs = QuoteRequest.objects.select_related(
            "listing", "buyer", "store"
        ).order_by("-created_at")
        if user.is_staff and self.request.query_params.get("all") == "true":
            return qs
        return qs.filter(Q(buyer=user) | Q(listing__user=user))

    def perform_create(self, serializer):
        listing = serializer.validated_data.get('listing')
        quantity = serializer.validated_data.get('quantity', 1)
        duration_days = serializer.validated_data.get('duration_days', 1) or 1
        
        base_price = listing.price or 0
        purchase_type = serializer.validated_data.get('purchase_type')
        if purchase_type in ['rent', 'lease']:
            standard_price = money(base_price * quantity * duration_days)
        else:
            standard_price = money(base_price * quantity)

        from apps.listings.inventory import guard_amount

        guard_amount(standard_price)
        quote = serializer.save(buyer=self.request.user, standard_price=standard_price)
        notify_quote_received(quote)
        track_quote_requested(self.request.user, quote)


@extend_schema_view(
    get=extend_schema(summary="Retrieve quote request"),
    patch=extend_schema(summary="Update quote request"),
    put=extend_schema(summary="Replace quote request"),
)
class QuoteRequestDetailView(generics.RetrieveUpdateAPIView):
    serializer_class = QuoteRequestSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = "pk"

    def get_queryset(self):
        user = self.request.user
        qs = QuoteRequest.objects.select_related("listing", "buyer", "store")
        if user.is_staff:
            return qs
        return qs.filter(Q(buyer=user) | Q(listing__user=user))


class QuoteRequestVendorUpdateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=QuoteRequestVendorUpdateSerializer,
        responses={200: QuoteRequestSerializer}
    )
    def patch(self, request, pk):
        quote = get_object_or_404(
            QuoteRequest,
            pk=pk,
            listing__user=request.user
        )

        serializer = QuoteRequestVendorUpdateSerializer(
            quote,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            QuoteRequestSerializer(
                quote, context={"request": request}
            ).data
        )


class QuoteRequestActionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    MESSAGES = {
        'cancel': 'Quote cancelled successfully',
        'decline': 'Quote declined successfully',
        'respond': 'Quote responded successfully',
        'convert': 'Quote converted successfully',
    }

    @extend_schema(
        summary="Quote action",
        operation_id="commerce_quote_action_post",
        request=None,
        examples=[
            OpenApiExample("Respond to quote", value={"action": "respond"}, request_only=True),
            OpenApiExample("Cancel quote", value={"action": "cancel"}, request_only=True),
            OpenApiExample("Convert quote", value={"action": "convert"}, request_only=True),
        ],
        responses={
            200: inline_serializer(name='QuoteActionResponse', fields={'message': serializers.CharField()}),
            400: inline_serializer(name='QuoteActionError', fields={'error': serializers.CharField()}),
            403: inline_serializer(name='QuoteActionForbidden', fields={'error': serializers.CharField()})
        }
    )
    def post(self, request, pk, action):
        qs = QuoteRequest.objects.filter(
            Q(buyer=request.user) | Q(listing__user=request.user)
        )
        quote = get_object_or_404(qs, pk=pk)

        if action == 'cancel':
            if request.user != quote.buyer:
                return Response({'error': 'Only buyer can cancel'}, status=403)
            if quote.status != QuoteRequest.Status.PENDING:
                return Response({'error': 'Only pending quotes can be cancelled'}, status=400)
            quote.status = QuoteRequest.Status.CANCELLED

        elif action == 'decline':
            if request.user != quote.buyer:
                return Response({'error': 'Only buyer can decline'}, status=403)
            if quote.status not in [QuoteRequest.Status.PENDING, QuoteRequest.Status.RESPONDED]:
                return Response({'error': 'Cannot decline this quote'}, status=400)
            quote.status = QuoteRequest.Status.CANCELLED

        elif action == 'respond':
            if request.user != quote.listing.user:
                return Response({'error': 'Only listing owner can respond'}, status=403)
            if quote.status != QuoteRequest.Status.PENDING:
                return Response({'error': 'Only pending quotes can be responded to'}, status=400)
            quote.status = QuoteRequest.Status.RESPONDED
            notify_quote_responded(quote)

        elif action == 'convert':
            if quote.status != QuoteRequest.Status.RESPONDED:
                return Response({'error': 'Only responded quotes can be converted'}, status=400)
            quote.status = QuoteRequest.Status.CONVERTED

        else:
            return Response({'error': 'Invalid action'}, status=400)

        quote.save(update_fields=['status'])
        return Response({'message': self.MESSAGES[action]})


class MoveQuoteToCartView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=inline_serializer(
            name='MoveQuoteToCartRequest',
            fields={'quoted_price': serializers.DecimalField(max_digits=14, decimal_places=2, required=False)}
        ),
        responses={
            200: inline_serializer(
                name='MoveQuoteToCartResponse',
                fields={
                    'message': serializers.CharField(),
                    'cart_item': inline_serializer(
                        name='MoveQuoteCartItem',
                        fields={
                            'listing': serializers.CharField(),
                            'quantity': serializers.IntegerField(),
                            'unit_price': serializers.CharField(),
                        }
                    )
                }
            )
        }
    )
    @transaction.atomic
    def post(self, request, pk):
        quote = get_object_or_404(
            QuoteRequest,
            pk=pk,
            buyer=request.user,
            status=QuoteRequest.Status.RESPONDED
        )

        cart, _ = Cart.objects.get_or_create(buyer=request.user)

        # The locked contract price is stored in the listing's currency. A
        # client may send it in the currency it displays, so convert explicitly
        # instead of treating 100 NGN as 100 USD.
        quote_currency = (quote.listing.currency or "NGN").upper().strip()
        total_price = quote.total_quote_price or quote.listing.price or Decimal("0")
        quoted_price = request.data.get('quoted_price')
        if quoted_price not in (None, ""):
            try:
                value = Decimal(str(quoted_price))
            except (InvalidOperation, TypeError, ValueError):
                return Response(
                    {'error': 'quoted_price must be a number.'}, status=400
                )
            if value <= 0:
                return Response(
                    {'error': 'quoted_price must be greater than zero.'},
                    status=400
                )
            source_currency = (
                request.data.get('currency')
                or get_preferred_currency(request)
                or quote_currency
            ).upper().strip()
            if source_currency not in SUPPORTED_CURRENCIES:
                return Response(
                    {'error': f'Unsupported currency: {source_currency}.'},
                    status=400,
                )
            try:
                total_price = convert_money(
                    value, source_currency, quote_currency
                )
            except (UnsupportedCurrency, CurrencyRateUnavailable) as exc:
                return Response({'error': str(exc)}, status=400)

        total_price = money(total_price)

        from apps.listings.inventory import validate_quantity

        validate_quantity(quote.listing, quote.quantity, quote.purchase_type)

        CartItem.objects.update_or_create(
            cart=cart,
            listing=quote.listing,
            purchase_type=quote.purchase_type,
            defaults={
                'quantity': quote.quantity,
                'unit_price': quote.listing.price,   # ← original listing price, not overwritten
                'store': quote.store,
                'duration_days': quote.duration_days,
                'quote_request': quote,
                'locked_subtotal': total_price,       # ← locked vendor contract price
            }
        )

        # Mark quote as converted
        quote.status = QuoteRequest.Status.CONVERTED
        quote.save(update_fields=['status'])

        return Response({
            'message': 'Quote moved to cart successfully.',
            'cart_item': {
                'listing': quote.listing.title,
                'quantity': quote.quantity,
                'unit_price': str(total_price),
            }
        })


@extend_schema_view(
    get=extend_schema(summary="List orders"),
    post=extend_schema(
        summary="Create order",
        examples=[
            OpenApiExample(
                "Create buy order",
                value={
                    "purchase_type": "buy",
                    "seller": 106,
                    "listing": 104,
                    "store": 1,
                    "currency": "NGN",
                    "total_amount": "4200000.00",
                    "status": "pending_payment",
                    "placed_at": "2026-04-20T10:00:00Z",
                    "quote_request": 12,
                    "extra": {
                        "delivery_address": "Port Harcourt, Rivers",
                        "payment_method": "bank_transfer"
                    }
                },
                request_only=True,
            ),
            OpenApiExample(
                "Create hire order",
                value={
                    "purchase_type": "hire",
                    "seller": 106,
                    "listing": 104,
                    "store": 1,
                    "currency": "NGN",
                    "total_amount": "850000.00",
                    "status": "draft",
                    "placed_at": None,
                    "quote_request": 15,
                    "extra": {
                        "hire_duration_days": 30,
                        "site_location": "Lagos"
                    }
                },
                request_only=True,
            ),
        ],
    ),
)
@extend_schema_view(
    post=extend_schema(operation_id="commerce_orders_create_new"),
    get=extend_schema(operation_id="commerce_orders_list"),
)
class OrderListCreateView(generics.ListCreateAPIView):
    filter_backends = [DjangoFilterBackend]
    filterset_class = OrderFilter
    permission_classes = [permissions.IsAuthenticated]

    def get_serializer_class(self):
        if self.request.method == "POST":
            return OrderCreateSerializer
        return OrderSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Order.objects.none()
        user = self.request.user
        qs = with_checkout_session_summary(Order.objects.select_related(
            "buyer", "seller", "store"
        )).prefetch_related(
            *order_list_prefetches()
        ).order_by("-created_at")
        if user.is_staff and self.request.query_params.get("all") == "true":
            return qs
        return qs.filter(Q(buyer=user) | Q(seller=user))


class OrderDetailView(generics.RetrieveAPIView):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Order.objects.none()
        user = self.request.user
        return with_checkout_session_summary(Order.objects.filter(
            Q(buyer=user) | Q(seller=user)
        ).select_related("buyer", "seller", "store"))

    def get_object(self):
        return resolve_order(
            self.kwargs["pk_or_num"], self.request.user, self.get_queryset()
        )

    @extend_schema(operation_id="commerce_orders_cancel_action_post", request=None, responses={200: inline_serializer(name='OrderCancelResponse', fields={'message': serializers.CharField()})})
    def post(self, request, pk_or_num=None):
        """Cancel an unpaid order, or request a refund for a paid one."""
        order = self.get_object()
        if request.user not in (order.buyer, order.seller):
            return Response({'error': 'Permission denied'}, status=403)

        if order.status in (Order.Status.DRAFT, Order.Status.PENDING_PAYMENT):
            if order.status == Order.Status.PENDING_PAYMENT and order.checkout_session_id:
                from apps.commerce.models import CheckoutSession

                with transaction.atomic():
                    # Lock the session row before its orders, matching the
                    # session -> orders order used by finalize_payment().
                    session = CheckoutSession.objects.select_for_update().get(
                        pk=order.checkout_session_id
                    )
                    if session.status == CheckoutSession.Status.PENDING:
                        siblings = list(
                            session.orders.select_for_update().filter(
                                status=Order.Status.PENDING_PAYMENT
                            )
                        )
                        for sibling in siblings:
                            cancelled = transition(
                                sibling,
                                "order_cancelled",
                                actor=request.user,
                                reason=(request.data.get("reason") or "").strip(),
                                message="Order cancelled because another item in the checkout was cancelled.",
                            )
                            transaction.on_commit(
                                lambda cancelled=cancelled, user=request.user,
                                origin=order:
                                    notify_order_cancelled_everyone(
                                        cancelled, cancelled_by=user,
                                        cascade=cancelled.pk != origin.pk,
                                    )
                            )
                        session.status = CheckoutSession.Status.CANCELLED
                        session.cancelled_at = timezone.now()
                        session.save(update_fields=["status", "cancelled_at"])
                        return Response({
                            'message': 'Order and checkout session cancelled successfully',
                        })
            # The re-locked session is no longer PENDING (or the atomic block
            # found nothing to do): cancel only this order.
            try:
                transition(
                    order,
                    "order_cancelled",
                    actor=request.user,
                    reason=(request.data.get("reason") or "").strip(),
                    message="Order has been cancelled.",
                )
            except InvalidTransition as exc:
                return Response({'error': str(exc)}, status=400)

            notify_order_cancelled(order, cancelled_by=request.user)
            return Response({'message': 'Order cancelled successfully'})

        if order.status != Order.Status.PAID:
            return Response(
                {'error': 'Order cannot be cancelled at this stage'}, status=400
            )

        if not order.checkout_session_id:
            return Response(
                {'error': 'No successful payment found for this order'}, status=400
            )
        payment = Payment.objects.filter(
            checkout_session=order.checkout_session,
            status=Payment.Status.SUCCESS,
        ).first()
        if payment is None:
            return Response(
                {'error': 'No successful payment found for this order'}, status=400
            )

        from .services.refunds import RefundError, request_refund
        reason = (request.data.get('reason') or 'Order cancelled by customer').strip()
        try:
            refund = request_refund(
                payment, payment.amount, reason, actor=request.user
            )
        except RefundError as exc:
            return Response({'error': str(exc)}, status=400)

        OrderActivity.objects.create(
            order=order,
            event_type=OrderActivity.EventType.ORDER_REFUNDED,
            message=f"Refund requested: {reason}.",
        )
        return Response(
            {
                'message': (
                    'Refund requested. The order will be cancelled once the '
                    'gateway confirms.'
                ),
                'refund_id': refund.id,
                'refund_status': refund.status,
            },
            status=202,
        )


@extend_schema_view(
    post=extend_schema(
        operation_id="commerce_order_cancel",
        request=None,
        responses={
            200: inline_serializer(
                name='OrderCancelSuccessResponse',
                fields={'message': serializers.CharField()},
            )
        },
    ),
)
class OrderCancelView(OrderDetailView):
    """Dedicated cancel route; shares the behaviour of ``OrderDetailView.post``."""


@extend_schema_view(
    post=extend_schema(
        summary="Legacy rental extension (per order)",
        description=(
            "Deprecated. Rentals are extended per item and require payment; "
            "this endpoint returns the correct item endpoint to use."
        ),
        request=None,
        responses={
            400: inline_serializer(
                name='LegacyExtendRentalError',
                fields={
                    'error': serializers.CharField(),
                    'item_id': serializers.IntegerField(),
                    'endpoint': serializers.CharField(),
                },
            ),
        },
    )
)
class OrderExtendRentalView(APIView):
    """Legacy per-order endpoint kept only to redirect clients."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk_or_num):
        order = resolve_order(
            pk_or_num, request.user, Order.objects.filter(buyer=request.user)
        )
        item = order.items.order_by("id").first()
        if item is None:
            return Response({"error": "Order has no item."}, status=400)
        return Response(
            {
                "error": (
                    "Rentals are extended per item and require payment. "
                    "Use the item endpoint."
                ),
                "item_id": item.id,
                "endpoint": (
                    f"/commerce/orders/{order.id}/items/{item.id}"
                    "/extend-rental/"
                ),
            },
            status=400,
        )


class OrderItemExtendRentalView(APIView):
    """Create a payable extension for one hire/lease item.

    The item's dates only move once the extension payment is confirmed.
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Extend one rental item (paid)",
        request=inline_serializer(
            name="OrderItemExtendRentalRequest",
            fields={
                "duration_days": serializers.IntegerField(
                    required=False,
                    help_text="Number of extra days",
                ),
                "new_end_date": serializers.DateField(
                    required=False,
                    help_text="Alternative: the new rental end date",
                ),
            },
        ),
        responses={
            201: inline_serializer(
                name='OrderItemExtendRentalResponse',
                fields={
                    'message': serializers.CharField(),
                    'extension_id': serializers.IntegerField(),
                    'amount': serializers.CharField(),
                    'authorization_url': serializers.CharField(),
                    'new_end_date': serializers.CharField(),
                },
            ),
            400: inline_serializer(
                name='OrderItemExtendRentalError',
                fields={'error': serializers.CharField()},
            ),
            502: inline_serializer(
                name='OrderItemExtendRentalGatewayError',
                fields={'error': serializers.CharField()},
            ),
        },
    )
    def post(self, request, pk_or_num, item_id):
        order = resolve_order(
            pk_or_num, request.user, Order.objects.filter(buyer=request.user)
        )
        item = get_object_or_404(
            OrderItem.objects.filter(
                pk=item_id,
                order=order,
                purchase_type__in=[
                    Order.OrderType.HIRE, Order.OrderType.LEASE
                ],
            )
        )

        if order.status not in (
            Order.Status.PAID,
            Order.Status.ORDER_CONFIRMED,
            Order.Status.ACTIVE_HIRE,
        ):
            return Response(
                {"error": "This order cannot be extended yet."}, status=400
            )

        if not item.rental_end_date:
            return Response(
                {"error": "This item has no rental end date."}, status=400
            )

        additional_days = request.data.get("duration_days")
        new_end_date = request.data.get("new_end_date")
        today = timezone.now().date()

        if additional_days:
            try:
                additional_days = int(additional_days)
            except (TypeError, ValueError):
                return Response(
                    {"error": "duration_days must be an integer"}, status=400
                )
            if additional_days <= 0:
                return Response(
                    {"error": "duration_days must be positive"}, status=400
                )
            parsed = item.rental_end_date + timedelta(days=additional_days)
        elif new_end_date:
            parsed = parse_date(new_end_date)
            if not parsed:
                return Response(
                    {"error": "Invalid date format. Use YYYY-MM-DD"},
                    status=400,
                )
            additional_days = (parsed - item.rental_end_date).days
            if additional_days <= 0:
                return Response(
                    {"error": "New end date must be after the current end date"},
                    status=400,
                )
        else:
            return Response(
                {"error": "duration_days or new_end_date is required"},
                status=400,
            )

        if parsed <= today:
            return Response(
                {"error": "The new end date must be in the future"},
                status=400,
            )

        amount = money(
            item.unit_price * item.quantity * additional_days
        )

        limit_kobo = max_transaction_kobo()
        if (Decimal(limit_kobo) / Decimal("100")) < amount:
            return Response(
                paystack_limit_payload(amount, limit_kobo),
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            extension = RentalExtension.objects.create(
                order_item=item,
                additional_days=additional_days,
                previous_end_date=item.rental_end_date,
                new_end_date=parsed,
                amount=amount,
                currency="NGN",
            )
            payment = Payment.objects.create(
                buyer=request.user,
                amount=amount,
                currency="NGN",
                reference=f"PAY-{uuid.uuid4().hex[:16].upper()}",
                status=Payment.Status.PENDING,
            )
            extension.payment = payment
            extension.save(update_fields=["payment"])

        try:
            data = initialize_transaction(
                email=request.user.email,
                amount_kobo=int(amount * 100),
                reference=payment.reference,
                metadata={"rental_extension_id": extension.id},
                callback_url=settings.PAYSTACK_CALLBACK_URL,
            )
            if not data:
                raise ValueError("Failed to initialize payment gateway")
        except PaystackAmountLimitExceeded as exc:
            payment.status = Payment.Status.FAILED
            payment.save(update_fields=["status"])
            extension.status = RentalExtension.Status.CANCELLED
            extension.save(update_fields=["status"])
            return Response(
                paystack_limit_payload(amount, getattr(exc, "limit_kobo", None)),
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            logger.exception("Rental extension payment failed: %s", exc)
            payment.status = Payment.Status.FAILED
            payment.save(update_fields=["status"])
            extension.status = RentalExtension.Status.CANCELLED
            extension.save(update_fields=["status"])
            return Response(
                {"error": "Payment gateway unavailable."}, status=502
            )

        payment.authorization_url = data.get("authorization_url", "")
        payment.paystack_access_code = data.get("access_code", "")
        replace_gateway_response(payment, data)
        payment.save(
            update_fields=[
                "authorization_url",
                "paystack_access_code",
                "gateway_response",
            ]
        )

        return Response(
            {
                "message": "Complete payment to extend the rental.",
                "extension_id": extension.id,
                "amount": str(amount),
                "authorization_url": payment.authorization_url,
                "new_end_date": str(parsed),
            },
            status=201,
        )


class OrderActivityListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = OrderActivitySerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return OrderActivity.objects.none()
        user = self.request.user
        queryset = Order.objects.filter(
            Q(buyer=user) | Q(seller=user) | Q(store__user=user)
        )
        if getattr(user, 'is_admin_user', False) or user.is_staff:
            queryset = Order.objects.all()
        order = resolve_order(self.kwargs["pk_or_num"], self.request.user, queryset)
        return OrderActivity.objects.filter(
            order=order
        ).select_related("order").order_by('-created_at')


class OrderMarkShippedView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=inline_serializer(
            name="OrderMarkShippedRequest",
            fields={
                "carrier": serializers.CharField(required=True),
                "tracking_id": serializers.CharField(required=True),
                "expected_delivery_date": serializers.DateField(required=False),
                "delivery_address": serializers.CharField(required=False),
                "delivery_contact_name": serializers.CharField(required=False),
                "delivery_contact_phone": serializers.CharField(required=False),
            },
        ),
        responses={
            200: inline_serializer(name='OrderMarkShippedResponse', fields={'message': serializers.CharField(), 'status': serializers.CharField(), 'carrier': serializers.CharField(), 'tracking_id': serializers.CharField()}),
            400: inline_serializer(name='OrderMarkShippedError', fields={'error': serializers.CharField()})
        }
    )
    def post(self, request, pk_or_num):
        order = resolve_order(
            pk_or_num, request.user, Order.objects.filter(seller=request.user)
        )

        carrier = (request.data.get("carrier") or "").strip()
        tracking_id = (request.data.get("tracking_id") or "").strip()
        if not carrier or not tracking_id:
            return Response(
                {"error": "carrier and tracking_id are required"},
                status=400,
            )

        # Validate every optional field before changing the status, so a bad
        # value cannot leave the order half-updated.
        error = validate_tracking_fields(request.data)
        if error:
            return Response({"error": error}, status=400)

        try:
            order = transition(
                order,
                "item_dispatched",
                actor=request.user,
                carrier=carrier,
                tracking_id=tracking_id,
                message=(
                    f"Dispatched via {carrier}. Tracking: {tracking_id}."
                ),
            )
        except InvalidTransition as exc:
            return Response({"error": str(exc)}, status=400)

        # Persist the optional delivery fields alongside the dispatch.
        changed, error = apply_tracking_fields(order, request.data)
        if changed:
            order.save(update_fields=changed)

        notify_order_shipped(order)

        return Response({
            "message": "Order marked as shipped",
            "status": order.status,
            "carrier": carrier,
            "tracking_id": tracking_id,
        })


class OrderConfirmReceiptView(APIView):
    """Buyer confirms delivery, completing the order and releasing held funds."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Confirm receipt of an order",
        description=(
            "The buyer confirms the item arrived. Works from dispatched or "
            "in-transit, records delivery, and completes a buy order. A rental "
            "stops at delivered because it must still be returned."
        ),
        request=None,
        responses={
            200: inline_serializer(
                name='OrderConfirmReceiptResponse',
                fields={
                    'message': serializers.CharField(),
                    'status': serializers.CharField(),
                    'fulfilled': serializers.BooleanField(),
                },
            ),
            400: inline_serializer(
                name='OrderConfirmReceiptError',
                fields={'error': serializers.CharField()},
            ),
        },
    )
    def post(self, request, pk_or_num):
        order = resolve_order(pk_or_num, request.user)
        if order.buyer_id != request.user.id:
            raise exceptions.PermissionDenied(
                "Only the buyer can confirm receipt of this order."
            )

        try:
            order = buyer_confirm_receipt(order, request.user)
        except InvalidTransition as exc:
            return Response({"error": str(exc)}, status=400)

        from apps.notifications.utils import dispatch_tracking_notification
        fulfilled = order.status == Order.Status.FULFILLED
        dispatch_tracking_notification(
            "order_fulfilled" if fulfilled else "delivered", order
        )

        return Response(
            {
                "message": (
                    "Receipt confirmed. The order is complete."
                    if fulfilled
                    else "Receipt confirmed."
                ),
                "status": order.status,
                "fulfilled": fulfilled,
            }
        )


class MarketplaceBreakdownView(APIView):
    """
    Marketplace KPIs: buy / hire / lease counts and average order value.
    Query: date_from, date_to (inclusive dates on placed_at, fallback created_at).
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        summary="Marketplace breakdown (admin)",
        description="Requires analytics VIEW. Query: date_from, date_to (ISO date).",
        responses={
            200: inline_serializer(
                name='MarketplaceBreakdownResponse',
                fields={
                    'buy_transactions': serializers.IntegerField(),
                    'hire_bookings': serializers.IntegerField(),
                    'lease_contracts': serializers.IntegerField(),
                    'avg_order_value': serializers.FloatField(allow_null=True),
                    'currency': serializers.CharField(),
                }
            )
        }
    )
    def get(self, request):
        if not has_admin_module_permission(
            request.user, AdminModule.ANALYTICS.value, require_manage=False
        ):
            return Response(status=status.HTTP_403_FORBIDDEN)

        df = request.query_params.get("date_from")
        dt = request.query_params.get("date_to")
        qs = Order.objects.all()
        if df:
            d = parse_date(df)
            if d:
                qs = qs.filter(
                    Q(placed_at__date__gte=d)
                    | Q(placed_at__isnull=True, created_at__date__gte=d)
                )
        if dt:
            d = parse_date(dt)
            if d:
                qs = qs.filter(
                    Q(placed_at__date__lte=d)
                    | Q(placed_at__isnull=True, created_at__date__lte=d)
                )

        rows = qs.values("items__purchase_type").annotate(count=Count("id", distinct=True))
        type_counts = {r["items__purchase_type"]: r["count"] for r in rows if r["items__purchase_type"]}
        avg_val = qs.aggregate(avg=Avg("total_amount"))["avg"]

        return Response(
            {
                "buy_transactions": type_counts.get(Order.OrderType.BUY, 0),
                "hire_bookings": type_counts.get(Order.OrderType.HIRE, 0),
                "lease_contracts": type_counts.get(Order.OrderType.LEASE, 0),
                "avg_order_value": float(avg_val) if avg_val is not None else None,
                "currency": "NGN",
            }
        )


class CartView(APIView):
    """Get or clear the cart."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses={200: CartSerializer})
    def get(self, request):
        cart, _ = Cart.objects.get_or_create(buyer=request.user)
        serializer = CartSerializer(cart, context={'request': request})
        return Response(serializer.data)

    @extend_schema(responses={200: inline_serializer(name='CartClearResponse', fields={'message': serializers.CharField()})})
    def delete(self, request):
        """Clear entire cart."""
        try:
            cart = Cart.objects.get(buyer=request.user)
            cart.items.all().delete()
        except Cart.DoesNotExist:
            pass
        return Response({'message': 'Cart cleared.'})


class CartItemView(APIView):
    """Add an item to the cart (collection route)."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        operation_id="commerce_cart_item_add",
        request=CartItemCreateSerializer,
        responses={201: CartItemSerializer},
    )
    def post(self, request):
        """Add item to cart."""
        cart, _ = Cart.objects.get_or_create(buyer=request.user)
        serializer = CartItemCreateSerializer(
            data=request.data,
            context={'request': request, 'cart': cart}
        )
        serializer.is_valid(raise_exception=True)
        item = serializer.save()

        track_item_added_to_cart(request.user, item.listing, item.quantity)

        return Response(
            CartItemSerializer(item, context={'request': request}).data,
            status=status.HTTP_201_CREATED
        )


class CartItemDetailView(APIView):
    """Update or remove a single cart item (detail route)."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        operation_id="commerce_cart_item_update",
        request=inline_serializer(name='CartItemUpdateRequest', fields={'quantity': serializers.IntegerField(required=False), 'duration_days': serializers.IntegerField(required=False)}),
        responses={200: CartItemSerializer}
    )
    def patch(self, request, item_id):
        """Update cart item quantity or duration."""
        cart = get_object_or_404(Cart, buyer=request.user)
        item = get_object_or_404(CartItem, pk=item_id, cart=cart)

        quantity = request.data.get('quantity')
        duration_days = request.data.get('duration_days')

        if quantity is not None:
            if int(quantity) <= 0:
                item.delete()
                return Response({'message': 'Item removed from cart.'})
            from apps.listings.inventory import validate_quantity
            item.quantity = validate_quantity(
                item.listing, quantity, item.purchase_type
            )

        if duration_days is not None:
            item.duration_days = duration_days

        from apps.listings.inventory import guard_amount

        guard_amount(item.subtotal)
        item.save()
        return Response(
            CartItemSerializer(item, context={'request': request}).data
        )

    @extend_schema(
        operation_id="commerce_cart_item_remove",
        responses={200: inline_serializer(name='CartItemDeleteResponse', fields={'message': serializers.CharField()})},
    )
    def delete(self, request, item_id):
        """Remove specific item from cart."""
        cart = get_object_or_404(Cart, buyer=request.user)
        item = get_object_or_404(CartItem, pk=item_id, cart=cart)
        item.delete()
        return Response({'message': 'Item removed from cart.'})


@extend_schema(
    summary="Checkout and create order(s)",
    description=(
        "Convert cart items into order(s) and initialize Paystack payment. "
        "Each cart item carries its own delivery_detail; there is no "
        "checkout-level delivery address."
    ),
    request=inline_serializer(
        name="CheckoutRequest",
        fields={
            "cart_item_ids": serializers.ListField(
                child=serializers.IntegerField(),
                help_text="IDs of cart items to checkout",
            ),
            "payment_method": serializers.ChoiceField(
                choices=[("paystack", "Paystack")],
                default="paystack",
            ),
            "terms_accepted": serializers.BooleanField(),
        },
    ),
    responses={
        201: inline_serializer(
            name="CheckoutResponse",
            fields={
                "message": serializers.CharField(),
                "checkout_session_id": serializers.IntegerField(allow_null=True),
                "checkout_session_status": serializers.CharField(allow_null=True),
                "checkout_session_expires_at": serializers.DateTimeField(allow_null=True),
                "checkout_session_total": serializers.CharField(allow_null=True),
                "checkout_session_currency": serializers.CharField(allow_null=True),
                "checkout_session_order_count": serializers.IntegerField(allow_null=True),
                "orders": serializers.ListField(
                    child=inline_serializer(
                        name="CheckoutOrder",
                        fields={
                            "order_id": serializers.IntegerField(),
                            "order_number": serializers.CharField(),
                            "total_amount": serializers.CharField(),
                        },
                    ),
                ),
                "payments": serializers.ListField(
                    child=inline_serializer(
                        name="CheckoutPayment",
                        fields={
                            "payment_id": serializers.IntegerField(),
                            "reference": serializers.CharField(),
                            "authorization_url": serializers.URLField(),
                            "amount": serializers.CharField(),
                        },
                    ),
                ),
            },
        ),
    },
)
class CheckoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = CheckoutSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        cart_items = list(
            serializer.validated_data["cart_items"].select_related(
                "listing__store", "delivery_detail", "quote_request"
            )
        )

        missing = [
            item.listing.title
            for item in cart_items
            if item.listing.store_id is None
        ]
        if missing:
            return Response(
                {
                    "error": (
                        "These listings have no store and cannot be checked "
                        f"out: {', '.join(missing)}."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        priced = []
        grand_total = Decimal("0.00")
        for item in cart_items:
            from apps.listings.inventory import guard_amount, validate_quantity

            validate_quantity(item.listing, item.quantity, item.purchase_type)

            currency = (item.listing.currency or "NGN").upper()
            try:
                guard_amount(item.subtotal)
                subtotal = convert_to_ngn(item.subtotal, currency)
                unit_price_ngn = convert_to_ngn(item.unit_price, currency)
            except CurrencyRateUnavailable as exc:
                return Response(
                    {"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST
                )

            original_unit = Decimal(str(item.unit_price or 0))
            if original_unit > 0:
                exchange_rate = (unit_price_ngn / original_unit).quantize(
                    Decimal("0.00000001")
                )
            else:
                exchange_rate = Decimal("1.00000000")

            delivery_fee = calculate_delivery_fee(item, subtotal)
            total = subtotal + delivery_fee
            grand_total += total
            guard_amount(subtotal, total, grand_total)
            priced.append(
                (
                    item, subtotal, delivery_fee, total, unit_price_ngn,
                    original_unit, currency, exchange_rate,
                )
            )

        if grand_total <= Decimal("0.00"):
            return Response(
                {"error": "The order total must be greater than zero."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Fail before creating any orders: Paystack rejects anything above the
        # configured per-transaction ceiling, and the old flow surfaced that as
        # a misleading "gateway unavailable" after orders already existed.
        limit_kobo = max_transaction_kobo()
        limit_ngn = (Decimal(limit_kobo) / Decimal("100"))
        if grand_total > limit_ngn:
            return Response(
                paystack_limit_payload(grand_total, limit_kobo),
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.commerce.models import CheckoutSession, OrderItem

        with transaction.atomic():
            checkout_session = CheckoutSession.objects.create(
                buyer=request.user,
                total_amount=grand_total,
                currency="NGN",
                expires_at=timezone.now() + timedelta(minutes=30),
            )

            orders_created = []
            for (
                item, subtotal, delivery_fee, total, unit_price_ngn,
                original_unit, currency, exchange_rate,
            ) in priced:
                store = item.listing.store

                delivery_detail = item.delivery_detail
                delivery_address = ""
                delivery_contact_name = ""
                delivery_contact_phone = ""
                if delivery_detail is not None:
                    delivery_address = ", ".join(
                        part
                        for part in (
                            delivery_detail.address,
                            delivery_detail.city,
                            delivery_detail.state,
                            delivery_detail.country,
                        )
                        if part
                    )
                    delivery_contact_name = delivery_detail.contact_person
                    delivery_contact_phone = delivery_detail.phone

                order = Order.objects.create(
                    order_number=f"ORD-{uuid.uuid4().hex[:12].upper()}",
                    buyer=request.user,
                    seller=store.user,
                    store=store,
                    checkout_session=checkout_session,
                    currency="NGN",
                    subtotal=subtotal,
                    delivery_fee=delivery_fee,
                    escrow_fee=Decimal("0.00"),
                    total_amount=total,
                    commission_rate=store.commission_rate,
                    commission_amount=Decimal("0.00"),
                    delivery_address=delivery_address,
                    delivery_contact_name=delivery_contact_name,
                    delivery_contact_phone=delivery_contact_phone,
                    status=Order.Status.PENDING_PAYMENT,
                    placed_at=timezone.now(),
                )

                rental_start = None
                rental_end = None
                if item.purchase_type in (
                    CartItem.PurchaseType.RENT,
                    CartItem.PurchaseType.LEASE,
                ):
                    rental_start = (
                        item.quote_request.preferred_delivery_date
                        if item.quote_request_id
                        and item.quote_request
                        and item.quote_request.preferred_delivery_date
                        else timezone.now().date()
                    )
                    if item.duration_days:
                        rental_end = rental_start + timedelta(
                            days=item.duration_days
                        )

                OrderItem.objects.create(
                    order=order,
                    listing=item.listing,
                    quote_request=item.quote_request,
                    purchase_type=PURCHASE_TYPE_MAP[item.purchase_type],
                    quantity=item.quantity,
                    unit_price=unit_price_ngn,
                    original_currency=currency,
                    original_unit_price=original_unit,
                    exchange_rate=exchange_rate,
                    delivery_detail=item.delivery_detail,
                    duration_days=item.duration_days,
                    rental_start_date=rental_start,
                    rental_end_date=rental_end,
                )

                OrderActivity.objects.create(
                    order=order,
                    event_type=OrderActivity.EventType.ORDER_PLACED,
                    message="Order placed successfully.",
                )

                transaction.on_commit(
                    lambda order=order: notify_order_placed(order)
                )
                track_order_placed(request.user, order)
                orders_created.append(order)

            payment = Payment.objects.create(
                checkout_session=checkout_session,
                buyer=request.user,
                amount=grand_total,
                currency="NGN",
                reference=f"PAY-{uuid.uuid4().hex[:16].upper()}",
                status=Payment.Status.PENDING,
            )

        try:
            paystack_data = initialize_transaction(
                email=request.user.email,
                amount_kobo=int(grand_total * 100),
                reference=payment.reference,
                metadata={"checkout_session_id": checkout_session.id},
                callback_url=settings.PAYSTACK_CALLBACK_URL,
            )
            if not paystack_data:
                raise ValueError("Failed to initialize payment gateway")
        except PaystackAmountLimitExceeded as exc:
            logger.warning("Checkout amount over Paystack limit: %s", exc)
            payment.status = Payment.Status.FAILED
            payment.save(update_fields=["status"])
            return Response(
                paystack_limit_payload(
                    grand_total, getattr(exc, "limit_kobo", None)
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            logger.exception("Checkout payment initialisation failed: %s", exc)
            payment.status = Payment.Status.FAILED
            replace_gateway_response(payment, {"error": str(exc)})
            payment.save(update_fields=["status", "gateway_response"])
            return Response(
                {
                    "error": "Payment gateway unavailable. Your cart is intact.",
                    "payment_id": payment.id,
                    "retry_url": (
                        f"/commerce/checkout/session/{checkout_session.id}/retry/"
                    ),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        payment.authorization_url = paystack_data.get("authorization_url", "")
        payment.paystack_access_code = paystack_data.get("access_code", "")
        replace_gateway_response(payment, paystack_data)
        payment.save(
            update_fields=[
                "authorization_url",
                "paystack_access_code",
                "gateway_response",
            ]
        )
        CartItem.objects.filter(
            pk__in=[item.pk for item in cart_items]
        ).delete()

        return Response(
            {
                "message": f"{len(orders_created)} order(s) created.",
                "checkout_session_id": checkout_session.id,
                "checkout_session_status": checkout_session.status,
                "checkout_session_expires_at": serializers.DateTimeField().to_representation(
                    checkout_session.expires_at
                ),
                "checkout_session_total": str(money(checkout_session.total_amount)),
                "checkout_session_currency": checkout_session.currency,
                "checkout_session_order_count": len(orders_created),
                "orders": [
                    {
                        "order_id": o.id,
                        "order_number": o.order_number,
                        "total_amount": str(o.total_amount),
                    }
                    for o in orders_created
                ],
                "payments": [
                    {
                        "payment_id": payment.id,
                        "reference": payment.reference,
                        "authorization_url": payment.authorization_url,
                        "amount": str(payment.amount),
                    }
                ],
            },
            status=status.HTTP_201_CREATED,
        )


class RetryPaymentView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def _error(message, code):
        return Response(
            {"error": message, "code": code},
            status=status.HTTP_400_BAD_REQUEST,
        )

    @classmethod
    def _blocked(cls, session, payment, now):
        """Return an error Response when this session cannot be retried."""
        from apps.commerce.models import CheckoutSession, Payment

        if session.status == CheckoutSession.Status.PAID:
            return cls._error(
                "This checkout session has already been paid.",
                "checkout_session_paid",
            )
        if session.status == CheckoutSession.Status.CANCELLED:
            return cls._error(
                "This checkout session was cancelled and can no longer be retried.",
                "checkout_session_cancelled",
            )
        if session.status == CheckoutSession.Status.EXPIRED or (
            session.expires_at is not None and session.expires_at <= now
        ):
            return cls._error(
                "This checkout session has expired. Please check out again.",
                "checkout_session_expired",
            )
        if payment.status == Payment.Status.SUCCESS:
            return cls._error(
                "Payment already successful.", "checkout_session_paid"
            )
        gateway_response = payment.gateway_response or {}
        if (
            payment.status
            in (Payment.Status.REFUNDED, Payment.Status.PARTIALLY_REFUNDED)
            or payment.refunds.exists()
            or gateway_response.get("settlement_failure_reason")
        ):
            return cls._error(
                "This payment cannot be retried. A refund is in progress "
                "or the payment was already settled.",
                "checkout_session_not_retryable",
            )
        return None

    @staticmethod
    def _self_heal_paid_session(session_id, payment_id):
        """Mark a still-PENDING session PAID when its payment already succeeded.

        Re-reads both rows under lock (Payment, then CheckoutSession, the
        finalize order) and never rewrites a cancelled or expired session.
        """
        from apps.commerce.models import CheckoutSession, Payment

        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=payment_id)
            session = CheckoutSession.objects.select_for_update().get(
                pk=session_id
            )
            if (
                payment.status == Payment.Status.SUCCESS
                and session.status == CheckoutSession.Status.PENDING
            ):
                session.status = CheckoutSession.Status.PAID
                session.paid_at = payment.paid_at or timezone.now()
                session.save(update_fields=["status", "paid_at"])

    @extend_schema(
        summary="Retry Payment for an existing checkout session",
        request=None,
        responses={
            200: inline_serializer(name='RetryPaymentResponse', fields={
                'authorization_url': serializers.URLField(),
            }),
            400: inline_serializer(name='RetryPaymentError', fields={
                'error': serializers.CharField(),
                'code': serializers.CharField(required=False),
                'amount': serializers.CharField(required=False),
                'limit': serializers.CharField(required=False),
                'currency': serializers.CharField(required=False),
            }),
            502: inline_serializer(name='RetryPaymentUnavailable', fields={
                'error': serializers.CharField(),
            }),
        }
    )
    def post(self, request, session_id):
        from apps.commerce.models import CheckoutSession, Payment

        session = get_object_or_404(
            CheckoutSession, id=session_id, buyer=request.user
        )
        payment = get_object_or_404(
            Payment, checkout_session=session, buyer=request.user
        )
        blocked = self._blocked(session, payment, timezone.now())
        if blocked is not None:
            if payment.status == Payment.Status.SUCCESS:
                self._self_heal_paid_session(session.pk, payment.pk)
            return blocked

        limit_kobo = max_transaction_kobo()
        if (Decimal(limit_kobo) / Decimal("100")) < session.total_amount:
            return Response(
                paystack_limit_payload(session.total_amount, limit_kobo),
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Generate new reference
        reference = f"PAY-{uuid.uuid4().hex[:16].upper()}"

        try:
            paystack_data = initialize_transaction(
                email=request.user.email,
                amount_kobo=int(session.total_amount * 100),
                reference=reference,
                metadata={'checkout_session_id': session.id},
                callback_url=settings.PAYSTACK_CALLBACK_URL,
            )
        except PaystackAmountLimitExceeded as exc:
            return Response(
                paystack_limit_payload(
                    session.total_amount, getattr(exc, "limit_kobo", None)
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            logger.exception("Retry payment initialisation failed: %s", exc)
            return Response(
                {"error": "Payment gateway unavailable. Try again shortly."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if not paystack_data:
            return Response({"error": "Failed to re-initialize payment gateway."}, status=status.HTTP_400_BAD_REQUEST)

        # The gateway call took time: a webhook may have finalized, refunded or
        # closed this payment meanwhile. Re-judge under locks (Payment, then
        # CheckoutSession, the same order finalize_payment uses) before saving
        # the new reference, so a settled payment is never rewritten.
        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=payment.pk)
            session = CheckoutSession.objects.select_for_update().get(
                pk=session.pk
            )
            if self._blocked(session, payment, timezone.now()) is not None:
                logger.warning(
                    "Retry for checkout session %s abandoned: state changed "
                    "during gateway call.",
                    session.pk,
                )
                return self._error(
                    "This checkout session can no longer be retried.",
                    "checkout_session_not_retryable",
                )
            payment.reference = reference
            payment.authorization_url = paystack_data.get('authorization_url', '')
            payment.paystack_access_code = paystack_data.get('access_code', '')
            replace_gateway_response(payment, paystack_data)
            payment.status = Payment.Status.PENDING
            payment.save(update_fields=[
                "reference",
                "authorization_url",
                "paystack_access_code",
                "gateway_response",
                "status",
            ])

        return Response({"authorization_url": payment.authorization_url})


class PaymentVerifyView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        responses={
            200: inline_serializer(name='PaymentVerifyResponse', fields={
                "status": serializers.CharField(),
                "code": serializers.CharField(required=False),
                "message": serializers.CharField(),
                "checkout_session_id": serializers.IntegerField(allow_null=True),
            }),
            404: inline_serializer(name='PaymentVerifyNotFound', fields={
                "status": serializers.CharField(),
                "message": serializers.CharField(),
                "checkout_session_id": serializers.IntegerField(allow_null=True),
            }),
            503: inline_serializer(name='PaymentVerifyUnavailable', fields={
                "status": serializers.CharField(),
                "message": serializers.CharField(),
                "checkout_session_id": serializers.IntegerField(allow_null=True),
            }),
        }
    )
    def get(self, request, reference):
        payment = Payment.objects.filter(
            reference=reference, buyer=request.user
        ).first()
        if payment is None:
            return Response(
                {
                    "status": "error",
                    "message": "Payment not found.",
                    "checkout_session_id": None,
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        session_id = payment.checkout_session_id

        if payment.status == Payment.Status.SUCCESS:
            return Response({
                "status": "success",
                "message": "Payment confirmed.",
                "checkout_session_id": session_id,
            })
        if payment.status == Payment.Status.REFUNDED or payment.refunds.filter(
            status=Refund.Status.PROCESSED
        ).exists():
            return Response({
                "status": "refunded",
                "code": "refunded",
                "message": "Your payment has been refunded.",
                "checkout_session_id": session_id,
            })
        if (payment.gateway_response or {}).get("settlement_failure_reason"):
            # Money was taken but the order could not settle; a refund is
            # recorded, so the client must not offer a retry.
            return Response({
                "status": "refund_pending",
                "code": "refund_pending",
                "message": (
                    "Your payment was received but the order could not be "
                    "completed. A refund is being processed."
                ),
                "checkout_session_id": session_id,
            })
        if payment.status in (Payment.Status.FAILED, Payment.Status.REFUNDED):
            return Response({
                "status": "failed",
                "message": "Payment was not completed.",
                "checkout_session_id": session_id,
            })

        paystack_data = verify_transaction(reference)
        if paystack_data is None:
            return Response(
                {
                    "status": "unknown",
                    "message": "Gateway unavailable. Try again shortly.",
                    "checkout_session_id": session_id,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if paystack_data.get("status") == "success":
            return Response({
                "status": "pending_confirmation",
                "message": "Awaiting webhook confirmation.",
                "checkout_session_id": session_id,
            })

        return Response({
            "status": "pending",
            "message": "Payment not completed.",
            "checkout_session_id": session_id,
        })


class DisputeListCreateView(generics.ListCreateAPIView):
    """Buyers can open a dispute. All users can list their related disputes."""
    serializer_class = DisputeSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Dispute.objects.none()
        user = self.request.user
        if getattr(user, 'is_admin_user', False):
            return Dispute.objects.select_related("order", "order__store", "buyer").all()
        return Dispute.objects.select_related(
            "order", "order__store", "buyer"
        ).filter(Q(buyer=user) | Q(order__seller=user))

    def perform_create(self, serializer):
        with transaction.atomic():
            dispute = serializer.save()
            # Freeze vendor funds
            from apps.financials.models import VendorEarning
            VendorEarning.objects.filter(order=dispute.order).update(is_disputed=True)

            OrderActivity.objects.create(
                order=dispute.order,
                event_type=OrderActivity.EventType.OTHER,
                message=f"A dispute has been opened: {dispute.reason}"
            )


class DisputeDetailView(generics.RetrieveAPIView):
    serializer_class = DisputeSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if getattr(user, 'is_admin_user', False):
            return Dispute.objects.select_related("order", "order__store", "buyer").all()
        return Dispute.objects.select_related(
            "order", "order__store", "buyer"
        ).filter(Q(buyer=user) | Q(order__seller=user))


class DisputeActionView(APIView):
    """Admin-only: resolve, refund or cancel a dispute."""

    permission_classes = [permissions.IsAuthenticated, HasAdminModulePermission]
    admin_module = AdminModule.SUPPORTS
    admin_require_manage = True

    @extend_schema(
        request=DisputeResolutionSerializer,
        responses={200: inline_serializer(
            name='DisputeActionResponse', fields={'message': serializers.CharField()}
        )}
    )
    def post(self, request, pk):
        from apps.commerce.services.refunds import RefundError, request_refund
        from apps.financials.models import VendorEarning

        dispute = get_object_or_404(Dispute, pk=pk)
        serializer = DisputeResolutionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data['action']
        notes = serializer.validated_data.get('resolution_notes', '')

        earning = VendorEarning.objects.filter(order=dispute.order).first()

        if action == 'resolve':
            if earning:
                earning.is_disputed = False
                earning.save(update_fields=['is_disputed'])
            dispute.status = Dispute.Status.RESOLVED
            message = "Dispute resolved. Funds released to vendor escrow."

        elif action == 'refund':
            payment = Payment.objects.filter(
                checkout_session=dispute.order.checkout_session
            ).first()
            if payment is None:
                return Response(
                    {'error': 'No payment is linked to this order.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if earning:
                earning.is_disputed = True
                earning.save(update_fields=['is_disputed'])
            try:
                request_refund(
                    payment,
                    amount=payment.amount,
                    reason=notes or dispute.reason,
                    actor=request.user,
                )
            except RefundError as exc:
                return Response(
                    {'error': str(exc)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            dispute.status = Dispute.Status.UNDER_REVIEW
            message = (
                "Refund requested. The dispute closes when the gateway confirms."
            )

        elif action == 'cancel':
            if earning:
                earning.is_disputed = False
                earning.save(update_fields=['is_disputed'])
            dispute.status = Dispute.Status.CANCELLED
            message = "Dispute cancelled successfully."

        else:
            return Response(
                {'error': 'Invalid action.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        dispute.resolution_notes = notes
        dispute.resolved_at = (
            timezone.now() if action in ('resolve', 'cancel') else None
        )
        dispute.save(
            update_fields=['status', 'resolution_notes', 'resolved_at'])

        OrderActivity.objects.create(
            order=dispute.order,
            event_type=OrderActivity.EventType.OTHER,
            message=message,
        )
        return Response({'message': message})


class DisputeCancelView(APIView):
    """Buyer cancels their own open or under-review dispute."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=DisputeCancelSerializer,
        responses={200: inline_serializer(
            name="DisputeCancelResponse",
            fields={"message": serializers.CharField()},
        )},
    )
    def post(self, request, pk):
        from apps.financials.models import VendorEarning

        dispute = get_object_or_404(Dispute, pk=pk)
        if dispute.buyer_id != request.user.id:
            return Response(
                {"error": "Only the buyer can cancel this dispute."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if dispute.status not in (
            Dispute.Status.OPEN,
            Dispute.Status.UNDER_REVIEW,
        ):
            return Response(
                {"error": "Only open or under-review disputes can be cancelled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        payload = DisputeCancelSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        notes = payload.validated_data.get("resolution_notes", "")

        dispute.status = Dispute.Status.CANCELLED
        dispute.resolved_at = timezone.now()
        if notes:
            dispute.resolution_notes = notes
        dispute.save(
            update_fields=["status", "resolved_at", "resolution_notes"]
        )

        VendorEarning.objects.filter(order=dispute.order).update(
            is_disputed=False
        )
        OrderActivity.objects.create(
            order=dispute.order,
            event_type=OrderActivity.EventType.OTHER,
            message="Dispute cancelled by the buyer.",
        )
        return Response({"message": "Dispute cancelled successfully."})


class RecentSalesView(generics.ListAPIView):
    """
    Returns recent paid or fulfilled orders for the vendor's store.
    Used for the vendor dashboard 'Recent Sales' widget.
    """
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_queryset(self):
        user = self.request.user
        if not hasattr(user, 'store'):
            return Order.objects.none()
            
        from apps.commerce.constants import SALES_STATUSES

        return with_checkout_session_summary(Order.objects.filter(
            store=user.store,
            status__in=SALES_STATUSES
        ).select_related(
            "buyer", "store", "seller"
        )).prefetch_related(
            *order_list_prefetches()
        ).order_by("-created_at")[:10]  # Return top 10 recent sales


class OrderTrackingDetailView(generics.RetrieveUpdateAPIView):
    """
    Returns the current status of the order plus the full chronological activity timeline.
    Accessible only to the buyer of that order, the seller, or any admin.
    Can be PATCHed by the seller to update tracking details.
    """
    serializer_class = OrderTrackingDetailSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        pk_or_num = self.kwargs.get("pk_or_num")
        queryset = Order.objects.select_related(
            "buyer", "seller", "store"
        ).prefetch_related("items__listing", "activities", "disputes")
        if str(pk_or_num).isdigit():
            order = get_object_or_404(queryset, pk=pk_or_num)
        else:
            order = get_object_or_404(queryset, order_number=pk_or_num)
        
        user = self.request.user
        is_buyer = order.buyer == user
        is_seller = order.seller == user or (order.store and order.store.user == user)
        is_admin = getattr(user, 'is_admin_user', False) or user.is_staff

        if not (is_buyer or is_seller or is_admin):
            raise exceptions.PermissionDenied("You do not have permission to access this order's tracking details.")
        return order

    def patch(self, request, *args, **kwargs):
        order = self.get_object()
        user = request.user
        is_seller = order.seller == user or (order.store and order.store.user == user)
        if not is_seller:
            raise exceptions.PermissionDenied("Only the seller of this order can update the tracking details.")

        changed, error = apply_tracking_fields(order, request.data)
        if error:
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)

        if changed:
            order.save(update_fields=changed)
            labels = {
                "tracking_id": "tracking ID",
                "delivery_carrier": "carrier",
                "expected_delivery_date": "expected delivery date",
                "delivery_address": "delivery address",
                "delivery_contact_name": "contact person",
                "delivery_contact_phone": "contact phone",
            }
            changed_labels = [
                labels[field] for field in changed if field in labels
            ]
            OrderActivity.objects.create(
                order=order,
                event_type=OrderActivity.EventType.OTHER,
                message=(
                    "Seller updated "
                    + ", ".join(changed_labels)
                    + "."
                ),
            )

        serializer = self.get_serializer(order)
        return Response(serializer.data, status=status.HTTP_200_OK)


class BuyerMyOrdersListView(generics.ListAPIView):
    """
    Returns all orders placed by the authenticated buyer, with a lightweight tracking summary per order.
    """
    serializer_class = OrderListTrackingSummarySerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Order.objects.none()
        return with_checkout_session_summary(Order.objects.filter(
            buyer=self.request.user
        ).select_related(
            "store", "buyer", "seller"
        )).prefetch_related(
            "items__listing", "activities"
        ).order_by("-created_at")


class SellerStoreOrdersListView(generics.ListAPIView):
    """
    Returns all orders where the purchased listing belongs to the authenticated user's store.
    """
    serializer_class = OrderListTrackingSummarySerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Order.objects.none()
        return with_checkout_session_summary(Order.objects.filter(
            Q(seller=self.request.user) | Q(store__user=self.request.user)
        ).select_related(
            "store", "buyer", "seller"
        )).prefetch_related(
            "items__listing", "activities"
        ).distinct().order_by("-created_at")


class OrderTrackingUpdateView(generics.CreateAPIView):
    """
    Allows the seller to advance the order status and append an OrderActivity event.
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = OrderTrackingDetailSerializer

    def post(self, request, pk_or_num):
        if str(pk_or_num).isdigit():
            order = get_object_or_404(Order, pk=pk_or_num)
        else:
            order = get_object_or_404(Order, order_number=pk_or_num)

        user = request.user
        is_seller = order.seller == user or (order.store and order.store.user == user)
        if not is_seller:
            raise exceptions.PermissionDenied("Only the seller of this order can update the tracking status.")

        event = request.data.get("event")
        note = request.data.get("note", "")

        # Validate event is a valid seller event
        seller_events = [
            'order_confirmed', 'item_dispatched', 'in_transit',
            'delivered', 'hire_started', 'hire_ended', 'item_returned',
            'order_fulfilled', 'order_cancelled'
        ]
        if event not in seller_events:
            return Response(
                {"error": f"Invalid seller-triggered tracking event. Allowed events are: {', '.join(seller_events)}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        error = validate_tracking_fields(request.data)
        if error:
            return Response({"error": error}, status=400)

        try:
            order = transition(
                order,
                event,
                actor=request.user,
                message=note or None,
                carrier=(
                    request.data.get("carrier")
                    or request.data.get("delivery_carrier")
                ),
                tracking_id=request.data.get("tracking_id"),
                reason=request.data.get("reason"),
            )
        except InvalidTransition as exc:
            return Response(
                {"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST
            )

        changed, error = apply_tracking_fields(order, request.data)
        if changed:
            order.save(update_fields=changed)

        # Trigger notification
        from apps.notifications.utils import dispatch_tracking_notification
        dispatch_tracking_notification(event, order)

        serializer = self.get_serializer(order)
        return Response(serializer.data, status=status.HTTP_200_OK)


class BuyerSentQuotesView(generics.ListAPIView):
    """
    Returns all QuoteRequest objects where buyer = request.user, paginated, ordered by most recent first.
    """
    serializer_class = QuoteRequestSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return QuoteRequest.objects.none()
        return QuoteRequest.objects.filter(
            buyer=self.request.user
        ).select_related(
            "listing", "buyer", "store", "listing__store", "delivery_detail"
        ).order_by("-created_at")


class SellerReceivedQuotesView(generics.ListAPIView):
    """
    Returns all QuoteRequest objects where the associated listing belongs to request.user's store, paginated, ordered by most recent first.
    """
    serializer_class = QuoteRequestSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return QuoteRequest.objects.none()
        return QuoteRequest.objects.filter(
            Q(store__user=self.request.user) | Q(listing__store__user=self.request.user)
        ).select_related(
            "listing", "buyer", "store", "listing__store", "delivery_detail"
        ).distinct().order_by("-created_at")


class OrderInvoicePDFView(APIView):
    """
    Generates and returns a beautifully-styled PDF invoice for a specific order.
    Access restricted to buyer, seller, or admin/staff.
    """
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses={200: OpenApiTypes.BINARY})
    def get(self, request, pk_or_num, *args, **kwargs):
        import io
        from django.http import HttpResponse
        from django.http import Http404

        from reportlab.lib.pagesizes import letter
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import inch

        order = resolve_order(pk_or_num, request.user, Order.objects.all())

        # Access check: Buyer, Seller, or Admin
        if not (request.user == order.buyer or request.user == order.seller or request.user.is_staff or request.user.is_superuser):
            # 404, not 403: do not reveal that an order number exists.
            raise Http404("No Order matches the given query.")

        # Create memory buffer
        buffer = io.BytesIO()

        # Create ReportLab Document setup
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            rightMargin=36,
            leftMargin=36,
            topMargin=36,
            bottomMargin=36
        )

        story = []

        # Styles setup
        styles = getSampleStyleSheet()
        
        title_style = ParagraphStyle(
            'InvoiceTitle',
            parent=styles['Heading1'],
            fontName='Helvetica-Bold',
            fontSize=22,
            leading=26,
            textColor=colors.HexColor('#002B49')
        )
        
        company_style = ParagraphStyle(
            'CompanyHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=16,
            leading=20,
            textColor=colors.HexColor('#002B49')
        )
        
        header_style = ParagraphStyle(
            'InvoiceHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=12,
            textColor=colors.HexColor('#555555')
        )
        
        body_style = ParagraphStyle(
            'InvoiceBody',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=13,
            textColor=colors.HexColor('#333333')
        )
        
        table_header_style = ParagraphStyle(
            'TableHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=11,
            textColor=colors.white
        )

        # 1. Page Header (Branding & Title side-by-side)
        header_data = [
            [
                Paragraph("HARBOUR HUB", company_style),
                Paragraph("INVOICE", ParagraphStyle('InvoiceText', parent=title_style, alignment=2)) # Align Right
            ],
            [
                Paragraph("Email: support@harbourhubglobal.com<br/>Web: www.harbourhubglobal.com", body_style),
                Paragraph(f"<b>Invoice #:</b> {order.order_number}<br/><b>Date:</b> {(order.placed_at or order.created_at).strftime('%Y-%m-%d %H:%M') if (order.placed_at or order.created_at) else 'N/A'}", ParagraphStyle('InvoiceMetaText', parent=body_style, alignment=2))
            ]
        ]
        
        header_table = Table(header_data, colWidths=[3.5*inch, 3.5*inch])
        header_table.setStyle(TableStyle([
            ('ALIGN', (0,0), (-1,-1), 'LEFT'),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('TOPPADDING', (0,0), (-1,-1), 4),
        ]))
        story.append(header_table)
        story.append(Spacer(1, 15))

        # Divider line
        divider_data = [[""]]
        divider = Table(divider_data, colWidths=[7.0*inch])
        divider.setStyle(TableStyle([
            ('LINEABOVE', (0,0), (-1,-1), 1.5, colors.HexColor('#002B49')),
            ('BOTTOMPADDING', (0,0), (-1,-1), 0),
            ('TOPPADDING', (0,0), (-1,-1), 0),
        ]))
        story.append(divider)
        story.append(Spacer(1, 15))

        # 2. Transaction Information Block (Order Type, Status)
        # 2. Transaction Information Block (Status, Date)
        txn_data = [
            [
                Paragraph("<b>Status:</b>", header_style),
                Paragraph("<b>Date Placed:</b>", header_style),
                Paragraph("<b>Payment Currency:</b>", header_style),
            ],
            [
                Paragraph(order.get_status_display(), body_style),
                Paragraph(order.placed_at.strftime("%B %d, %Y") if order.placed_at else 'N/A', body_style),
                Paragraph(order.currency, body_style),
            ]
        ]
        txn_table = Table(txn_data, colWidths=[2.33*inch, 2.33*inch, 2.34*inch])
        txn_table.setStyle(TableStyle([
            ('ALIGN', (0,0), (-1,-1), 'LEFT'),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('TOPPADDING', (0,0), (-1,-1), 4),
            ('GRID', (0,0), (-1,-1), 0.5, colors.HexColor('#EEEEEE')),
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#F9F9F9')),
        ]))
        story.append(txn_table)
        story.append(Spacer(1, 15))

        # 3. Buyer & Seller Information Block
        billing_data = [
            [
                Paragraph("<b>Billed To (Buyer):</b>", header_style),
                Paragraph("<b>Sold By (Seller):</b>", header_style),
            ],
            [
                Paragraph(f"{order.buyer.full_name or 'N/A'}<br/>{order.buyer.email}<br/>Phone: {order.buyer.phone or 'N/A'}", body_style),
                Paragraph(f"{order.store.name if order.store else order.seller.company or order.seller.full_name or 'N/A'}<br/>{order.seller.email}<br/>Phone: {order.seller.phone or 'N/A'}", body_style),
            ]
        ]
        billing_table = Table(billing_data, colWidths=[3.5*inch, 3.5*inch])
        billing_table.setStyle(TableStyle([
            ('ALIGN', (0,0), (-1,-1), 'LEFT'),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('TOPPADDING', (0,0), (-1,-1), 4),
        ]))
        story.append(billing_table)
        story.append(Spacer(1, 15))

        # 4. Delivery Address block (if available)
        if order.delivery_address:
            delivery_data = [
                [Paragraph("<b>Delivery Information:</b>", header_style)],
                [Paragraph(f"Contact Name: {order.delivery_contact_name or 'N/A'}<br/>Contact Phone: {order.delivery_contact_phone or 'N/A'}<br/>Address: {order.delivery_address}", body_style)]
            ]
            delivery_table = Table(delivery_data, colWidths=[7.0*inch])
            delivery_table.setStyle(TableStyle([
                ('ALIGN', (0,0), (-1,-1), 'LEFT'),
                ('VALIGN', (0,0), (-1,-1), 'TOP'),
                ('BOTTOMPADDING', (0,0), (-1,-1), 4),
                ('TOPPADDING', (0,0), (-1,-1), 4),
            ]))
            story.append(delivery_table)
            story.append(Spacer(1, 15))



        # 6. Itemized Marketplace Table
        item_table_data = [
            [
                Paragraph("Item Description / Listing", table_header_style),
                Paragraph("Amount", table_header_style)
            ],
            [
                Paragraph(order.items.first().listing.title if order.items.exists() and order.items.first().listing else "Marketplace Item / Order Transaction", body_style),
                Paragraph(f"{order.currency} {order.subtotal or order.total_amount:,.2f}", body_style)
            ]
        ]
        item_table = Table(item_table_data, colWidths=[4.0*inch, 1.2*inch, 1.8*inch])
        item_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#002B49')),
            ('ALIGN', (0,0), (-1,-1), 'LEFT'),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('BOTTOMPADDING', (0,0), (-1,0), 6),
            ('TOPPADDING', (0,0), (-1,0), 6),
            ('BOTTOMPADDING', (0,1), (-1,-1), 6),
            ('TOPPADDING', (0,1), (-1,-1), 6),
            ('GRID', (0,0), (-1,-1), 0.5, colors.HexColor('#DDDDDD')),
        ]))
        story.append(item_table)
        story.append(Spacer(1, 15))

        # 7. Financial Breakdown Table
        from .services.invoice import invoice_summary_rows

        rows = invoice_summary_rows(order)
        summary_data = []
        for label, value in rows[:3]:
            if label == "Total Amount":
                summary_data.append([
                    Paragraph(
                        "<b>Total Amount:</b>",
                        ParagraphStyle("TotalLabel", parent=header_style, fontSize=10),
                    ),
                    Paragraph(
                        f"<b>{value}</b>",
                        ParagraphStyle("TotalVal", parent=body_style, fontSize=10),
                    ),
                ])
            else:
                summary_data.append([
                    Paragraph(f"{label}:", header_style),
                    Paragraph(value, body_style),
                ])
        summary_table = Table(summary_data, colWidths=[1.5*inch, 2.0*inch], hAlign='RIGHT')
        summary_table.setStyle(TableStyle([
            ('ALIGN', (0,0), (-1,-1), 'RIGHT'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 3),
            ('TOPPADDING', (0,0), (-1,-1), 3),
            ('LINEBELOW', (0,-1), (-1,-1), 1, colors.HexColor('#002B49')),
            ('LINEABOVE', (0,-1), (-1,-1), 1, colors.HexColor('#002B49')),
        ]))
        story.append(summary_table)
        story.append(Spacer(1, 6))
        story.append(Paragraph(rows[3][0], body_style))
        story.append(Spacer(1, 30))

        # 8. Footer Notes
        footer_style = ParagraphStyle(
            'InvoiceFooter',
            parent=styles['Normal'],
            fontName='Helvetica-Oblique',
            fontSize=8,
            leading=10,
            textColor=colors.HexColor('#777777'),
            alignment=1 # Center
        )
        story.append(Paragraph("Thank you for choosing Harbour Hub. Your digital marketplace for industrial equipment.", footer_style))
        story.append(Spacer(1, 5))
        story.append(Paragraph("This is a system generated document. No signature is required.", footer_style))

        # Build PDF
        doc.build(story)

        # Get value and write to response
        pdf = buffer.getvalue()
        buffer.close()

        response = HttpResponse(pdf, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="invoice_{order.order_number}.pdf"'
        return response
