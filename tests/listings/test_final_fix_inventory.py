"""Final-review inventory contract fixes: I5, I6, I7, F1b/F4a, F4b, M9."""
from decimal import Decimal

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.commerce.models import Order, Payment, Refund
from apps.commerce.services.refunds import finalize_refund
from apps.messaging.models import Conversation
from tests.factories import (
    CartItemFactory,
    CategoryFactory,
    ListingFactory,
    OrderFactory,
    OrderItemFactory,
    PaymentFactory,
    QuoteRequestFactory,
    StoreFactory,
    UserFactory,
)


def _client(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def _min_error(min_qty, available, requested):
    return {
        "error": f"Minimum order quantity for this item is {min_qty}.",
        "code": "below_min_order_quantity",
        "min_order_quantity": min_qty,
        "available_quantity": available,
        "requested_quantity": requested,
    }


def _out_of_stock(min_qty, requested):
    return {
        "error": "This item is currently out of stock.",
        "code": "out_of_stock",
        "min_order_quantity": min_qty,
        "available_quantity": 0,
        "requested_quantity": requested,
    }


def _exceeds(min_qty, available, requested):
    return {
        "error": f"Maximum available quantity is {available}.",
        "code": "exceeds_available_quantity",
        "min_order_quantity": min_qty,
        "available_quantity": available,
        "requested_quantity": requested,
    }


# --- I5: exact JSON on every path ------------------------------------------

@pytest.mark.django_db
def test_quote_create_below_min_exact_json():
    listing = ListingFactory(min_order_quantity=3, available_quantity=10)
    buyer = UserFactory()

    response = _client(buyer).post(
        reverse("quote-list-create"),
        {"listing": listing.pk, "store": listing.store_id,
         "purchase_type": "buy", "quantity": 1},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == _min_error(3, 10, 1)


@pytest.mark.django_db
def test_quote_create_out_of_stock_and_exceeds_exact_json():
    empty = ListingFactory(available_quantity=0)
    low = ListingFactory(available_quantity=4)
    client = _client(UserFactory())

    out = client.post(
        reverse("quote-list-create"),
        {"listing": empty.pk, "store": empty.store_id,
         "purchase_type": "buy", "quantity": 1},
        format="json",
    )
    over = client.post(
        reverse("quote-list-create"),
        {"listing": low.pk, "store": low.store_id,
         "purchase_type": "buy", "quantity": 9},
        format="json",
    )

    assert out.json() == _out_of_stock(1, 1)
    assert over.json() == _exceeds(1, 4, 9)


@pytest.mark.django_db
def test_unlimited_listing_reports_null_available_quantity():
    listing = ListingFactory(min_order_quantity=5, available_quantity=None)

    response = _client(UserFactory()).post(
        reverse("quote-list-create"),
        {"listing": listing.pk, "store": listing.store_id,
         "purchase_type": "buy", "quantity": 2},
        format="json",
    )

    body = response.json()
    assert body["available_quantity"] is None
    assert body["min_order_quantity"] == 5
    assert body["requested_quantity"] == 2


@pytest.mark.django_db
def test_quote_patch_exact_json():
    listing = ListingFactory(min_order_quantity=2, available_quantity=6)
    quote = QuoteRequestFactory(
        listing=listing, purchase_type="buy", quantity=3
    )

    response = _client(quote.buyer).patch(
        reverse("quote-detail", args=[quote.pk]), {"quantity": 9}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == _exceeds(2, 6, 9)


@pytest.mark.django_db
def test_chat_request_quote_exact_json():
    listing = ListingFactory(min_order_quantity=4, available_quantity=20)
    buyer = UserFactory()
    conversation = Conversation.objects.create(
        buyer=buyer, vendor=listing.store.user, listing=listing,
        store=listing.store,
    )

    response = _client(buyer).post(
        f"/messages/{conversation.pk}/request-quote/",
        {"purchase_type": "buy", "quantity": 1},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == _min_error(4, 20, 1)


@pytest.mark.django_db
def test_cart_add_exact_json():
    listing = ListingFactory(available_quantity=2)

    response = _client(UserFactory()).post(
        reverse("cart-item-add"),
        {"listing": listing.pk, "purchase_type": "buy", "quantity": 5},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == _exceeds(1, 2, 5)


@pytest.mark.django_db
def test_cart_patch_exact_json():
    listing = ListingFactory(available_quantity=3)
    item = CartItemFactory(listing=listing, quantity=1)

    response = _client(item.cart.buyer).patch(
        reverse("cart-item-detail", args=[item.pk]),
        {"quantity": 8},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == _exceeds(1, 3, 8)


@pytest.mark.django_db
def test_quote_move_to_cart_exact_json():
    listing = ListingFactory(min_order_quantity=1, available_quantity=1)
    quote = QuoteRequestFactory(
        listing=listing,
        purchase_type="buy",
        quantity=5,
        status="responded",
    )

    response = _client(quote.buyer).post(
        reverse("quote-move-to-cart", args=[quote.pk]), {}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == _exceeds(1, 1, 5)


@pytest.mark.django_db
def test_checkout_exact_json():
    listing = ListingFactory(available_quantity=5)
    item = CartItemFactory(listing=listing, quantity=2)
    listing.available_quantity = 1
    listing.save(update_fields=["available_quantity"])

    response = _client(item.cart.buyer).post(
        reverse("checkout"),
        {"cart_item_ids": [item.pk], "payment_method": "paystack",
         "terms_accepted": True},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == _exceeds(1, 1, 2)


# --- I6 ---------------------------------------------------------------------

@pytest.mark.django_db
def test_listing_patch_rejects_available_below_min():
    listing = ListingFactory()
    response = _client(listing.user).patch(
        f"/listings/{listing.pk}/",
        {"min_order_quantity": 5, "available_quantity": 2},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == {
        "available_quantity": [
            "Available quantity must be at least the minimum order quantity (5)."
        ]
    }


@pytest.mark.django_db
def test_listing_patch_merges_instance_values():
    listing = ListingFactory(min_order_quantity=5, available_quantity=10)
    response = _client(listing.user).patch(
        f"/listings/{listing.pk}/", {"available_quantity": 3}, format="json"
    )

    assert response.status_code == 400
    assert "available_quantity" in response.json()


@pytest.mark.django_db
def test_listing_allows_zero_and_unlimited_available_quantity():
    listing = ListingFactory(min_order_quantity=5, available_quantity=10)
    client = _client(listing.user)

    zero = client.patch(
        f"/listings/{listing.pk}/", {"available_quantity": 0}, format="json"
    )
    unlimited = client.patch(
        f"/listings/{listing.pk}/", {"available_quantity": None}, format="json"
    )

    assert zero.status_code == 200
    assert unlimited.status_code == 200


@pytest.mark.django_db
def test_unrelated_patch_is_allowed_on_listing_stranded_by_a_sale():
    # A sale of 7 from stock 10 with a MoQ of 5 leaves 3: below the MoQ, above 0.
    listing = ListingFactory(min_order_quantity=5, available_quantity=3)
    client = _client(listing.user)

    response = client.patch(
        f"/listings/{listing.pk}/", {"title": "A new title"}, format="json"
    )

    assert response.status_code == 200, response.json()
    listing.refresh_from_db()
    assert listing.title == "A new title"
    assert listing.available_quantity == 3


@pytest.mark.django_db
def test_stock_or_min_edits_on_stranded_listing_are_still_validated():
    listing = ListingFactory(min_order_quantity=5, available_quantity=3)
    client = _client(listing.user)

    same_stock = client.patch(
        f"/listings/{listing.pk}/", {"available_quantity": 3}, format="json"
    )
    same_min = client.patch(
        f"/listings/{listing.pk}/", {"min_order_quantity": 5}, format="json"
    )
    fixed = client.patch(
        f"/listings/{listing.pk}/", {"min_order_quantity": 3}, format="json"
    )

    assert same_stock.status_code == 400
    assert same_min.status_code == 400
    assert fixed.status_code == 200


@pytest.mark.django_db
def test_listing_create_rejects_available_below_min():
    seller = UserFactory(role=User.Role.SELLER)
    StoreFactory(user=seller)
    category = CategoryFactory()

    response = _client(seller).post(
        "/listings/",
        {
            "title": "Bulk bricks", "description": "d", "category": category.id,
            "listing_type": "sell", "price": "10.00", "currency": "NGN",
            "location": "Lagos", "contact_name": "S",
            "contact_email": "s@example.com",
            "min_order_quantity": 10, "available_quantity": 4,
        },
        format="json",
    )

    assert response.status_code == 400
    assert "available_quantity" in response.json()


# --- I7 ---------------------------------------------------------------------

OVERFLOW = {
    "error": "Quantity too large for this item.",
    "code": "amount_overflow",
}


@pytest.mark.django_db
def test_quote_create_overflow_is_clean_400():
    listing = ListingFactory(price=Decimal("9999999999.00"))

    response = _client(UserFactory()).post(
        reverse("quote-list-create"),
        {"listing": listing.pk, "store": listing.store_id,
         "purchase_type": "buy", "quantity": 200},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == OVERFLOW


@pytest.mark.django_db
def test_quote_patch_overflow_is_clean_400():
    listing = ListingFactory(price=Decimal("9999999999.00"))
    quote = QuoteRequestFactory(listing=listing, purchase_type="buy", quantity=1)

    response = _client(quote.buyer).patch(
        reverse("quote-detail", args=[quote.pk]), {"quantity": 200}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == OVERFLOW


@pytest.mark.django_db
def test_cart_add_overflow_is_clean_400():
    listing = ListingFactory(price=Decimal("9999999999.00"))

    response = _client(UserFactory()).post(
        reverse("cart-item-add"),
        {"listing": listing.pk, "purchase_type": "buy", "quantity": 200},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == OVERFLOW


@pytest.mark.django_db
def test_checkout_overflow_is_clean_400():
    listing = ListingFactory(price=Decimal("9999999999.00"))
    item = CartItemFactory(
        listing=listing, quantity=200, unit_price=listing.price
    )

    response = _client(item.cart.buyer).post(
        reverse("checkout"),
        {"cart_item_ids": [item.pk], "payment_method": "paystack",
         "terms_accepted": True},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == OVERFLOW


@pytest.mark.django_db
def test_quantity_is_capped_and_schema_minimum_is_one():
    listing = ListingFactory()
    client = _client(UserFactory())

    response = client.post(
        reverse("quote-list-create"),
        {"listing": listing.pk, "store": listing.store_id,
         "purchase_type": "buy", "quantity": 1_000_001},
        format="json",
    )
    zero = client.post(
        reverse("cart-item-add"),
        {"listing": listing.pk, "purchase_type": "buy", "quantity": 0},
        format="json",
    )

    assert response.status_code == 400
    assert "quantity" in response.json()
    assert zero.status_code == 400
    assert "quantity" in zero.json()


# --- F1b / F4a / F4b --------------------------------------------------------

@pytest.mark.django_db
def test_my_listings_exposes_inventory_fields_and_in_stock():
    listing = ListingFactory(min_order_quantity=2, available_quantity=0)
    unlimited = ListingFactory(
        user=listing.user, store=listing.store, available_quantity=None
    )

    response = _client(listing.user).get("/listings/my_listings/")

    rows = response.json()
    rows = rows["results"] if isinstance(rows, dict) else rows
    by_id = {row["id"]: row for row in rows}
    assert by_id[listing.pk]["min_order_quantity"] == 2
    assert by_id[listing.pk]["available_quantity"] == 0
    assert by_id[listing.pk]["in_stock"] is False
    assert by_id[unlimited.pk]["available_quantity"] is None
    assert by_id[unlimited.pk]["in_stock"] is True


@pytest.mark.django_db
def test_out_of_stock_alias_on_both_listing_views():
    empty = ListingFactory(available_quantity=0)
    stocked = ListingFactory(
        user=empty.user, store=empty.store, available_quantity=5
    )
    client = _client(empty.user)

    def ids(url):
        data = client.get(url).json()
        data = data["results"] if isinstance(data, dict) else data
        return {row["id"] for row in data}

    for base in ("/listings/", "/listings/my_listings/"):
        assert empty.pk in ids(f"{base}?out_of_stock=true")
        assert stocked.pk not in ids(f"{base}?out_of_stock=true")
        assert stocked.pk in ids(f"{base}?out_of_stock=false")
        assert empty.pk not in ids(f"{base}?out_of_stock=false")


# --- M9 ---------------------------------------------------------------------

def _refund_order_with_stock(status):
    listing = ListingFactory(available_quantity=3)
    order = OrderFactory(status=status)
    OrderItemFactory(
        order=order, listing=listing, quantity=2, stock_decremented=True
    )
    payment = PaymentFactory(
        checkout_session=order.checkout_session,
        buyer=order.buyer,
        amount=order.total_amount,
        status=Payment.Status.SUCCESS,
    )
    refund = Refund.objects.create(
        payment=payment, amount=payment.amount, currency="NGN", reason="r"
    )
    return listing, order, refund


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status",
    [Order.Status.PAID, Order.Status.ORDER_CONFIRMED],
)
def test_full_refund_restores_stock_for_unshipped_orders(status):
    listing, order, refund = _refund_order_with_stock(status)

    finalize_refund(refund)

    listing.refresh_from_db()
    assert listing.available_quantity == 5


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status",
    [
        Order.Status.ITEM_DISPATCHED,
        Order.Status.IN_TRANSIT,
        Order.Status.DELIVERED,
        Order.Status.FULFILLED,
    ],
)
def test_full_refund_does_not_restore_stock_for_shipped_orders(status):
    listing, order, refund = _refund_order_with_stock(status)

    finalize_refund(refund)

    listing.refresh_from_db()
    assert listing.available_quantity == 3
