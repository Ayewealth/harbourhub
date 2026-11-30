from decimal import Decimal

from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field
from .models import BankAccount, VendorEarning, Payout, VendorWallet, WalletTransaction
from apps.core.currency import CurrencyConverterMixin


class BankAccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = BankAccount
        fields = (
            'id', 'account_name', 'account_number',
            'bank_name', 'bank_code', 'is_default',
            'is_verified', 'created_at',
        )
        read_only_fields = ('id', 'is_verified', 'created_at')

    def validate_account_number(self, value):
        if not value.isdigit():
            raise serializers.ValidationError(
                "Account number must contain only digits.")
        if len(value) != 10:
            raise serializers.ValidationError(
                "Account number must be 10 digits.")
        return value


class BankAccountSetDefaultSerializer(serializers.Serializer):
    pass  # no body needed


class VendorEarningSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ['gross_amount', 'commission_amount', 'net_amount']

    listing_title = serializers.CharField(
        source='listing.title', read_only=True)
    listing_thumbnail = serializers.SerializerMethodField()
    listing_category = serializers.CharField(
        source='listing.category.name', read_only=True)
    order_number = serializers.CharField(
        source='order.order_number', read_only=True)

    class Meta:
        model = VendorEarning
        fields = (
            'id', 'order', 'order_number', 'listing',
            'listing_title', 'listing_thumbnail', 'listing_category',
            'earning_type', 'gross_amount', 'commission_rate',
            'commission_amount', 'net_amount', 'currency',
            'status', 'available_at', 'created_at',
        )
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_listing_thumbnail(self, obj):
        if obj.listing:
            primary = obj.listing.images.filter(is_primary=True).first()
            if primary:
                request = self.context.get('request')
                return request.build_absolute_uri(
                    primary.image.url) if request else primary.image.url
        return None


class PayoutSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ['amount']

    bank_account_details = BankAccountSerializer(
        source='bank_account', read_only=True)
    destination = serializers.CharField(
        source='bank_account.bank_name', read_only=True)
    account_number = serializers.CharField(
        source='bank_account.account_number', read_only=True)

    class Meta:
        model = Payout
        fields = (
            'id', 'amount', 'currency', 'status',
            'bank_account', 'bank_account_details',
            'destination', 'account_number',
            'reference', 'failure_reason', 'receipt_url',
            'settlement_reference', 'paid_by', 'paid_at',
            'processed_at', 'created_at',
        )
        read_only_fields = (
            'id', 'status', 'reference', 'failure_reason',
            'receipt_url', 'settlement_reference', 'paid_by', 'paid_at',
            'processed_at', 'created_at',
        )


class PayoutCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payout
        fields = ('amount', 'bank_account')

    def validate_bank_account(self, value):
        user = self.context['request'].user
        if value.user != user:
            raise serializers.ValidationError(
                "Bank account does not belong to you.")
        return value

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                "Amount must be greater than zero.")
        return value

    def validate(self, attrs):
        user = self.context['request'].user
        store = getattr(user, 'store', None)
        if store is None:
            raise serializers.ValidationError(
                {'store': 'No store is associated with this account.'})

        # Resolve the destination before any wallet movement. A caller may
        # omit ``bank_account`` only when the vendor has a default account.
        bank_account = attrs.get('bank_account')
        if bank_account is None:
            bank_account = BankAccount.objects.filter(
                user=user, is_default=True
            ).order_by('-created_at').first()
        if bank_account is None:
            raise serializers.ValidationError({
                'bank_account': (
                    'A bank account is required. Supply bank_account or set '
                    'a default bank account.'
                )
            })
        attrs['bank_account'] = bank_account

        # Reads only; the view re-checks under a row lock before debiting.
        wallet = VendorWallet.objects.filter(store=store).first()
        available = wallet.available_balance if wallet else Decimal('0.00')
        if attrs['amount'] > available:
            raise serializers.ValidationError(
                f"Insufficient balance. Available: {available}")
        return attrs


class EarningsSummarySerializer(CurrencyConverterMixin, serializers.Serializer):
    monetary_fields = [
        'total_revenue', 'pending_balance', 'available_balance',
        'total_withdrawn',
    ]

    total_revenue = serializers.DecimalField(max_digits=14, decimal_places=2)
    pending_balance = serializers.DecimalField(
        max_digits=14, decimal_places=2)
    available_balance = serializers.DecimalField(
        max_digits=14, decimal_places=2)
    total_withdrawn = serializers.DecimalField(
        max_digits=14, decimal_places=2)
    revenue_change_percent = serializers.FloatField()
    currency = serializers.CharField()


class WalletTransactionSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ['amount']

    transaction_type_display = serializers.CharField(
        source='get_transaction_type_display', read_only=True)
    # Declared so the stored denomination reaches the mixin (and the schema)
    # before it rewrites ``currency`` to the caller's display currency.
    currency = serializers.CharField(
        source='wallet.currency', read_only=True)

    class Meta:
        model = WalletTransaction
        fields = (
            'id', 'transaction_type', 'transaction_type_display',
            'amount', 'currency', 'description', 'reference_id', 'created_at'
        )


class VendorWalletSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ['pending_balance', 'available_balance', 'total_withdrawn']

    transactions = WalletTransactionSerializer(many=True, read_only=True)

    class Meta:
        model = VendorWallet
        fields = (
            'id', 'pending_balance', 'available_balance',
            'total_withdrawn', 'currency', 'updated_at',
            'transactions'
        )
