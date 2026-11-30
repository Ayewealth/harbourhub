from django.urls import path

from .views import (
    MarketplaceBreakdownView,
    MoveQuoteToCartView,
    OrderListCreateView,
    OrderMarkShippedView,
    QuoteRequestDetailView,
    QuoteRequestListCreateView,
    QuoteRequestActionView,
    OrderDetailView, OrderCancelView, OrderExtendRentalView,
    OrderItemExtendRentalView, OrderActivityListView, CartView,
    CartItemView, CartItemDetailView,
    CheckoutView,
    PaymentVerifyView,
    RetryPaymentView,
    QuoteRequestVendorUpdateView,
    DisputeListCreateView,
    DisputeDetailView,
    DisputeActionView,
    DisputeCancelView,
    RecentSalesView,
    OrderTrackingDetailView,
    BuyerMyOrdersListView,
    SellerStoreOrdersListView,
    OrderTrackingUpdateView,
    BuyerSentQuotesView,
    SellerReceivedQuotesView,
    OrderInvoicePDFView,
    OrderConfirmReceiptView,
)
from .webhooks import PaystackWebhookLegacyView, PaystackWebhookView

urlpatterns = [
    path("quotes/", QuoteRequestListCreateView.as_view(), name="quote-list-create"),
    path("quotes/sent/", BuyerSentQuotesView.as_view(), name="quotes-sent"),
    path("quotes/received/", SellerReceivedQuotesView.as_view(), name="quotes-received"),
    path("quotes/<int:pk>/", QuoteRequestDetailView.as_view(), name="quote-detail"),
    path("quotes/<int:pk>/vendor-update/",
         QuoteRequestVendorUpdateView.as_view()),
    path("quotes/<int:pk>/move-to-cart/",
         MoveQuoteToCartView.as_view(), name="quote-move-to-cart"),
    path("quotes/<int:pk>/<str:action>/",
         QuoteRequestActionView.as_view(), name="quote-action"),

    # Orders
    path("orders/", OrderListCreateView.as_view(), name="order-list-create"),
    path("orders/my-orders/", BuyerMyOrdersListView.as_view(), name="buyer-my-orders"),
    path("orders/store-orders/", SellerStoreOrdersListView.as_view(), name="seller-store-orders"),
    path("orders/recent-sales/", RecentSalesView.as_view(), name="recent-sales"),
    path("orders/<str:pk_or_num>/", OrderDetailView.as_view(), name="order-detail"),
    path("orders/<str:pk_or_num>/invoice/pdf/", OrderInvoicePDFView.as_view(), name="order-invoice-pdf"),
    path("orders/<str:pk_or_num>/cancel/", OrderCancelView.as_view(), name="order-cancel"),
    path("orders/<str:pk_or_num>/extend-rental/",
         OrderExtendRentalView.as_view(), name="order-extend-rental"),
    path("orders/<str:pk_or_num>/items/<int:item_id>/extend-rental/",
         OrderItemExtendRentalView.as_view(), name="order-item-extend-rental"),
    path("orders/<str:pk_or_num>/activity/",
         OrderActivityListView.as_view(), name="order-activity"),
    path("orders/<str:pk_or_num>/ship/", OrderMarkShippedView.as_view(),
         name="mark-order-as-shipped"),
    path("orders/<str:pk_or_num>/confirm-receipt/",
         OrderConfirmReceiptView.as_view(), name="order-confirm-receipt"),
    path("orders/<str:pk_or_num>/tracking/", OrderTrackingDetailView.as_view(), name="order-tracking-detail"),
    path("orders/<str:pk_or_num>/tracking/update/", OrderTrackingUpdateView.as_view(), name="order-tracking-update"),

    # Cart
    path("cart/", CartView.as_view(), name="cart"),
    path("cart/items/", CartItemView.as_view(), name="cart-item-add"),
    path("cart/items/<int:item_id>/",
         CartItemDetailView.as_view(), name="cart-item-detail"),

    # Checkout & Payment
    path("checkout/", CheckoutView.as_view(), name="checkout"),
    path("checkout/session/<int:session_id>/retry/", RetryPaymentView.as_view(), name="retry-payment"),
    path("payment/verify/<str:reference>/",
         PaymentVerifyView.as_view(), name="payment-verify"),
    path(
        "webhooks/paystack/",
        PaystackWebhookView.as_view(),
        name="paystack-webhook",
    ),
    path(  # deprecated alias
        "payment/webhook/",
        PaystackWebhookLegacyView.as_view(),
        name="paystack-webhook-legacy",
    ),

    # Admin
    path(
        "admin/marketplace-breakdown/",
        MarketplaceBreakdownView.as_view(),
        name="marketplace-breakdown",
    ),

    # Disputes
    path("disputes/", DisputeListCreateView.as_view(), name="dispute-list-create"),
    path("disputes/<int:pk>/", DisputeDetailView.as_view(), name="dispute-detail"),
    path("disputes/<int:pk>/action/", DisputeActionView.as_view(), name="dispute-action"),
    path(
        "disputes/<int:pk>/cancel/",
        DisputeCancelView.as_view(),
        name="dispute-cancel",
    ),
]
