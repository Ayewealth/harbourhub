# Production Reliability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the approved manual-first payout flow, atomic checkout sessions, listing MoQ/stock enforcement, preference-driven notification email, and owner-only webhook registration without data resets.

**Architecture:** Each workstream is an independently testable phase with its own migration and commit. Existing app boundaries are preserved: money logic stays in `apps/financials`, checkout logic in `apps/commerce`, inventory fields/filters in `apps/listings`, notification dispatch in `apps/notifications`, and dashboard permissions in `apps/admin_panel`.

**Tech Stack:** Django 5.x, Django REST Framework, Celery, django-celery-beat, PostgreSQL, pytest, drf-spectacular.

## Global Constraints

- No data resets; all database changes are additive/reconciling migrations.
- Buyer pays no fees; platform earns seller commission only.
- Exchange rates stay on `open.er-api.com`, USD-based, 1-hour cache; fallback table only on API failure and marked `stale: true`.
- Canonical Paystack webhook is `/commerce/webhooks/paystack/`; legacy alias `/commerce/payment/webhook/` remains.
- `PAYSTACK_MAX_TRANSACTION_NGN` defaults to `10_000_000`; no auto-splitting.
- `PAYOUT_DISPATCH_MODE=manual|paystack`, default `manual`.
- Checkout sessions expire 30 minutes after creation.
- `available_quantity=null` means unlimited; `0` means out of stock.
- Rent/lease never decrements stock.
- Transactional in-app and email notifications are forced on; marketing unsubscribe sets `marketing.email=False`.
- Production deploy requires explicit owner approval for each change.

---

## File Structure

Create:

- `apps/listings/inventory.py` — quantity validation and stock mutation helpers.
- `apps/notifications/email.py` — preference-aware email helper and unsubscribe token utilities.
- `apps/notifications/signals.py` — default preference rows for new users.
- `apps/admin_panel/webhook_permissions.py` — owner-only permission class.
- `tests/financials/test_payout_dispatch_mode.py`
- `tests/financials/test_payout_settlement_proof.py`
- `tests/commerce/test_checkout_session_expiry.py`
- `tests/commerce/test_checkout_session_contract.py`
- `tests/listings/test_inventory.py`
- `tests/notifications/test_preference_email.py`
- `tests/admin_panel/test_owner_webhook_registration.py`

Modify:

- `hb/settings.py`
- `apps/financials/models.py`
- `apps/financials/services.py`
- `apps/financials/views.py`
- `apps/admin_panel/models.py`
- `apps/admin_panel/serializers.py`
- `apps/admin_panel/views.py`
- `apps/admin_panel/urls.py`
- `apps/commerce/models.py`
- `apps/commerce/urls.py`
- `apps/commerce/views.py`
- `apps/commerce/serializers.py`
- `apps/commerce/tasks.py`
- `apps/commerce/services/payments.py`
- `apps/commerce/paystack.py`
- `apps/listings/models.py`
- `apps/listings/serializers.py`
- `apps/listings/filters.py`
- `apps/store/serializers.py`
- `apps/messaging/views.py`
- `apps/messaging/serializers.py`
- `apps/notifications/models.py`
- `apps/notifications/apps.py`
- `apps/notifications/views.py`
- `apps/notifications/urls.py`
- `apps/notifications/channels.py`
- `apps/accounts/emails.py`
- `apps/accounts/tasks.py`
- `apps/accounts/serializers.py`
- `apps/admin_panel/tasks.py`
- `apps/inquiries/tasks.py`
- `docs/data-model.md`
- `docs/api/endpoints.md`
- `schema.yml`

---

## Task 1: Manual-first payout dispatch mode

**Files:**

- Modify: `hb/settings.py`
- Modify: `apps/financials/services.py`
- Modify: `apps/financials/views.py`
- Test: `tests/financials/test_payout_dispatch_mode.py`

**Interfaces:**

- Consumes: existing `Payout`, `VendorWallet`, `process_payout_task.delay`, `notify_admin_payout_requested`.
- Produces: `payout_dispatch_enabled() -> bool`; guards around both dispatch call sites.

- [ ] **Step 1: Write failing tests for mode helper and dispatch guards**

Create `tests/financials/test_payout_dispatch_mode.py`:

```python
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.financials.models import (
    BankAccount, Payout, VendorEarning, VendorWallet,
)
from apps.financials.services import payout_dispatch_enabled
from tests.factories import PayoutFactory, StoreFactory, VendorEarningFactory


def _bank(store):
    return BankAccount.objects.create(
        user=store.user,
        store=store,
        account_name="Test Vendor",
        account_number="0123456789",
        bank_name="Test Bank",
        bank_code="058",
        is_default=True,
    )


def _ready_store():
    store = StoreFactory()
    earning = VendorEarningFactory(
        store=store,
        vendor=store.user,
        status=VendorEarning.Status.AVAILABLE,
        net_amount=Decimal("1000.00"),
    )
    earning.released_amount = earning.net_amount
    earning.save(update_fields=["released_amount"])
    wallet = VendorWallet.objects.get(store=store)
    wallet.available_balance = Decimal("1000.00")
    wallet.save(update_fields=["available_balance"])
    return store, _bank(store), earning


@pytest.mark.django_db
def test_payout_dispatch_defaults_to_manual(settings):
    settings.PAYOUT_DISPATCH_MODE = "manual"
    assert payout_dispatch_enabled() is False


@pytest.mark.django_db
def test_payout_dispatch_enabled_only_for_paystack(settings):
    settings.PAYOUT_DISPATCH_MODE = "paystack"
    assert payout_dispatch_enabled() is True
    settings.PAYOUT_DISPATCH_MODE = "manual"
    assert payout_dispatch_enabled() is False


@pytest.mark.django_db
def test_manual_payout_create_does_not_dispatch(settings):
    settings.PAYOUT_DISPATCH_MODE = "manual"
    store, bank, _earning = _ready_store()
    client = APIClient()
    client.force_authenticate(store.user)

    with patch("apps.financials.views.process_payout_task.delay") as delay:
        response = client.post(
            reverse("payout-list-create"),
            {"amount": "100.00", "bank_account": bank.id},
            format="json",
        )

    assert response.status_code == 201
    payout = Payout.objects.get(vendor=store.user)
    assert payout.status == Payout.Status.REQUESTED
    delay.assert_not_called()


@pytest.mark.django_db
def test_automatic_payout_create_dispatches(settings):
    settings.PAYOUT_DISPATCH_MODE = "paystack"
    store, bank, _earning = _ready_store()
    client = APIClient()
    client.force_authenticate(store.user)

    with patch("apps.financials.views.process_payout_task.delay") as delay:
        response = client.post(
            reverse("payout-list-create"),
            {"amount": "100.00", "bank_account": bank.id},
            format="json",
        )

    assert response.status_code == 201
    delay.assert_called_once_with(Payout.objects.get(vendor=store.user).id)


@pytest.mark.django_db
def test_unfreeze_respects_manual_mode(settings, django_user_model):
    settings.PAYOUT_DISPATCH_MODE = "manual"
    admin = django_user_model.objects.create_superuser(
        email="admin@example.com", password="pw"
    )
    payout = PayoutFactory(status=Payout.Status.FROZEN)
    client = APIClient()
    client.force_authenticate(admin)

    with patch("apps.financials.views.process_payout_task.delay") as delay, \
            patch("apps.financials.views.notify_admin_payout_requested") as notify:
        response = client.post(reverse("payout-unfreeze", args=[payout.id]))

    assert response.status_code == 200
    payout.refresh_from_db()
    assert payout.status == Payout.Status.REQUESTED
    delay.assert_not_called()
    notify.assert_called_once()


@pytest.mark.django_db
def test_unfreeze_dispatches_in_paystack_mode(settings, django_user_model):
    settings.PAYOUT_DISPATCH_MODE = "paystack"
    admin = django_user_model.objects.create_superuser(
        email="admin2@example.com", password="pw"
    )
    payout = PayoutFactory(status=Payout.Status.FROZEN)
    client = APIClient()
    client.force_authenticate(admin)

    with patch("apps.financials.views.process_payout_task.delay") as delay, \
            patch("apps.financials.views.notify_admin_payout_requested") as notify:
        response = client.post(reverse("payout-unfreeze", args=[payout.id]))

    assert response.status_code == 200
    delay.assert_called_once_with(payout.id)
    notify.assert_not_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/financials/test_payout_dispatch_mode.py -q`

Expected: FAIL with `ImportError: cannot import name 'payout_dispatch_enabled'`.

- [ ] **Step 3: Add settings and helper**

In `hb/settings.py`, add beside the Paystack settings:

```python
PAYOUT_DISPATCH_MODE = config("PAYOUT_DISPATCH_MODE", default="manual")
```

In `apps/financials/services.py`, add near `money()`:

```python
def payout_dispatch_enabled() -> bool:
    """Return True only when automatic Paystack Transfers are explicitly enabled."""
    from django.conf import settings

    return str(getattr(settings, "PAYOUT_DISPATCH_MODE", "manual")).lower() == "paystack"
```

- [ ] **Step 4: Guard both dispatch call sites**

In `apps/financials/views.py`, add module-level imports (the local import in
`perform_create()` can then be removed):

```python
from apps.notifications.utils import notify_admin_payout_requested

from .services import payout_dispatch_enabled, wallet_for_store
```

`PayoutListCreateView.perform_create()` already calls
`notify_admin_payout_requested(payout)` immediately before the dispatch. Keep
that call and replace only the following dispatch line with:

```python
if payout_dispatch_enabled():
    process_payout_task.delay(payout.id)
```

Replace the dispatch in `PayoutUnfreezeView.post()`. Manual mode re-notifies
finance; Paystack mode requeues the transfer and does not duplicate the alert:

```python
payout.status = Payout.Status.REQUESTED
payout.save(update_fields=["status"])

if payout_dispatch_enabled():
    process_payout_task.delay(payout.id)
else:
    notify_admin_payout_requested(payout)
```

- [ ] **Step 5: Run tests**

