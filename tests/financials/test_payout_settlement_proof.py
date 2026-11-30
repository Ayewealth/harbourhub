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
