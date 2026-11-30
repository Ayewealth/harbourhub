from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from apps.admin_panel.constants import StaffRole
from apps.admin_panel.models import AdminActionLog, AdminProfile
from apps.financials.models import Payout, PayoutAllocation, VendorEarning
from apps.financials.services import fail_payout, settle_payout
from apps.notifications.models import Notification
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


@pytest.mark.django_db
def test_fail_payout_clears_stale_proof(django_user_model):
    admin = django_user_model.objects.create_superuser(
        email="admin-reversal@example.com", password="pw"
    )
    payout = _allocated_payout()
    settle_payout(
        payout,
        settled_by=admin,
        settlement_reference="GLOBUS-99999",
        receipt_url="https://evidence.example.com/stale",
    )

    fail_payout(payout, "bank reversal")

    payout.refresh_from_db()
    assert payout.status == Payout.Status.FAILED
    assert payout.settlement_reference == ""
    assert payout.receipt_url == ""
    assert payout.paid_by is None
    assert payout.paid_at is None

    # A late transfer.success must not resurrect the reversed proof.
    settle_payout(payout)
    payout.refresh_from_db()
    assert payout.settlement_reference == ""
    assert payout.receipt_url == ""
    assert payout.paid_by is None


@pytest.mark.django_db
def test_noop_settlement_does_not_duplicate_notification_or_log(django_user_model):
    admin = django_user_model.objects.create_superuser(
        email="admin-noop@example.com", password="pw"
    )
    payout = _allocated_payout()
    stale_payout = Payout.objects.get(pk=payout.pk)  # REQUESTED snapshot
    client = APIClient()
    client.force_authenticate(admin)
    url = reverse("admin-mark-payout-paid", args=[payout.id])

    first = client.post(
        url,
        {
            "settlement_reference": "GLOBUS-FIRST",
            "receipt_url": "https://evidence.example.com/first",
        },
        format="json",
    )
    assert first.status_code == 200

    # Simulate a second request whose status guard read the row before the
    # first request committed; the service must detect the no-op under lock.
    with patch("apps.admin_panel.views.get_object_or_404",
               return_value=stale_payout):
        second = client.post(
            url,
            {
                "settlement_reference": "GLOBUS-SECOND",
                "receipt_url": "https://evidence.example.com/second",
            },
            format="json",
        )

    assert second.status_code == 400
    assert second.data == {"error": "Payout already marked as paid."}
    assert Notification.objects.filter(
        related_object_type="payout", related_object_id=payout.pk
    ).count() == 1
    logs = AdminActionLog.objects.filter(
        action_type=AdminActionLog.ActionType.PAYOUT_MARKED_PAID
    )
    assert logs.count() == 1
    assert "GLOBUS-FIRST" in logs.get().description
    assert "GLOBUS-SECOND" not in logs.get().description