Run: `pytest tests/financials/test_payout_dispatch_mode.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add hb/settings.py apps/financials/services.py apps/financials/views.py tests/financials/test_payout_dispatch_mode.py
git commit -m "feat: make payout dispatch manual by default"
```

---

## Task 2: Payout settlement proof fields and admin validation

**Files:**

- Modify: `apps/financials/models.py`
- Modify: `apps/financials/services.py`
- Modify: `apps/financials/serializers.py`
- Modify: `apps/admin_panel/models.py`
- Modify: `apps/admin_panel/serializers.py`
- Modify: `apps/admin_panel/views.py`
- Modify: `apps/admin_panel/urls.py`
- Test: `tests/financials/test_payout_settlement_proof.py`

**Interfaces:**

- Consumes: `settle_payout(payout)`, `AdminMarkPayoutPaidView`.
- Produces: `settle_payout(payout, *, settled_by=None, settlement_reference=None, receipt_url=None)`; `AdminMarkPayoutPaidSerializer`.

- [ ] **Step 1: Write failing tests**

Create `tests/financials/test_payout_settlement_proof.py`:

```python
from decimal import Decimal

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.admin_panel.constants import StaffRole
from apps.admin_panel.models import AdminActionLog, AdminProfile
from apps.financials.models import Payout, PayoutAllocation, VendorEarning
from tests.factories import PayoutFactory, StoreFactory, VendorEarningFactory


def _allocated_payout():
    store = StoreFactory()
    earning = VendorEarningFactory(
        store=store,
        vendor=store.user,
        status=VendorEarning.Status.AVAILABLE,
        net_amount=Decimal("100.00"),
    )
    earning.released_amount = earning.net_amount
    earning.save(update_fields=["released_amount"])
    payout = PayoutFactory(
        store=store,
        vendor=store.user,
        amount=Decimal("100.00"),
        status=Payout.Status.REQUESTED,
    )
    PayoutAllocation.objects.create(
        payout=payout, earning=earning, amount=Decimal("100.00")
    )
    return payout


@pytest.mark.django_db
def test_mark_paid_requires_reference_and_proof(django_user_model):
    admin = django_user_model.objects.create_superuser(
        email="admin@example.com", password="pw"
    )
    payout = _allocated_payout()
    client = APIClient()
    client.force_authenticate(admin)

    response = client.post(
        reverse("admin-mark-payout-paid", args=[payout.id]), {}, format="json"
    )

    assert response.status_code == 400
    assert "settlement_reference" in response.data
    assert "receipt_url" in response.data


@pytest.mark.django_db
def test_mark_paid_records_proof(django_user_model):
    admin = django_user_model.objects.create_superuser(
        email="admin-proof@example.com", password="pw"
    )
    AdminProfile.objects.create(
        user=admin,
        staff_role=StaffRole.SUPER_ADMIN,
        invite_status=AdminProfile.InviteStatus.ACTIVE,
    )
    payout = _allocated_payout()
    client = APIClient()
    client.force_authenticate(admin)

    response = client.post(
        reverse("admin-mark-payout-paid", args=[payout.id]),
        {
            "settlement_reference": "GLOBUS-12345",
            "receipt_url": "https://evidence.example.com/receipt",
        },
        format="json",
    )

    assert response.status_code == 200
    payout.refresh_from_db()
    assert payout.status == Payout.Status.PAID
    assert payout.settlement_reference == "GLOBUS-12345"
    assert payout.receipt_url == "https://evidence.example.com/receipt"
    assert payout.paid_by_id == admin.id
    assert payout.paid_at is not None

    log = AdminActionLog.objects.filter(
        action_type=AdminActionLog.ActionType.PAYOUT_MARKED_PAID
    ).first()
    assert log is not None
    assert "GLOBUS-12345" in log.description
    assert "https://evidence.example.com/receipt" in log.description
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/financials/test_payout_settlement_proof.py -q`

Expected: FAIL with `NoReverseMatch` because the mark-paid route is not named
yet (name only added in Step 7). This is the correct red state.

- [ ] **Step 3: Add model fields and migrations**

In `apps/financials/models.py`, add to `Payout`. `default=""` keeps the
migration non-interactive on a table that already has rows:

```python
settlement_reference = models.CharField(
    max_length=100, blank=True, default=""
)
paid_by = models.ForeignKey(
    settings.AUTH_USER_MODEL,
    on_delete=models.SET_NULL,
    null=True,
    blank=True,
    related_name="settled_payouts",
)
paid_at = models.DateTimeField(null=True, blank=True)
```

In `apps/admin_panel/models.py::AdminActionLog.ActionType`, add under Payments:

```python
PAYOUT_MARKED_PAID = 'payout_marked_paid', _('Payout Marked Paid')
```

Run:

```bash
python manage.py makemigrations financials --name payout_settlement_proof
python manage.py makemigrations admin_panel --name add_payout_marked_paid_action
python manage.py migrate
```

- [ ] **Step 4: Extend settle_payout signature**

In `apps/financials/services.py`, change the signature and final save:

```python
@transaction.atomic
def settle_payout(payout, *, settled_by=None, settlement_reference=None,
                  receipt_url=None):
    """Mark a payout paid and settle only its allocations."""
    from .models import Payout, VendorEarning, VendorWallet, WalletTransaction

    payout = Payout.objects.select_for_update().get(pk=payout.pk)
    if payout.status == Payout.Status.PAID:
        return payout

    # Keep the existing FAILED branch unchanged: a late transfer.success after
    # fail_payout() must re-debit the wallet and re-allocate before settling.
```

At the final save. `None` means “not supplied”, so automatic transfer and
webhook callers do not erase proof captured by a later manual correction:

```python
payout.status = Payout.Status.PAID
payout.processed_at = timezone.now()
payout.paid_at = timezone.now()
payout.paid_by = settled_by
update_fields = ["status", "processed_at", "paid_at", "paid_by"]
if settlement_reference is not None:
    payout.settlement_reference = settlement_reference
    update_fields.append("settlement_reference")
if receipt_url is not None:
    payout.receipt_url = receipt_url
    update_fields.append("receipt_url")
payout.save(update_fields=update_fields)
```

- [ ] **Step 5: Expose settlement fields in `PayoutSerializer`**

In `apps/financials/serializers.py::PayoutSerializer.Meta.fields`, add
`"settlement_reference"`, `"paid_by"`, and `"paid_at"`. Add those three names to
`read_only_fields`.

In `apps/admin_panel/serializers.py::AdminPayoutSerializer.Meta.fields`,
add the same three names so finance staff can see the proof they entered.

- [ ] **Step 6: Add admin request serializer**

In `apps/admin_panel/serializers.py`, add:

```python
class AdminMarkPayoutPaidSerializer(serializers.Serializer):
    settlement_reference = serializers.CharField(max_length=100)
    receipt_url = serializers.URLField()
```

- [ ] **Step 7: Name the mark-paid route**

In `apps/admin_panel/urls.py`, add `name='admin-mark-payout-paid'` to the
`payments/payouts/<int:pk>/mark-paid/` path.

- [ ] **Step 8: Validate and pass proof in the admin view**

In `apps/admin_panel/views.py`, replace the `extend_schema` request declaration and `post()` body of `AdminMarkPayoutPaidView`:

```python
from rest_framework import status

from .serializers import AdminMarkPayoutPaidSerializer

@extend_schema(
    request=AdminMarkPayoutPaidSerializer,
    responses={
        200: inline_serializer(name='AdminMarkPayoutPaidResponse', fields={'message': serializers.CharField()}),
        400: inline_serializer(name='AdminMarkPayoutPaidError', fields={
            'error': serializers.CharField(required=False),
            'settlement_reference': serializers.CharField(required=False),
            'receipt_url': serializers.CharField(required=False),
        })
    }
)
def post(self, request, pk):
    from apps.financials.models import Payout
    from apps.financials.services import settle_payout

    payout = get_object_or_404(Payout, pk=pk)

    serializer = AdminMarkPayoutPaidSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    if payout.status == Payout.Status.PAID:
        return Response(
            {'error': 'Payout already marked as paid.'},
            status=status.HTTP_400_BAD_REQUEST
        )
    if payout.status == Payout.Status.FAILED:
        return Response(
            {'error': 'Failed payouts must be re-requested.'},
            status=status.HTTP_400_BAD_REQUEST
        )
    if payout.status not in (
        Payout.Status.REQUESTED,
        Payout.Status.PROCESSING,
        Payout.Status.FROZEN,
    ):
        return Response(
            {'error': 'Payout cannot be marked paid from this status.'},
            status=status.HTTP_400_BAD_REQUEST
        )
    if not payout.allocations.exists():
        return Response(
            {'error': 'Payout has no allocations and cannot be settled.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    payout = settle_payout(
        payout,
        settled_by=request.user,
        settlement_reference=serializer.validated_data['settlement_reference'],
        receipt_url=serializer.validated_data['receipt_url'],
    )

    from apps.notifications.utils import notify_payout_processed
    notify_payout_processed(payout)

    AdminActionLog.log_action(
        admin_user=request.user,
        action_type=AdminActionLog.ActionType.PAYOUT_MARKED_PAID,
        description=(
            f"Manually marked payout #{payout.pk} as paid. "
            f"Bank reference {payout.settlement_reference}; "
            f"proof {payout.receipt_url}."
        ),
    )

    return Response({'message': 'Payout marked as paid.'})
```

The automatic Paystack-mode caller in `apps/commerce/webhooks.py` keeps calling
`settle_payout()` without proof arguments; with `None` defaults, it neither
erases nor invents proof. `apps/financials/tasks.py` calls `fail_payout()` and
sends notifications, not `settle_payout()`. Manual proof capture is only
required on the admin mark-paid path.

- [ ] **Step 9: Run tests**

Run: `pytest tests/financials/test_payout_settlement_proof.py -q`

Expected: PASS.

- [ ] **Step 10: Commit**

