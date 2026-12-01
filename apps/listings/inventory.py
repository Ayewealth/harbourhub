from django.db import transaction
from django.db.models import F
from rest_framework import serializers


class InsufficientStock(ValueError):
    """Internal signal: finite stock is lower than the requested quantity."""


def _inventory_error(code, message, listing, quantity):
    return serializers.ValidationError({
        "error": message,
        "code": code,
        "min_order_quantity": listing.min_order_quantity,
        "available_quantity": listing.available_quantity,
        "requested_quantity": quantity,
    })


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
    if quantity < listing.min_order_quantity:
        raise _inventory_error(
            "below_min_order_quantity",
            f"Minimum order quantity is {listing.min_order_quantity}.",
            listing,
            quantity,
        )

    # Rent/lease/hire never decrement stock, so they are not blocked by it.
    is_buy = purchase_type is None or str(purchase_type).lower() == "buy"
    if (
        is_buy
        and listing.available_quantity is not None
        and quantity > listing.available_quantity
    ):
        raise _inventory_error(
            "insufficient_stock",
            "Requested quantity exceeds available stock.",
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
