import uuid
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum, F
from django.utils import timezone
from django.shortcuts import get_object_or_404
from dateutil.relativedelta import relativedelta
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiParameter
from rest_framework import generics, permissions, status, filters, serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.financials.tasks import process_payout_task
from apps.notifications.utils import notify_admin_payout_requested

from .serializers import (
    BankAccountSerializer,
    VendorEarningSerializer,
    PayoutSerializer,
    PayoutCreateSerializer,
    EarningsSummarySerializer,
    VendorWalletSerializer,
    WalletTransactionSerializer,
)
from .models import BankAccount, VendorEarning, Payout, WalletTransaction
from .services import payout_dispatch_enabled, wallet_for_store
from apps.admin_panel.permissions import IsAdminOrSuperAdmin
from apps.admin_panel.models import AdminActionLog


class BankAccountListCreateView(generics.ListCreateAPIView):
    serializer_class = BankAccountSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return BankAccount.objects.none()
        return BankAccount.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class BankAccountDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = BankAccountSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return BankAccount.objects.filter(user=self.request.user)


class BankAccountSetDefaultView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(request=None, responses={200: inline_serializer(name='BankAccountSetDefaultResponse', fields={'message': serializers.CharField()})})
    def post(self, request, pk):
        account = get_object_or_404(
            BankAccount, pk=pk, user=request.user)
        BankAccount.objects.filter(
            user=request.user, is_default=True
        ).exclude(pk=pk).update(is_default=False)
        account.is_default = True
        account.save(update_fields=['is_default'])
        return Response({'message': 'Default bank account updated.'})


class EarningsListView(generics.ListAPIView):
    serializer_class = VendorEarningSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['status', 'earning_type']
    ordering_fields = ['created_at', 'net_amount']
    ordering = ['-created_at']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return VendorEarning.objects.none()
        return VendorEarning.objects.filter(
            vendor=self.request.user
        ).select_related('order', 'listing', 'listing__category')


class EarningsSummaryView(APIView):
    """Returns earnings metrics from the VendorWallet."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses={200: EarningsSummarySerializer})
    def get(self, request):
        store = getattr(request.user, 'store', None)
        wallet = wallet_for_store(store, user=request.user) if store else None

        # For % change, we still need to query earnings records
        now = timezone.now()
        start_of_this_month = now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0)
        start_of_last_month = start_of_this_month - relativedelta(months=1)

        qs = VendorEarning.objects.filter(vendor=request.user)

        this_month = qs.filter(
            created_at__gte=start_of_this_month
        ).aggregate(t=Sum('net_amount'))['t'] or Decimal('0')

        last_month = qs.filter(
            created_at__gte=start_of_last_month,
            created_at__lt=start_of_this_month
        ).aggregate(t=Sum('net_amount'))['t'] or Decimal('0')

        def pct_change(current, previous):
            if previous == 0:
                return 100.0 if current > 0 else 0.0
            return round(float((current - previous) / previous * 100), 1)

        return Response({
            'total_revenue': (
                wallet.available_balance + wallet.total_withdrawn
                if wallet else Decimal('0.00')
            ),
            'pending_balance': (
                wallet.pending_balance if wallet else Decimal('0.00')
            ),
            'available_balance': (
                wallet.available_balance if wallet else Decimal('0.00')
            ),
            'total_withdrawn': (
                wallet.total_withdrawn if wallet else Decimal('0.00')
            ),
            'revenue_change_percent': pct_change(this_month, last_month),
            'currency': wallet.currency if wallet else 'NGN',
        })


class PayoutListCreateView(generics.ListCreateAPIView):
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['status']

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return PayoutCreateSerializer
        return PayoutSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Payout.objects.none()
        return Payout.objects.filter(
            vendor=self.request.user
        ).select_related('bank_account')

    def perform_create(self, serializer):
        from rest_framework.exceptions import ValidationError

        from .models import VendorWallet, WalletTransaction
        from .services import allocate_payout

        user = self.request.user
        amount = serializer.validated_data['amount']
        if amount <= 0:
            raise ValidationError(
                {'amount': 'Amount must be greater than zero.'})

        with transaction.atomic():
            store = getattr(user, 'store', None)
            if store is None:
                raise ValidationError(
                    {'store': 'No store is associated with this account.'})

            # Lock without creating: a missing wallet means zero balance.
            wallet = VendorWallet.objects.select_for_update().filter(
                store=store).first()
            if wallet is None or wallet.available_balance < amount:
                available = wallet.available_balance if wallet else Decimal('0.00')
                raise ValidationError(
                    f"Insufficient balance. Available: {available}")

            payout = serializer.save(
                vendor=user,
                store=store,
                amount=amount,
                reference=f"PO-{uuid.uuid4().hex[:12].upper()}",
            )
            try:
                allocate_payout(payout)
            except ValueError:
                raise ValidationError({
                    'amount': (
                        'This payout cannot be covered by released earnings. '
                        'Refresh the wallet and try again.'
                    )
                })

            VendorWallet.objects.filter(pk=wallet.pk).update(
                available_balance=F('available_balance') - amount
            )
            WalletTransaction.objects.create(
                wallet=wallet,
                transaction_type=WalletTransaction.Type.PAYOUT,
                amount=-amount,
                description=f"Payout request {payout.reference}",
                reference_id=str(payout.id)
            )

        # Trigger async transfer
        notify_admin_payout_requested(payout)
        if payout_dispatch_enabled():
            process_payout_task.delay(payout.id)


class BankListView(APIView):
    """Fetch supported banks from Paystack."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses={200: inline_serializer(name='BankResponse', fields={'name': serializers.CharField(), 'code': serializers.CharField(), 'id': serializers.IntegerField(), 'active': serializers.BooleanField()}, many=True)})
    def get(self, request):
        from apps.commerce.paystack import list_banks
        banks = list_banks()
        return Response(banks)