```bash
git add apps/financials/models.py apps/financials/migrations/*_payout_settlement_proof.py apps/financials/services.py apps/financials/serializers.py apps/admin_panel/models.py apps/admin_panel/migrations/*_add_payout_marked_paid_action.py apps/admin_panel/serializers.py apps/admin_panel/views.py apps/admin_panel/urls.py tests/financials/test_payout_settlement_proof.py
git commit -m "feat: require proof when marking payouts paid"
```

---

## Task 3: CheckoutSession status, expiry, and periodic expiry task

**Files:**

- Modify: `apps/commerce/models.py`
- Modify: `apps/commerce/views.py`
- Modify: `apps/commerce/tasks.py`
- Modify: `apps/commerce/services/payments.py`
- Modify: `apps/commerce/webhooks.py`
- Modify: `hb/settings.py`
- Create migration: `apps/commerce/migrations/0016_checkout_session_status_expiry.py`
- Create migration: `apps/commerce/migrations/0017_backfill_checkout_session_expiry.py`
- Create migration: `apps/commerce/migrations/0018_create_checkout_expiry_periodic_task.py`
- Test: `tests/commerce/test_checkout_session_expiry.py`

**Interfaces:**

- Consumes: `CheckoutSession`, `Order.Status.PENDING_PAYMENT`, `transition()`.
- Produces: `CheckoutSession.Status`, `expire_checkout_sessions_task()`.

- [ ] **Step 1: Write failing test**

Create `tests/commerce/test_checkout_session_expiry.py`:

```python
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.commerce.models import CheckoutSession, Order, OrderActivity
from apps.commerce.tasks import expire_checkout_sessions_task
from tests.factories import OrderFactory


@pytest.mark.django_db
def test_expire_task_marks_session_and_cancels_pending_order():
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    session = order.checkout_session
    session.expires_at = timezone.now() - timedelta(minutes=1)
    session.status = CheckoutSession.Status.PENDING
    session.save(update_fields=["expires_at", "status"])

    expire_checkout_sessions_task()

    session.refresh_from_db()
    order.refresh_from_db()
    assert session.status == CheckoutSession.Status.EXPIRED
    assert session.cancelled_at is not None
    assert order.status == Order.Status.CANCELLED
    assert OrderActivity.objects.filter(order=order).exists()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/commerce/test_checkout_session_expiry.py -q`

Expected: FAIL with `ImportError: cannot import name 'expire_checkout_sessions_task'`.

- [ ] **Step 3: Add model fields**

In `apps/commerce/models.py::CheckoutSession`, add:

```python
class Status(models.TextChoices):
    PENDING = "pending", "Pending"
    PAID = "paid", "Paid"
    CANCELLED = "cancelled", "Cancelled"
    EXPIRED = "expired", "Expired"
```

Add fields:

```python
status = models.CharField(
    max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
)
expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
paid_at = models.DateTimeField(null=True, blank=True)
cancelled_at = models.DateTimeField(null=True, blank=True)
```

Run:

```bash
python manage.py makemigrations commerce --name checkout_session_status_expiry
python manage.py migrate
```

Still in Step 3, add the required data backfill for existing live rows. Create
`apps/commerce/migrations/0017_backfill_checkout_session_expiry.py`:

```python
from datetime import timedelta

from django.db import migrations
from django.utils import timezone


def backfill_expiry(apps, schema_editor):
    CheckoutSession = apps.get_model("commerce", "CheckoutSession")
    now = timezone.now()

    for session in CheckoutSession.objects.filter(
        expires_at__isnull=True
    ).iterator():
        session.expires_at = session.created_at + timedelta(minutes=30)
        session.save(update_fields=["expires_at"])

    # Mark stale pending sessions expired, but leave their orders untouched for
    # manual reconciliation; never auto-cancel live orders in a migration.
    CheckoutSession.objects.filter(
        status="pending", expires_at__lte=now
    ).update(status="expired")


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0016_checkout_session_status_expiry"),
    ]

    operations = [
        migrations.RunPython(backfill_expiry, migrations.RunPython.noop),
    ]
```

- [ ] **Step 4: Set expiry when creating sessions**

`apps/commerce/views.py` already imports `timedelta`, `timezone`, and
`transaction`. Replace session creation:

```python
checkout_session = CheckoutSession.objects.create(
    buyer=request.user,
    total_amount=grand_total,
    currency="NGN",
    expires_at=timezone.now() + timedelta(minutes=30),
)
```

- [ ] **Step 5: Add expiry task**

In `apps/commerce/tasks.py`, add:

```python
@shared_task(name="apps.commerce.tasks.expire_checkout_sessions_task")
def expire_checkout_sessions_task():
    """Expire stale checkout sessions and cancel their pending orders."""
    from apps.commerce.models import CheckoutSession, Order, Payment
    from apps.commerce.services.orders import transition
    from apps.notifications.utils import notify_order_cancelled

    now = timezone.now()
    stale = CheckoutSession.objects.filter(
        status=CheckoutSession.Status.PENDING,
        expires_at__lte=now,
    )

    with transaction.atomic():
        for session in stale.select_for_update():
            # A successful gateway charge must never be cancelled by expiry.
            if Payment.objects.filter(
                checkout_session=session, status=Payment.Status.SUCCESS
            ).exists():
                session.status = CheckoutSession.Status.PAID
                session.paid_at = now
                session.save(update_fields=["status", "paid_at"])
                continue

            session.status = CheckoutSession.Status.EXPIRED
            session.cancelled_at = now
            session.save(update_fields=["status", "cancelled_at"])

            for order in session.orders.filter(status=Order.Status.PENDING_PAYMENT):
                transition(
                    order,
                    "order_cancelled",
                    reason="Checkout session expired.",
                    message="Order cancelled because the checkout session expired.",
                )
                notify_order_cancelled(order, None)
```

- [ ] **Step 6: Mark sessions paid during payment finalization**

In `apps/commerce/services/payments.py`:

1. Add the exception beside `PaymentAmountMismatch`:

```python
class CheckoutSessionClosed(ValueError):
    """A successful charge arrived after the session expired or was cancelled."""
```

2. Import `CheckoutSession` from `..models` alongside `Order`, `OrderActivity`,
   and `Payment`.

3. Immediately after re-fetching the locked payment, close the late-payment
   loophole before any order is marked paid:

```python
checkout_session = payment.checkout_session
if checkout_session and checkout_session.status in (
    CheckoutSession.Status.EXPIRED,
    CheckoutSession.Status.CANCELLED,
):
    raise CheckoutSessionClosed(
        f"Payment {payment.reference} arrived after checkout session "
        f"{checkout_session.pk} was {checkout_session.status}."
    )
```

4. After the loop that sets orders to `PAID`, add:

```python
if checkout_session is not None:
    checkout_session.status = CheckoutSession.Status.PAID
    checkout_session.paid_at = timezone.now()
    checkout_session.save(update_fields=["status", "paid_at"])
```

In `apps/commerce/webhooks.py::_handle_charge_success()`, catch
`CheckoutSessionClosed` with the same generic refund helper that Task 5 uses
for `StockUnavailableAtPayment`; see Task 5 Step 9.

- [ ] **Step 7: Register beat schedule for new and existing deployments**

In `hb/settings.py::CELERY_BEAT_SCHEDULE`, add:

```python
"expire-checkout-sessions-every-minute": {
    "task": "apps.commerce.tasks.expire_checkout_sessions_task",
    "schedule": crontab(minute="*"),
},
```

Because production uses `django_celery_beat.schedulers:DatabaseScheduler`, the
static entry alone is not enough for an already-running deployment. Create
`apps/commerce/migrations/0018_create_checkout_expiry_periodic_task.py`:

```python
from django.db import migrations


def create_periodic_task(apps, schema_editor):
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    crontab, _ = CrontabSchedule.objects.get_or_create(
        minute="*", hour="*", day_of_week="*",
        day_of_month="*", month_of_year="*",
    )
    PeriodicTask.objects.update_or_create(
        name="expire-checkout-sessions-every-minute",
        defaults={
            "task": "apps.commerce.tasks.expire_checkout_sessions_task",
            "crontab": crontab,
            "enabled": True,
        },
    )


class Migration(migrations.Migration):
    dependencies = [
        ("commerce", "0017_backfill_checkout_session_expiry"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(
            create_periodic_task, migrations.RunPython.noop
        ),
    ]
```

- [ ] **Step 8: Run test**

Run: `pytest tests/commerce/test_checkout_session_expiry.py -q`

Expected: PASS.

- [ ] **Step 9: Commit**

```bash
git add apps/commerce/models.py apps/commerce/migrations/*_checkout_session_status_expiry.py apps/commerce/migrations/*_backfill_checkout_session_expiry.py apps/commerce/views.py apps/commerce/tasks.py apps/commerce/services/payments.py apps/commerce/webhooks.py apps/commerce/migrations/*_create_checkout_expiry_periodic_task.py hb/settings.py tests/commerce/test_checkout_session_expiry.py
git commit -m "feat: expire stale checkout sessions"
```

---

## Task 4: Atomic checkout retry, response contract, and order route resolver

**Files:**

- Modify: `apps/commerce/views.py`
- Modify: `apps/commerce/serializers.py`
- Modify: `apps/commerce/urls.py`
- Test: `tests/commerce/test_checkout_session_contract.py`

**Interfaces:**

- Consumes: `CheckoutSession.Status`, `expire_checkout_sessions_task`, `PaymentVerifyView`.
- Produces: `resolve_order(pk_or_num, user, queryset=None)`, guarded retry behavior, `checkout_session_id` on all verify responses.

- [ ] **Step 1: Write failing tests**

Create `tests/commerce/test_checkout_session_contract.py`:

