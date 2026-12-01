"""Schema contract for the final-review fixes (E5/M14, I2, I7)."""
import pytest
from drf_spectacular.generators import SchemaGenerator

LEGACY_FIELDS = (
    "email_newsletter",
    "email_promotions",
    "email_order_updates",
    "email_unsubscribe_all",
)


@pytest.fixture(scope="module")
def schema(django_db_blocker):
    with django_db_blocker.unblock():
        return SchemaGenerator().get_schema(request=None, public=True)


def test_legacy_email_preference_fields_are_marked_deprecated(schema):
    properties = schema["components"]["schemas"]["UserPreference"]["properties"]

    for name in LEGACY_FIELDS:
        assert properties[name]["deprecated"] is True
        assert "Deprecated: use /notifications/preferences/" in properties[name][
            "description"
        ]


@pytest.mark.parametrize(
    "component", ["QuoteRequestCreateRequest", "CartItemCreateRequest"]
)
def test_quantity_minimum_is_one_and_capped(schema, component):
    quantity = schema["components"]["schemas"][component]["properties"]["quantity"]

    assert quantity["minimum"] == 1
    assert quantity["maximum"] == 1000000


@pytest.mark.parametrize(
    "component", ["CheckoutResponse", "Order", "OrderListTrackingSummary"]
)
def test_checkout_session_summary_fields_are_documented(schema, component):
    properties = schema["components"]["schemas"][component]["properties"]

    for name in (
        "checkout_session_status",
        "checkout_session_expires_at",
        "checkout_session_total",
        "checkout_session_currency",
        "checkout_session_order_count",
    ):
        assert name in properties


def test_my_listing_documents_inventory_fields(schema):
    properties = schema["components"]["schemas"]["MyListing"]["properties"]

    for name in ("min_order_quantity", "available_quantity", "in_stock"):
        assert name in properties


def test_unsubscribe_route_is_public(schema):
    operation = schema["paths"]["/notifications/unsubscribe/"]["get"]

    assert operation.get("security") == [{}] or not operation.get("security")