class ResolveAccountView(APIView):
    """Verify a bank account number."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter('account_number', type=str),
            OpenApiParameter('bank_code', type=str)
        ],
        responses={200: inline_serializer(name='ResolveAccountResponse', fields={'account_name': serializers.CharField(), 'account_number': serializers.CharField()})}
    )
    def get(self, request):
        from apps.commerce.paystack import resolve_account
        account_number = request.query_params.get('account_number')
        bank_code = request.query_params.get('bank_code')

        if not account_number or not bank_code:
            return Response(
                {'error': 'account_number and bank_code are required'},
                status=400
            )

        data = resolve_account(account_number, bank_code)
        if data:
            return Response(data)
        return Response(
            {'error': 'Could not resolve account'},
            status=400
        )


class VendorWalletView(generics.RetrieveAPIView):
    """Retrieve current vendor wallet balance and recent transactions."""
    serializer_class = VendorWalletSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        store = getattr(self.request.user, 'store', None)
        if store is None:
            from django.http import Http404
            raise Http404('No store wallet for this account.')
        return wallet_for_store(store, user=self.request.user)


class WalletTransactionListView(generics.ListAPIView):
    """List all wallet transactions for the vendor."""
    serializer_class = WalletTransactionSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['transaction_type']
    ordering_fields = ['created_at', 'amount']
    ordering = ['-created_at']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return WalletTransaction.objects.none()
        store = getattr(self.request.user, 'store', None)
        if store is None:
            return WalletTransaction.objects.none()
        wallet = wallet_for_store(store, user=self.request.user)
        return wallet.transactions.all()


class PayoutFreezeView(APIView):
    permission_classes = [IsAdminOrSuperAdmin]

    @extend_schema(
        request=inline_serializer(name='PayoutFreezeRequest', fields={'reason': serializers.CharField(required=False)}),
        responses={200: inline_serializer(name='PayoutFreezeResponse', fields={'message': serializers.CharField(), 'status': serializers.CharField()})}
    )
    def post(self, request, pk):
        payout = get_object_or_404(Payout, pk=pk)

        if payout.status == Payout.Status.FROZEN:
            return Response({'error': 'Payout is already frozen.'}, status=status.HTTP_400_BAD_REQUEST)
        if payout.status in [Payout.Status.PAID, Payout.Status.FAILED]:
            return Response(
                {'error': f'Cannot freeze a {payout.status} payout.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        reason = request.data.get('reason', '')
        payout.status = Payout.Status.FROZEN
        payout.failure_reason = reason or 'Frozen by admin'
        payout.save(update_fields=['status', 'failure_reason'])

        AdminActionLog.log_action(
            admin_user=request.user,
            action_type=AdminActionLog.ActionType.USER_BANNED,
            description=f"Froze payout #{payout.id} ({payout.amount}). Reason: {reason}",
        )

        return Response({
            'message': 'Payout frozen successfully.',
            'status': payout.status,
        })


class PayoutUnfreezeView(APIView):
    permission_classes = [IsAdminOrSuperAdmin]

    @extend_schema(request=None, responses={200: inline_serializer(name='PayoutUnfreezeResponse', fields={'message': serializers.CharField(), 'status': serializers.CharField()})})
    def post(self, request, pk):
        payout = get_object_or_404(Payout, pk=pk)

        if payout.status != Payout.Status.FROZEN:
            return Response({'error': 'Payout is not frozen.'}, status=status.HTTP_400_BAD_REQUEST)

        payout.status = Payout.Status.REQUESTED
        payout.save(update_fields=['status'])

        if payout_dispatch_enabled():
            process_payout_task.delay(payout.id)
        else:
            notify_admin_payout_requested(payout)

        AdminActionLog.log_action(
            admin_user=request.user,
            action_type=AdminActionLog.ActionType.USER_UNBANNED,
            description=f"Unfroze payout #{payout.id} ({payout.amount}).",
        )

        return Response({
            'message': 'Payout unfrozen successfully.',
            'status': payout.status,
        })