```python
import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.commerce.models import CheckoutSession, Payment
from tests.factories import OrderFactory, PaymentFactory


@pytest.mark.django_db
def test_retry_rejects_cancelled_session_with_error_body():
    payment = PaymentFactory(
        checkout_session__status=CheckoutSession.Status.CANCELLED
    )
    client = APIClient()
    client.force_authenticate(payment.buyer)

    response = client.post(
        reverse("retry-payment", args=[payment.checkout_session_id]),
        {},
        format="json",
    )

    assert response.status_code == 400
    assert response.data == {
        "error": "This checkout session can no longer be retried."
    }


@pytest.mark.django_db
def test_retry_rejects_successful_payment_with_error_body():
    payment = PaymentFactory(
        status=Payment.Status.SUCCESS,
        checkout_session__status=CheckoutSession.Status.PENDING,
    )
    client = APIClient()
    client.force_authenticate(payment.buyer)

    response = client.post(
        reverse("retry-payment", args=[payment.checkout_session_id]),
        {},
        format="json",
    )

    assert response.status_code == 400
    assert response.data == {"error": "Payment already successful."}


@pytest.mark.django_db
def test_payment_verify_404_includes_null_checkout_session_id():
    client = APIClient()
    client.force_authenticate(PaymentFactory().buyer)

    response = client.get(reverse("payment-verify", args=["PAY-MISSING"]))

    assert response.status_code == 404
    assert "checkout_session_id" in response.data
    assert response.data["checkout_session_id"] is None


@pytest.mark.django_db
def test_order_detail_accepts_order_number():
    order = OrderFactory(status="paid")
    client = APIClient()
    client.force_authenticate(order.buyer)

    response = client.get(reverse("order-detail", args=[order.order_number]))

    assert response.status_code == 200
    assert response.data["id"] == order.id
```

- [ ] **Step 2: Run tests to verify failures**

Run: `pytest tests/commerce/test_checkout_session_contract.py -q`

Expected: FAIL on cancelled retry body, 404 body, and order-number route.

- [ ] **Step 3: Add order resolver**

In `apps/commerce/views.py`, add near `_parse_expected_date()`:

```python
def resolve_order(pk_or_num, user, queryset=None):
    """Resolve an order by numeric id or order_number for the given user."""
    from django.db.models import Q

    base = queryset if queryset is not None else Order.objects.all()
    visible = base.filter(
        Q(buyer=user) | Q(seller=user) | Q(store__user=user)
    ).distinct()
    if str(pk_or_num).isdigit():
        return get_object_or_404(visible, pk=int(pk_or_num))
    return get_object_or_404(visible, order_number=str(pk_or_num))
```

Admin-only callers should pass an unfiltered queryset explicitly; do not use
`user.is_staff` as a bypass here because `OrderDetailView.get_queryset()` is
already buyer/seller scoped.

- [ ] **Step 4: Guard retry**

Replace the beginning of `RetryPaymentView.post()`, keeping the existing local
import on the first line:

```python
from apps.commerce.models import CheckoutSession, Payment

session = get_object_or_404(
    CheckoutSession, id=session_id, buyer=request.user
)
if session.status in (
    CheckoutSession.Status.PAID,
    CheckoutSession.Status.CANCELLED,
    CheckoutSession.Status.EXPIRED,
):
    return Response(
        {"error": "This checkout session can no longer be retried."},
        status=status.HTTP_400_BAD_REQUEST,
    )

payment = get_object_or_404(
    Payment, checkout_session=session, buyer=request.user
)
if payment.status == Payment.Status.SUCCESS:
    session.status = CheckoutSession.Status.PAID
    session.paid_at = payment.paid_at or timezone.now()
    session.save(update_fields=["status", "paid_at"])
    return Response(
        {"error": "Payment already successful."},
        status=status.HTTP_400_BAD_REQUEST,
    )
```

This keeps both retry rejections as `{"error": "..."}` bodies, matching the
spec; do not add a `message` key to them. Extend the view's `extend_schema`
responses at the same time so the generated schema documents both the success
and the structured `400` bodies:

```python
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
```

The optional `code`, `amount`, `limit`, and `currency` fields document the
unchanged gateway-limit payload.

Before saving the reinitialized payment:

```python
payment.status = Payment.Status.PENDING
payment.save(update_fields=[
    "reference",
    "authorization_url",
    "paystack_access_code",
    "gateway_response",
    "status",
])
```

- [ ] **Step 5: Make verify responses uniform**

Replace `PaymentVerifyView.get()` with:

```python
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
```

Update the `extend_schema` responses so every branch documents the nullable id:

```python
200: inline_serializer(name='PaymentVerifyResponse', fields={
    "status": serializers.CharField(),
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
```

- [ ] **Step 6: Add session id to checkout schema**

In `apps/commerce/views.py::CheckoutView` `CheckoutResponse` inline serializer, add:

```python
"checkout_session_id": serializers.IntegerField(allow_null=True),
```

And add this key to the 201 response body:

```python
"checkout_session_id": checkout_session.id,
```

- [ ] **Step 7: Add serializer fields**

In `apps/commerce/serializers.py::OrderSerializer`, declare the integer/null
field explicitly and expose that exact key:

```python
checkout_session_id = serializers.IntegerField(read_only=True, allow_null=True)
```

Add `"checkout_session_id"` to both `Meta.fields` and `Meta.read_only_fields`.
Do not add the `checkout_session` FK as a serializer field; the contract
requires the `checkout_session_id` key on order list/detail, `my-orders`, and
`store-orders`.

In `OrderListTrackingSummarySerializer` (do not set `source` for fields whose
name already matches the model attribute; DRF rejects a same-name source):

```python
id = serializers.IntegerField(read_only=True)
checkout_session_id = serializers.IntegerField(read_only=True, allow_null=True)
purchase_type = serializers.SerializerMethodField()
```

Add to `fields`:

```python
"id",
"checkout_session_id",
"purchase_type",
```

Add method:

```python
@extend_schema_field(serializers.CharField(allow_null=True))
def get_purchase_type(self, obj):
    item = next(iter(obj.items.all()), None)
    return item.purchase_type if item else None
```

- [ ] **Step 8: Change order routes to accept id or order_number**

In `apps/commerce/urls.py`, replace `<int:pk>` with `<str:pk_or_num>` on these
eight routes only: order detail, invoice PDF, cancel, extend rental, item extend
rental (keep `<int:item_id>`), activity, ship, and confirm receipt. Keep literal
routes (`my-orders/`, `store-orders/`, `recent-sales/`) above the dynamic routes.

Update each corresponding view to use the resolver:

- `OrderDetailView`: keep `get_queryset()` and add:

```python
def get_object(self):
    return resolve_order(
        self.kwargs["pk_or_num"], self.request.user, self.get_queryset()
    )
```

  Also change `post(self, request, pk=None)` to
  `post(self, request, pk_or_num=None)` so Django can pass the renamed kwarg.
  `OrderCancelView` inherits this `post()` and needs no separate change.

- Update existing test call sites that still reverse these routes with
  `kwargs={"pk": ...}` to `args=[...]`: `apps/commerce/tests.py` (invoice PDF)
  and `tests/test_money_and_tracking.py` (confirm receipt).
- `OrderExtendRentalView.post(self, request, pk_or_num)`:
  `order = resolve_order(pk_or_num, request.user, Order.objects.filter(buyer=request.user))`
- `OrderItemExtendRentalView.post(self, request, pk_or_num, item_id)`:
  `order = resolve_order(pk_or_num, request.user, Order.objects.filter(buyer=request.user))`
- `OrderMarkShippedView.post(self, request, pk_or_num)`:
  `order = resolve_order(pk_or_num, request.user, Order.objects.filter(seller=request.user))`
- `OrderConfirmReceiptView.post(self, request, pk_or_num)`:
  `order = resolve_order(pk_or_num, request.user)`
- `OrderActivityListView.get_queryset()`: replace `order_id = self.kwargs['pk']`
  and `get_object_or_404(..., pk=order_id)` with
  `order = resolve_order(self.kwargs["pk_or_num"], self.request.user, queryset)`.
- `OrderInvoicePDFView.get(self, request, pk_or_num, ...)`: replace its existing
  lookup with `order = resolve_order(pk_or_num, request.user)` and keep its
  explicit buyer/seller/admin permission check below that line.

- [ ] **Step 9: Cancelling a sibling cancels the session**

In `apps/commerce/views.py::OrderDetailView.post()`, inside the unpaid-status branch, before the single-order transition:

```python
if order.status == Order.Status.PENDING_PAYMENT and order.checkout_session_id:
    from apps.commerce.models import CheckoutSession

    session = order.checkout_session
    if session.status == CheckoutSession.Status.PENDING:
        with transaction.atomic():
            siblings = list(
                session.orders.select_for_update().filter(
                    status=Order.Status.PENDING_PAYMENT
                )
            )
            for sibling in siblings:
                transition(
                    sibling,
                    "order_cancelled",
                    actor=request.user,
                    reason=(request.data.get("reason") or "").strip(),
                    message="Order cancelled because another item in the checkout was cancelled.",
                )
                notify_order_cancelled(sibling, cancelled_by=request.user)
            session.status = CheckoutSession.Status.CANCELLED
            session.cancelled_at = timezone.now()
            session.save(update_fields=["status", "cancelled_at"])
        return Response({
            'message': 'Order and checkout session cancelled successfully',
        })
```

- [ ] **Step 10: Run tests**

Run: `pytest tests/commerce/test_checkout_session_contract.py -q`

Expected: PASS.

- [ ] **Step 11: Commit**

```bash
git add apps/commerce/views.py apps/commerce/serializers.py apps/commerce/urls.py tests/commerce/test_checkout_session_contract.py
git commit -m "feat: harden checkout session retry and order lookup"
```

---

## Task 5: Listing MoQ and stock fields with validation boundaries

**Files:**

- Create: `apps/listings/inventory.py`
- Modify: `apps/listings/models.py`
- Modify: `apps/listings/serializers.py`
- Modify: `apps/listings/filters.py`
- Modify: `apps/store/serializers.py`
- Modify: `apps/commerce/models.py`
- Modify: `apps/commerce/tasks.py`
- Modify: `apps/commerce/views.py`
- Modify: `apps/commerce/serializers.py`
- Modify: `apps/commerce/services/payments.py`
- Modify: `apps/commerce/services/orders.py`
- Modify: `apps/commerce/services/refunds.py`
- Modify: `apps/commerce/webhooks.py`
- Modify: `apps/messaging/views.py`
- Modify: `apps/messaging/serializers.py`
- Test: `tests/listings/test_inventory.py`

