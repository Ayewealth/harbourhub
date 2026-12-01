from decimal import Decimal

from django.db import transaction
from django.db.models import F
from rest_framework.exceptions import APIException


class InsufficientStock(ValueError):
    """Internal signal: finite stock is lower than the requested quantity."""


# Largest quantity a single line may carry, and the amount (in any currency)
# above which a computed total would overflow DecimalField(max_digits=14).
MAX_QUANTITY = 1_000_000
AMOUNT_OVERFLOW_LIMIT = Decimal("1e12")


class InventoryError(APIException):
    """A 400 whose body is the raw dict, rendered unchanged.

    DRF stringifies integers and wraps values in lists when a
    ``ValidationError`` is raised, which is not the contract the frontend was
    promised (top-level ``error``/``code``, integer or null quantities). This
    is not a ``ValidationError``, so it passes straight out of
    ``serializer.is_valid()`` and the default exception handler renders
    ``detail`` as-is.
    """

    status_code = 400
    default_code = "inventory_error"

    def __init__(self, payload):
        self.detail = payload


def _inventory_error(code, message, listing, quantity):
    try:
        requested = int(quantity)
    except (TypeError, ValueError):
        requested = None
    return InventoryError({
        "error": message,
        "code": code,
        "min_order_quantity": listing.min_order_quantity,
        "available_quantity": listing.available_quantity,
        "requested_quantity": requested,
    })


def amount_overflow_error():
    return InventoryError({
        "error": "Quantity too large for this item.",
        "code": "amount_overflow",
    })


def guard_amount(*amounts):
    """Raise a clean 400 instead of a database overflow for a huge total."""
    for amount in amounts:
        if amount is not None and Decimal(amount) >= AMOUNT_OVERFLOW_LIMIT:
            raise amount_overflow_error()


def guard_line_amount(listing, quantity, purchase_type=None, duration_days=None):
    """Guard price x quantity (x days for rent/lease) against overflow."""
    amount = (listing.price or 0) * int(quantity)
    if str(purchase_type or "").lower() in ("rent", "lease", "hire"):
        amount *= duration_days or 1
    guard_amount(amount)


def validate_quantity(listing, quantity, purchase_type=None):
    """Validate MoQ; enforce a finite stock ceiling only for buy orders."""
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise _inventory_error(
            "invalid_quantity", "Quantity must be a whole number.", listing, quantity
        )

    if quantity < 1:
        raise _inventory_error(
            "invalid_quantity", "Quantity must be at least 1.", listing, quantity
        )
    if quantity > MAX_QUANTITY:
        raise amount_overflow_error()

    # Rent/lease/hire never decrement stock, so they are not blocked by it.
    is_buy = purchase_type is None or str(purchase_type).lower() == "buy"
    available = listing.available_quantity
    if is_buy and available is not None and available == 0:
        raise _inventory_error(
            "out_of_stock",
            "This item is currently out of stock.",
            listing,
            quantity,
        )
    if quantity < listing.min_order_quantity:
        raise _inventory_error(
            "below_min_order_quantity",
            f"Minimum order quantity for this item is {listing.min_order_quantity}.",
            listing,
            quantity,
        )
    if is_buy and available is not None and quantity > available:
        raise _inventory_error(
            "exceeds_available_quantity",
            f"Maximum available quantity is {available}.",
            listing,
            quantity,
        )
    return quantity


@transaction.atomic
def decrement_stock(listing, quantity):
    """Atomically decrement finite stock. Rent/lease callers must not use this."""
    locked = type(listing).objects.select_for_update().get(pk=listing.pk)
    if locked.available_quantity is None:
        return locked
    if locked.available_quantity < quantity:
        raise InsufficientStock(
            f"Insufficient stock for listing {locked.pk}: "
            f"requested {quantity}, available {locked.available_quantity}."
        )
    type(listing).objects.filter(pk=locked.pk).update(
        available_quantity=F("available_quantity") - quantity
    )
    locked.refresh_from_db(fields=["available_quantity"])
    return locked


@transaction.atomic
def restore_stock(listing, quantity):
    """Restore finite stock. No-op when stock is unlimited."""
    locked = type(listing).objects.select_for_update().get(pk=listing.pk)
    if locked.available_quantity is None:
        return locked
    type(listing).objects.filter(pk=locked.pk).update(
        available_quantity=F("available_quantity") + quantity
    )
    locked.refresh_from_db(fields=["available_quantity"])
    return locked


@transaction.atomic
def restore_order_stock(order):
    """Restore stock once for every decremented item on an order."""
    items = list(
        order.items.filter(stock_decremented=True)
        .exclude(listing__isnull=True)
        .select_for_update()
        .select_related("listing")
    )
    for item in items:
        restore_stock(item.listing, item.quantity)
        item.stock_decremented = False
        item.save(update_fields=["stock_decremented"])