**Interfaces:**

- Consumes: `Listing`, `CartItem`, `OrderItem`, `finalize_payment`.
- Produces: `validate_quantity(listing, quantity, purchase_type)`, `decrement_stock(listing, quantity)`, `restore_stock(listing, quantity)`, `restore_order_stock(order)`.

- [ ] **Step 1: Write failing tests**

Create `tests/listings/test_inventory.py`:

```python
import pytest
from rest_framework import serializers

from apps.commerce.models import CartItem, Order
from apps.commerce.services.orders import transition
from apps.commerce.services.payments import finalize_payment
from apps.listings.filters import ListingFilter
from apps.listings.inventory import (
    decrement_stock, restore_order_stock, restore_stock, validate_quantity,
)
from apps.listings.models import Listing
from tests.factories import ListingFactory, OrderFactory, OrderItemFactory, PaymentFactory


@pytest.mark.django_db
def test_validate_quantity_rejects_below_min():
    listing = ListingFactory(min_order_quantity=2, available_quantity=10)

    with pytest.raises(serializers.ValidationError) as exc:
        validate_quantity(listing, 1, CartItem.PurchaseType.BUY)

    assert "below_min_order_quantity" in str(exc.value)


@pytest.mark.django_db
def test_validate_quantity_rejects_out_of_stock():
    listing = ListingFactory(min_order_quantity=1, available_quantity=0)

    with pytest.raises(serializers.ValidationError) as exc:
        validate_quantity(listing, 1, CartItem.PurchaseType.BUY)

    assert "insufficient_stock" in str(exc.value)


@pytest.mark.django_db
def test_validate_quantity_allows_unlimited_stock():
    listing = ListingFactory(min_order_quantity=1, available_quantity=None)

    assert validate_quantity(listing, 999, CartItem.PurchaseType.BUY) == 999


@pytest.mark.django_db
def test_validate_quantity_ignores_stock_for_rent():
    listing = ListingFactory(min_order_quantity=1, available_quantity=0)

    assert validate_quantity(listing, 1, CartItem.PurchaseType.RENT) == 1


@pytest.mark.django_db
def test_decrement_and_restore_finite_stock():
    listing = ListingFactory(available_quantity=5)

    decrement_stock(listing, 2)
    listing.refresh_from_db()
    assert listing.available_quantity == 3

    restore_stock(listing, 2)
    listing.refresh_from_db()
    assert listing.available_quantity == 5


@pytest.mark.django_db
def test_decrement_stock_raises_when_stock_disappears():
    listing = ListingFactory(available_quantity=0)

    with pytest.raises(serializers.ValidationError) as exc:
        decrement_stock(listing, 1)

    assert "insufficient_stock" in str(exc.value)


@pytest.mark.django_db
def test_restore_order_stock_is_idempotent():
    listing = ListingFactory(available_quantity=5)
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    item = OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.BUY,
        quantity=2,
        stock_decremented=True,
    )
    decrement_stock(listing, 2)

    restore_order_stock(order)
    restore_order_stock(order)

    listing.refresh_from_db()
    item.refresh_from_db()
    assert listing.available_quantity == 5
    assert item.stock_decremented is False


@pytest.mark.django_db
def test_cancel_transition_restores_stock():
    listing = ListingFactory(available_quantity=5)
    order = OrderFactory(status=Order.Status.PENDING_PAYMENT)
    OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.BUY,
        quantity=2,
        stock_decremented=True,
    )
    decrement_stock(listing, 2)

    transition(order, "order_cancelled")

    listing.refresh_from_db()
    assert listing.available_quantity == 5


@pytest.mark.django_db
def test_hire_payment_does_not_decrement_stock():
    listing = ListingFactory(available_quantity=5)
    payment = PaymentFactory(amount="1000.00")
    order = OrderFactory(
        checkout_session=payment.checkout_session,
        status=Order.Status.PENDING_PAYMENT,
    )
    OrderItemFactory(
        order=order,
        listing=listing,
        purchase_type=Order.OrderType.HIRE,
        quantity=2,
    )

    finalize_payment(payment, {"amount": 100000})

    listing.refresh_from_db()
    assert listing.available_quantity == 5
    order.refresh_from_db()
    assert order.status == Order.Status.PAID


@pytest.mark.django_db
def test_listing_stock_filters():
    unlimited = ListingFactory(available_quantity=None, min_order_quantity=1)
    low = ListingFactory(available_quantity=2, min_order_quantity=4)
    empty = ListingFactory(available_quantity=0, min_order_quantity=1)

    in_stock = ListingFilter(
        {"in_stock": "true"}, queryset=Listing.objects.all()
    ).qs
    assert unlimited in in_stock and low in in_stock and empty not in in_stock

    min_qty = ListingFilter(
        {"available_quantity_min": "2"}, queryset=Listing.objects.all()
    ).qs
    assert low in min_qty and empty not in min_qty

    moq = ListingFilter(
        {"min_order_quantity_max": "1"}, queryset=Listing.objects.all()
    ).qs
    assert unlimited in moq and low not in moq
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/listings/test_inventory.py -q`

Expected: FAIL with `ModuleNotFoundError: No module named 'apps.listings.inventory'`.

- [ ] **Step 3: Add model fields**

In `apps/listings/models.py::Listing`, add fields and constraint:

```python
min_order_quantity = models.PositiveIntegerField(
    default=1, validators=[MinValueValidator(1)]
)
available_quantity = models.PositiveIntegerField(
    null=True, blank=True, validators=[MinValueValidator(0)]
)
```

Add to `Meta.constraints`:

```python
models.CheckConstraint(
    condition=Q(min_order_quantity__gte=1),
    name="listing_min_order_quantity_gte_1",
),
models.CheckConstraint(
    condition=Q(available_quantity__isnull=True) | Q(available_quantity__gte=0),
    name="listing_available_quantity_non_negative",
),
```

Ensure the file imports `Q` from `django.db.models`.

In `apps/commerce/models.py::OrderItem`, add:

```python
stock_decremented = models.BooleanField(default=False)
```

Run:

```bash
python manage.py makemigrations listings commerce --name listing_moq_stock
python manage.py migrate
```

- [ ] **Step 4: Create inventory helper**

Create `apps/listings/inventory.py`:

```python
from django.db import transaction
from django.db.models import F
from rest_framework import serializers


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
        raise _inventory_error(
            "insufficient_stock",
            "Requested quantity exceeds available stock.",
            locked,
            quantity,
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
```

- [ ] **Step 5: Expose fields in serializers and filters**

In `apps/listings/serializers.py`, add `"min_order_quantity"` and `"available_quantity"` to `ListingListSerializer.Meta.fields`, `ListingDetailSerializer.Meta.fields`, `ListingCreateUpdateSerializer.Meta.fields`, and `apps/store/serializers.py::StoreListingMiniSerializer.Meta.fields`.

In `apps/listings/filters.py::ListingFilter`, add:

```python
available_quantity_min = filters.NumberFilter(
    field_name="available_quantity", lookup_expr="gte"
)
min_order_quantity_max = filters.NumberFilter(
    field_name="min_order_quantity", lookup_expr="lte"
)
in_stock = filters.BooleanFilter(method="filter_in_stock")

def filter_in_stock(self, queryset, name, value):
    if value is None:
        return queryset
    if value:
        return queryset.filter(
            Q(available_quantity__isnull=True) | Q(available_quantity__gt=0)
        )
    return queryset.filter(available_quantity=0)
```

- [ ] **Step 6: Enforce at quote boundaries**

In `apps/commerce/serializers.py::QuoteRequestCreateSerializer`, add:

```python
def validate(self, attrs):
    from apps.listings.inventory import validate_quantity

    validate_quantity(
        attrs["listing"],
        attrs.get("quantity", 1),
        attrs.get("purchase_type"),
    )
    return attrs
```

`QuoteRequestDetailView` is a `RetrieveUpdateAPIView` using
`QuoteRequestSerializer`, where `listing`, `quantity`, `duration_days`, and
`purchase_type` are writable. Add `validate()` and `update()` to
`apps/commerce/serializers.py::QuoteRequestSerializer`:

```python
from apps.financials.services import money
from apps.listings.inventory import validate_quantity


def validate(self, attrs):
    instance = self.instance
    listing = attrs.get("listing", getattr(instance, "listing", None))
    quantity = attrs.get("quantity", getattr(instance, "quantity", 1) or 1)
    purchase_type = attrs.get(
        "purchase_type", getattr(instance, "purchase_type", None)
    )
    validate_quantity(listing, quantity, purchase_type)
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
```

Quantize the create path in
`apps/commerce/views.py::QuoteRequestListCreateView.perform_create()` with the
same helper so create and patch use identical money rules:

```python
if purchase_type in ["rent", "lease"]:
    standard_price = money(base_price * quantity * duration_days)
else:
    standard_price = money(base_price * quantity)
```

`apps/commerce/serializers.py::QuoteRequestVendorUpdateSerializer` is still a
separate vendor-only serializer. Add this at the start of its existing
`validate()` (before the `adjustments` guard):

```python
from apps.listings.inventory import validate_quantity

validate_quantity(
    self.instance.listing,
    self.instance.quantity,
    self.instance.purchase_type,
)
```

This re-checks stock if it ran out after the quote was created.

In `apps/messaging/serializers.py::RequestQuoteInChatSerializer`, add a `validate()` method that calls `validate_quantity()` using the conversation listing supplied via serializer context. Update `apps/messaging/views.py::RequestQuoteInChatView` to pass `context={"listing": conversation.listing}` when instantiating the serializer.

- [ ] **Step 7: Enforce at cart and checkout boundaries**

In `apps/commerce/serializers.py::CartItemCreateSerializer.validate()`:

```python
from apps.listings.inventory import validate_quantity

validate_quantity(listing, attrs.get("quantity", 1), purchase_type)
```

In `apps/commerce/views.py::CartItemDetailView.patch()`, insert validation
inside the existing `if quantity is not None:` block **after** the
`int(quantity) <= 0` delete branch, so zero still removes the item:

```python
if quantity is not None:
    if int(quantity) <= 0:
        item.delete()
        return Response({'message': 'Item removed from cart.'})
    from apps.listings.inventory import validate_quantity
    validate_quantity(item.listing, quantity, item.purchase_type)
    item.quantity = quantity
```

In `apps/commerce/views.py::MoveQuoteToCartView.post()`, before `CartItem.objects.update_or_create()`:

```python
from apps.listings.inventory import validate_quantity

validate_quantity(quote.listing, quote.quantity, quote.purchase_type)
```

Apply the same call in
`apps/messaging/views.py::MoveQuoteToCartFromChatView.post()` immediately before
it creates a `CartItem` from `quote.quantity`.

In `apps/commerce/views.py::CheckoutView.post()`, inside the `for item in cart_items:` loop before conversion:

```python
from apps.listings.inventory import validate_quantity

validate_quantity(item.listing, item.quantity, item.purchase_type)
```

- [ ] **Step 8: Decrement on paid buy orders**

In `apps/commerce/services/payments.py`, import inventory helpers at module level:

```python
from apps.listings.inventory import decrement_stock
```

Define the failure type beside `PaymentAmountMismatch`:

```python
class StockUnavailableAtPayment(ValueError):
    pass
```

Inside the loop over `checkout_session.orders`, immediately before
`order.status = Order.Status.PAID`:

```python
buy_items = list(
    order.items.filter(purchase_type=Order.OrderType.BUY)
    .exclude(listing__isnull=True)
)
for buy_item in buy_items:
    try:
        decrement_stock(buy_item.listing, buy_item.quantity)
    except Exception as exc:
        raise StockUnavailableAtPayment(str(exc)) from exc
    buy_item.stock_decremented = True
    buy_item.save(update_fields=["stock_decremented"])
```

- [ ] **Step 9: Handle late failures after a successful charge**

Two failures can arrive after the gateway accepted money:
`StockUnavailableAtPayment` (this task) and `CheckoutSessionClosed` (Task 3).
Use one helper for both.

In `apps/commerce/webhooks.py::_handle_charge_success()`:

```python
from apps.commerce.services.payments import (
    CheckoutSessionClosed, StockUnavailableAtPayment, finalize_payment,
)
from apps.commerce.services.refunds import handle_payment_failure_after_charge

try:
    return finalize_payment(payment, data)
except (StockUnavailableAtPayment, CheckoutSessionClosed) as exc:
    return handle_payment_failure_after_charge(payment, str(exc))
```

Apply the same `try/except` around the `finalize_payment()` call in
`apps/commerce/tasks.py::reconcile_pending_payments_task()`; on failure, call
the helper and continue with the next payment.

Add `handle_payment_failure_after_charge()` to
`apps/commerce/services/refunds.py`:

```python
@transaction.atomic
def handle_payment_failure_after_charge(payment, reason):
    from apps.commerce.services.orders import transition
    from apps.notifications.utils import _admin_recipients, create_notification

    # finalize_payment() is atomic, so an exception rolls the row back to
    # PENDING. Restore SUCCESS first so request_refund() (which rejects
    # non-success payments) can run, then mark FAILED after the refund.
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if payment.status == Payment.Status.PENDING:
        payment.status = Payment.Status.SUCCESS
        payment.paid_at = timezone.now()
    payment.gateway_response = {
        **(payment.gateway_response or {}),
        "settlement_failure_reason": reason,
    }
    payment.save(update_fields=["status", "paid_at", "gateway_response"])

    refund = request_refund(payment, payment.amount, reason, actor=None)
    payment.status = Payment.Status.FAILED
    payment.gateway_response = {
        **(payment.gateway_response or {}),
        "refund_reference": refund.reference,
    }
    payment.save(update_fields=["status", "gateway_response"])

    for order in payment.checkout_session.orders.filter(
        status=Order.Status.PENDING_PAYMENT
    ):
        transition(
            order,
            "order_cancelled",
            reason=reason,
            message="Order cancelled because payment could not settle.",
        )

    for admin in _admin_recipients():
        create_notification(
            recipient=admin,
            notification_type="payment_failed",
            title="Payment failed after charge",
            message=(
                f"Payment {payment.reference} could not settle: {reason}. "
                "The buyer has been refunded and the order was cancelled."
            ),
            priority="high",
            action_url="/admin/payments",
            related_object_type="payment",
            related_object_id=payment.id,
        )
    return True
```

`finalize_payment()` is atomic, so no stock is decremented on this path. The
helper re-fetches the row, temporarily restores `success` so `request_refund()`
can run, then records `failed`. If the refund request raises, the helper's
transaction rolls back and the webhook records a failure. Do **not** rely on
Paystack retrying: duplicate event IDs are deduplicated before the handler
runs (`apps/commerce/webhooks.py`), so the persisted `FAILED` payment and admin
notification are the recovery signal.

- [ ] **Step 10: Restore stock on cancellation/refund**

In `apps/commerce/services/orders.py::transition()`, inside the existing
`if event == "order_cancelled":` block, call:

```python
from apps.listings.inventory import restore_order_stock

restore_order_stock(order)
```

`finalize_refund()` in `apps/commerce/services/refunds.py` does **not** use
`transition()`; it sets `Order.Status.CANCELLED` directly. Add the same call
immediately after that `order.save(update_fields=[...])`:

```python
from apps.listings.inventory import restore_order_stock

restore_order_stock(order)
```

`restore_order_stock()` is idempotent because it clears `stock_decremented`
after restoring.

- [ ] **Step 11: Run tests**

Run: `pytest tests/listings/test_inventory.py -q`

Expected: PASS.

- [ ] **Step 12: Commit**

```bash
git add apps/listings/inventory.py apps/listings/models.py apps/listings/migrations/*_listing_moq_stock.py apps/listings/serializers.py apps/listings/filters.py apps/store/serializers.py apps/commerce/models.py apps/commerce/migrations/*_listing_moq_stock.py apps/commerce/tasks.py apps/commerce/views.py apps/commerce/serializers.py apps/commerce/services/payments.py apps/commerce/services/orders.py apps/commerce/services/refunds.py apps/commerce/webhooks.py apps/messaging/views.py apps/messaging/serializers.py tests/listings/test_inventory.py
git commit -m "feat: enforce listing MoQ and paid-order stock"
```

---

## Task 6: Notification preference migration, central email helper, and unsubscribe

**Files:**

- Modify: `apps/notifications/views.py`
- Modify: `apps/notifications/urls.py`
- Modify: `apps/notifications/apps.py`
- Create: `apps/notifications/email.py`
- Create: `apps/notifications/signals.py`
- Create migration: `apps/notifications/migrations/0006_migrate_legacy_email_preferences.py`
- Modify: `hb/settings.py`
- Modify: `apps/accounts/emails.py`
- Modify: `apps/accounts/tasks.py`
- Modify: `apps/accounts/serializers.py`
- Modify: `apps/admin_panel/tasks.py`
- Modify: `apps/inquiries/tasks.py`
- Test: `tests/notifications/test_preference_email.py`

**Interfaces:**

- Consumes: `NotificationPreference`, `NotificationPreference.Category`, `settings.SITE_URL`, `settings.SEND_INQUIRY_NOTIFICATIONS`.
- Produces: `send_pref_email(user, subject, text_body, html_body=None, event_key="marketing_email")`, `make_unsubscribe_token(user)`, `UnsubscribeView`.
- `send_pref_email()` is the product-email wrapper used by existing direct senders; it intentionally does not create `NotificationDelivery` rows. Provider adapters remain in `apps/notifications/channels.py`.

- [ ] **Step 1: Write failing tests**

Create `tests/notifications/test_preference_email.py`:

```python
import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.urls import reverse

from apps.notifications.email import make_unsubscribe_token, send_pref_email
from apps.notifications.models import NotificationPreference


@pytest.mark.django_db
def test_marketing_email_skipped_when_opted_out():
    user = get_user_model().objects.create_user(
        email="nopromo@example.com", password="pw"
    )
    pref = NotificationPreference.objects.get(
        user=user, category=NotificationPreference.Category.MARKETING
    )
    pref.email = False
    pref.save(update_fields=["email"])

    assert send_pref_email(
        user, "Promo", "Buy nothing", event_key="marketing_email"
    ) is False
    assert len(mail.outbox) == 0


@pytest.mark.django_db
def test_unsubscribe_link_sets_marketing_email_false():
    user = get_user_model().objects.create_user(
        email="unsub@example.com", password="pw"
    )
    token = make_unsubscribe_token(user)
    client = Client()

    response = client.get(reverse("notification-unsubscribe"), {"token": token})

    assert response.status_code == 200
    pref = NotificationPreference.objects.get(
        user=user, category=NotificationPreference.Category.MARKETING
    )
    assert pref.email is False
    assert b"unsubscribed" in response.content.lower()


@pytest.mark.django_db
def test_transactional_email_is_forced_on():
    user = get_user_model().objects.create_user(
        email="orders@example.com", password="pw"
    )
    pref = NotificationPreference.objects.get(
        user=user, category=NotificationPreference.Category.TRANSACTIONAL
    )
    pref.email = False
    pref.save(update_fields=["email"])

    assert send_pref_email(
        user, "Order paid", "Your order was paid.", event_key="order_paid"
    ) is True
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_security_email_exception_ignores_preference():
    user = get_user_model().objects.create_user(
        email="otp@example.com", password="pw"
    )
    for category in NotificationPreference.Category.values:
        pref, _ = NotificationPreference.objects.get_or_create(
            user=user, category=category
        )
        pref.email = False
        pref.save(update_fields=["email"])

    result = send_pref_email(
        user, "Your code", "123456", event_key="otp_email", security=True
    )

    assert result is True
    assert len(mail.outbox) == 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/notifications/test_preference_email.py -q`

Expected: FAIL with `ModuleNotFoundError: No module named 'apps.notifications.email'`.

- [ ] **Step 3: Add the email helper**

Create `apps/notifications/email.py`:

```python
from django.conf import settings
from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from .models import NotificationPreference

UNSALT = "hh-unsubscribe-v1"


def make_unsubscribe_token(user):
    return signing.dumps(
        {
            "user_id": user.id,
            "category": NotificationPreference.Category.MARKETING,
            "issued_at": int(timezone.now().timestamp()),
        },
        salt=UNSALT,
    )


def read_unsubscribe_token(token):
    data = signing.loads(token, salt=UNSALT, max_age=60 * 60 * 24 * 365)
    if data.get("category") != NotificationPreference.Category.MARKETING:
        raise signing.BadSignature("Invalid category")
    return data


def _allows_email(user, event_key):
    from .services import TRANSACTIONAL

    if event_key in TRANSACTIONAL:
        return True  # transactional in-app and email are always on

    pref = NotificationPreference.objects.filter(
        user=user, category=NotificationPreference.Category.MARKETING
    ).first()
    return pref is None or pref.email


def send_pref_email(
    user, subject, text_body, html_body=None,
    event_key="marketing_email", security=False
):
    """Send email only when NotificationPreference allows it."""
    if not security and not _allows_email(user, event_key):
        return False

    body = text_body
    if not security:
        url = f"{settings.SITE_URL}/notifications/unsubscribe/?token={make_unsubscribe_token(user)}"
        body = f"{text_body}\n\nUnsubscribe: {url}"
        if html_body:
            html_body = (
                f"{html_body}"
                f'<p><a href="{url}">Unsubscribe</a></p>'
            )

    message = EmailMultiAlternatives(
        subject=subject,
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
    )
    if html_body:
        message.attach_alternative(html_body, "text/html")
    message.send(fail_silently=False)
    return True
```

- [ ] **Step 4: Create default preferences for new users**

Create `apps/notifications/signals.py`:

```python
from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import NotificationPreference

User = get_user_model()


@receiver(post_save, sender=User)
def create_default_notification_preferences(sender, instance, created, **kwargs):
    if not created:
        return
    for category in NotificationPreference.Category:
        NotificationPreference.objects.get_or_create(
            user=instance, category=category
        )
```

In `apps/notifications/apps.py`, add `ready()` inside the existing
`NotificationsConfig` class:

```python
class NotificationsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.notifications"

    def ready(self):
        from . import signals  # noqa: F401
```

This makes `NotificationPreference.objects.get(...)` reliable in the tests and
keeps the preference table authoritative from account creation onward.

- [ ] **Step 5: Add unsubscribe view and route**

In `apps/notifications/views.py`, add:

```python
from django.core.signing import BadSignature
from django.http import HttpResponse
from drf_spectacular.utils import OpenApiResponse

from .email import read_unsubscribe_token


class UnsubscribeView(APIView):
    permission_classes = []

    @extend_schema(responses={
        200: OpenApiResponse(description="HTML unsubscribe confirmation."),
        400: inline_serializer(name='UnsubscribeError', fields={
            'error': serializers.CharField(),
        }),
    })
    def get(self, request):
        token = request.query_params.get("token", "")
        try:
            data = read_unsubscribe_token(token)
        except BadSignature:
            return Response({"error": "Invalid or expired unsubscribe link."}, status=400)

        from django.contrib.auth import get_user_model
        User = get_user_model()
        user = User.objects.filter(pk=data["user_id"]).first()
        if user is None:
            return Response({"error": "Invalid or expired unsubscribe link."}, status=400)

        pref, _ = NotificationPreference.objects.get_or_create(
            user=user,
            category=NotificationPreference.Category.MARKETING,
        )
        pref.email = False
        pref.save(update_fields=["email"])
        return HttpResponse(
            "<!doctype html><title>Unsubscribed</title>"
            "<p>You have been unsubscribed from marketing emails.</p>",
            content_type="text/html",
        )
```

In `apps/notifications/urls.py`, add `UnsubscribeView` to the import list and
add this route before the catch-all detail routes:

```python
path('unsubscribe/', UnsubscribeView.as_view(), name='notification-unsubscribe'),
```

- [ ] **Step 6: Add data migration**

Run:

```bash
python manage.py makemigrations notifications --name migrate_legacy_email_preferences --empty
```

Fill the generated migration:

```python
from django.db import migrations


def migrate_legacy_email_flags(apps, schema_editor):
    UserPreference = apps.get_model("accounts", "UserPreference")
    NotificationPreference = apps.get_model("notifications", "NotificationPreference")
    User = apps.get_model("accounts", "User")
    Category = "transactional", "messages", "marketing"

    for user in User.objects.all().iterator():
        for category in Category:
            NotificationPreference.objects.get_or_create(
                user_id=user.pk, category=category
            )
        legacy = UserPreference.objects.filter(user_id=user.pk).first()
        if legacy is None:
            continue

        marketing = NotificationPreference.objects.get(
            user_id=user.pk, category="marketing"
        )
        messages = NotificationPreference.objects.get(
            user_id=user.pk, category="messages"
        )
        marketing.email = not (
            legacy.email_unsubscribe_all
            or not legacy.email_newsletter
            or not legacy.email_promotions
        )
        messages.email = not legacy.email_unsubscribe_all

        marketing.save(update_fields=["email"])
        messages.save(update_fields=["email"])
        # transactional.email stays at its forced-on default; the legacy
        # email_order_updates flag is intentionally ignored because transactional
        # order/payment email cannot be disabled.


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0014_clean_verification_docs"),
        ("notifications", "0005_add_admin_payout_notification_types"),
    ]

    operations = [migrations.RunPython(migrate_legacy_email_flags, migrations.RunPython.noop)]
```

- [ ] **Step 7: Deprecate legacy serializer fields**

In `apps/accounts/serializers.py::UserPreferenceSerializer`:

1. Add the four legacy email fields to `Meta.read_only_fields`.
2. Delete the existing `validate()` method that rewrites them.
3. Add:

```python
def to_representation(self, instance):
    data = super().to_representation(instance)
    from apps.notifications.models import NotificationPreference

    marketing = NotificationPreference.objects.filter(
        user_id=instance.user_id,
        category=NotificationPreference.Category.MARKETING,
    ).first()
    data["email_newsletter"] = bool(marketing and marketing.email)
    data["email_promotions"] = bool(marketing and marketing.email)
    data["email_unsubscribe_all"] = not bool(marketing and marketing.email)
    data["email_order_updates"] = True  # transactional email is forced on
    return data
```

- [ ] **Step 8: Route product senders through the helper**

In `hb/settings.py`, add beside `SEND_WELCOME_EMAIL`:

```python
SEND_INQUIRY_NOTIFICATIONS = config(
    "SEND_INQUIRY_NOTIFICATIONS", default=True, cast=bool
)
```

Apply these exact mappings. Event keys that belong to
`services.TRANSACTIONAL` (including `verification_approved`,
`verification_rejected`, `new_inquiry`, and `inquiry_replied`) are forced on by
design; only `marketing_email` can be opted out.

| File / function | Recipient | `event_key` | Security exemption |
| --- | --- | --- | --- |
| `apps/accounts/emails.py::EmailService.send_welcome_email` | `user` | `marketing_email` | No |
| `apps/accounts/emails.py::EmailService.send_password_reset_confirmation_email` | `user` | `verification_approved` | No |
| `apps/accounts/emails.py::EmailService.send_inquiry_notification_email` | `inquiry.to_user` | `new_inquiry` | No |
| `apps/accounts/emails.py::EmailService.send_otp_email` | email only | — | Yes; leave direct |
| `apps/accounts/emails.py::EmailService.send_password_reset_email` | `user` | — | Yes; leave direct |
| `apps/accounts/tasks.py::notify_admins_verification_request` | each user from `apps.notifications.utils._admin_recipients()` | `verification_approved` | No |
| `apps/admin_panel/tasks.py::notify_admins_of_new_report` | each user from `apps.notifications.utils._admin_recipients()` | `new_inquiry` | No |
| `apps/admin_panel/tasks.py::send_verification_decision_email` | `verification.user` | `verification_approved` or `verification_rejected` | No |
| `apps/admin_panel/tasks.py::send_admin_invite_email` | invited user | — | Yes; leave direct |
| `apps/inquiries/tasks.py::send_inquiry_notification_task` | `inquiry.to_user` | `new_inquiry` | No |
| `apps/inquiries/tasks.py::send_reply_notification_task` | `inquiry.from_user` when present; raw `contact_email` otherwise | `inquiry_replied` for users; direct send for anonymous email | No |

For the two admin loops, import `_admin_recipients` from
`apps.notifications.utils` and call `send_pref_email(user, ...)` once per `User`
row; do not pass the whole queryset. For anonymous replies, keep the existing
`EmailMultiAlternatives` direct-send branch because there is no `User` to
consult.

Leave `apps/support/views.py::ContactView.post` unchanged: the recipient is
`settings.SUPPORT_EMAIL`, not a `User`, so there is no `NotificationPreference`
to consult. This is an intentional, reviewed exception to spec section 6.2's
file list. Keep `apps/notifications/channels.py::send_email` as the low-level
adapter; preference checks stay in `services.py` and `email.py`.

- [ ] **Step 9: Run tests**

Run: `pytest tests/notifications/test_preference_email.py -q`

Expected: PASS.

- [ ] **Step 10: Commit**

```bash
git add apps/notifications/email.py apps/notifications/signals.py apps/notifications/apps.py apps/notifications/views.py apps/notifications/urls.py apps/notifications/migrations/0006_migrate_legacy_email_preferences.py hb/settings.py apps/accounts/emails.py apps/accounts/tasks.py apps/accounts/serializers.py apps/admin_panel/tasks.py apps/inquiries/tasks.py tests/notifications/test_preference_email.py
git commit -m "feat: make notification preferences authoritative for email"
```

---

## Task 7: Owner-only Paystack webhook registration

**Files:**

- Create: `apps/admin_panel/webhook_permissions.py`
- Modify: `apps/commerce/paystack.py`
- Modify: `apps/admin_panel/views.py`
- Modify: `apps/admin_panel/urls.py`
- Modify: `apps/admin_panel/models.py`
- Create migration: `apps/admin_panel/migrations/0013_add_webhook_registered_action.py`
- Test: `tests/admin_panel/test_owner_webhook_registration.py`

**Interfaces:**

- Consumes: `get_dashboard_staff_role`, `StaffRole.SUPER_ADMIN`, `settings.PAYSTACK_SECRET_KEY`.
- Produces: `IsDashboardOwner`, `register_webhook(url, events)`, `AdminWebhookRegistrationView`.

- [ ] **Step 1: Confirm there is no existing registration endpoint**

Run: `grep -R "webhook.*register\|register.*webhook" apps/commerce apps/admin_panel --include='*.py'`

Expected: only webhook receipt/config checks; no registration view or route.
This task creates the endpoint rather than patching an existing one.

- [ ] **Step 2: Write failing tests**

Create `tests/admin_panel/test_owner_webhook_registration.py`:

```python
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.admin_panel.constants import StaffRole
from apps.admin_panel.models import AdminProfile

WEBHOOK_URL = "https://api.harbourhubglobal.com/commerce/webhooks/paystack/"


@pytest.mark.django_db
def test_super_admin_can_register_webhook(django_user_model):
    admin = django_user_model.objects.create_superuser(
        email="owner@example.com", password="pw"
    )
    client = APIClient()
    client.force_authenticate(admin)

    with patch("apps.admin_panel.views.register_webhook", return_value={"id": 1}) as register:
        response = client.post(
            reverse("admin-webhook-register"),
            {"url": WEBHOOK_URL},
            format="json",
        )

    assert response.status_code == 201
    register.assert_called_once_with(WEBHOOK_URL, None)


@pytest.mark.django_db
def test_other_staff_cannot_register_webhook(django_user_model):
    staff = django_user_model.objects.create_user(
        email="staff@example.com", password="pw", role=django_user_model.Role.ADMIN
    )
    AdminProfile.objects.create(
        user=staff, staff_role=StaffRole.FINANCE_ADMIN,
        invite_status=AdminProfile.InviteStatus.ACTIVE,
    )
    client = APIClient()
    client.force_authenticate(staff)

    with patch("apps.admin_panel.views.register_webhook") as register:
        response = client.post(
            reverse("admin-webhook-register"), {"url": WEBHOOK_URL}, format="json"
        )

    assert response.status_code == 403
    register.assert_not_called()
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/admin_panel/test_owner_webhook_registration.py -q`

Expected: FAIL with `NoReverseMatch`.

- [ ] **Step 4: Add owner permission**

Create `apps/admin_panel/webhook_permissions.py`:

```python
from rest_framework import permissions

from .auth import get_dashboard_staff_role
from .constants import StaffRole


class IsDashboardOwner(permissions.BasePermission):
    message = "Only the dashboard owner may perform this action."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and get_dashboard_staff_role(user) == StaffRole.SUPER_ADMIN
        )
```

- [ ] **Step 5: Add Paystack webhook client**

In `apps/commerce/paystack.py`, add:

```python
def register_webhook(url, events=None):
    """Register or rotate the Paystack webhook URL."""
    payload = {
        "url": url,
        "events": events or [
            "charge.success", "charge.failed",
            "transfer.success", "transfer.failed", "transfer.reversed",
            "refund.processed", "refund.failed",
        ],
    }
    response = requests.post(
        f"{PAYSTACK_BASE_URL}/webhook",
        json=payload,
        headers=_headers(),
        timeout=30,
    )
    data = response.json()
    if not data.get("status"):
        logger.error("Paystack webhook registration failed: %s", data)
        raise ValueError(data.get("message", "Webhook registration failed"))
    return data["data"]
```

- [ ] **Step 6: Add audit action type**

In `apps/admin_panel/models.py::AdminActionLog.ActionType`, add under Payments:

```python
WEBHOOK_REGISTERED = 'webhook_registered', _('Webhook Registered')
```

Run:

```bash
python manage.py makemigrations admin_panel --name add_webhook_registered_action
```

This migration depends on the Task 2 migration that adds
`PAYOUT_MARKED_PAID`.

- [ ] **Step 7: Add admin view**

In `apps/admin_panel/views.py`, add imports and view:

The file already imports `APIView`, `permissions`, `status`, `Response`,
`serializers`, `extend_schema`, and `inline_serializer`; only add:

```python
from .webhook_permissions import IsDashboardOwner
from apps.commerce.paystack import register_webhook


class AdminWebhookRegistrationView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsDashboardOwner]

    @extend_schema(
        request=inline_serializer(name='WebhookRegistrationRequest', fields={
            'url': serializers.URLField(),
            'events': serializers.ListField(child=serializers.CharField(), required=False),
        }),
        responses={
            201: inline_serializer(name='WebhookRegistrationResponse', fields={
                'message': serializers.CharField(),
                'webhook': serializers.DictField(),
            }),
            400: inline_serializer(name='WebhookRegistrationError', fields={
                'error': serializers.CharField(),
            }),
        }
    )
    def post(self, request):
        url = request.data.get("url")
        if not url:
            return Response({"error": "url is required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            webhook = register_webhook(url, request.data.get("events"))
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        AdminActionLog.log_action(
            admin_user=request.user,
            action_type=AdminActionLog.ActionType.WEBHOOK_REGISTERED,
            description=f"Registered Paystack webhook URL {url}.",
        )
        return Response(
            {"message": "Webhook registered.", "webhook": webhook},
            status=status.HTTP_201_CREATED,
        )
```

- [ ] **Step 8: Add route**

In `apps/admin_panel/urls.py`, import `AdminWebhookRegistrationView` and add under Payments:

```python
path(
    'webhooks/paystack/register/', AdminWebhookRegistrationView.as_view(),
    name='admin-webhook-register',
),
```

- [ ] **Step 9: Run tests**

Run: `pytest tests/admin_panel/test_owner_webhook_registration.py -q`

Expected: PASS.

- [ ] **Step 10: Commit**

```bash
git add apps/admin_panel/webhook_permissions.py apps/admin_panel/models.py apps/admin_panel/migrations/*_add_webhook_registered_action.py apps/commerce/paystack.py apps/admin_panel/views.py apps/admin_panel/urls.py tests/admin_panel/test_owner_webhook_registration.py
git commit -m "feat: add owner-only Paystack webhook registration"
```

---

## Task 8: Docs, schema, and full verification gate

**Files:**

- Modify: `docs/data-model.md`
- Modify: `docs/api/endpoints.md`
- Modify: `schema.yml`

**Interfaces:**

- Consumes: all prior tasks.
- Produces: regenerated API reference and passing full verification gate.

- [ ] **Step 1: Update docs**

In `docs/data-model.md`, document:

- `PAYOUT_DISPATCH_MODE`
- `Payout.settlement_reference`, `Payout.paid_by`, `Payout.paid_at`
- `CheckoutSession.status`, `expires_at`, `paid_at`, `cancelled_at`
- `Listing.min_order_quantity`, `available_quantity`
- `OrderItem.stock_decremented`
- Checkout atomic-session rule and 30-minute expiry
- Stock decrement/restore rule
- Mixed-purchase orders are not represented by the tracking summary; it reads
  the first `OrderItem`
- NotificationPreference as email source of truth

In `docs/api/endpoints.md`, document:

- `POST /financials/payouts/` manual mode behavior
- `POST /admin-panel/payments/payouts/<id>/mark-paid/` proof body
- `POST /admin-panel/webhooks/paystack/register/` owner-only, including rotation
- `GET /notifications/unsubscribe/?token=...`
- Production email, push, SMS, and staff-webhook delivery remains unverified
  until the owner confirms it
- `checkout_session_id` on all verification responses
- Order routes using `{pk_or_num}` in path examples and accepting id or
  `order_number`
- Paid/cancelled/expired retry errors using `{"error": "..."}` (no `message`)
- Listing stock filters

- [ ] **Step 2: Regenerate schema**

Run:

```bash
python manage.py spectacular --file schema.yml --validate
python scripts/generate_api_reference.py
```

Expected: no validation errors.

- [ ] **Step 3: Run full verification gate**

Run each command separately and confirm all pass:

```bash
pytest -q
python manage.py check
python manage.py makemigrations --check --dry-run
flake8 apps hb tests --select=F
```

- [ ] **Step 4: Confirm no data reset**

Verify migration plan only contains additive/reconciling operations:

```bash
python manage.py showmigrations
git diff --diff-filter=ACMR HEAD -- '*.py' | grep -nE '\b(flush|sqlflush|loaddata)\b' || true
```

Expected: all new migrations applied; the grep prints no matches, confirming
no flush/reset commands anywhere in the implementation.

- [ ] **Step 5: Commit docs and schema**

```bash
git add docs/data-model.md docs/api/endpoints.md schema.yml
git commit -m "docs: update API and schema for reliability workstreams"
```

---

## Self-Review

- Spec coverage: implementation sections 1–8 are covered by Tasks 1–8; sections 9–10 are non-goals and the approval record, so they need no code task.
- Placeholder scan: no `TBD`, `TODO`, or "fill in details" remains outside this self-review sentence.
- Final audit: code fences are balanced, step numbers are sequential in every task, migration numbers and dependencies are consistent, and no data-reset operations remain.
- Type consistency: `payout_dispatch_enabled()`, `settle_payout(...)`, `settle_payout` keyword arguments, `resolve_order()`, `validate_quantity()`, `decrement_stock()`, `restore_stock()`, `restore_order_stock()`, `send_pref_email()`, `make_unsubscribe_token()`, `register_webhook()`, and `IsDashboardOwner` use the same names wherever referenced.
- Intentional spec exception: `ContactView.post` remains a direct send to `settings.SUPPORT_EMAIL` (documented in Task 6).
