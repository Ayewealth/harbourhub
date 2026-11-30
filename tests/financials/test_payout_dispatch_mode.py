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


def test_shipped_default_resolves_to_manual_without_env_override(monkeypatch):
    """The shipped default must stay manual when no env override is present."""
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    monkeypatch.delenv("PAYOUT_DISPATCH_MODE", raising=False)

    # A fresh process loads the shipped settings with the env var absent, so a
    # regression in the config() default is observed rather than cached.
    env = os.environ.copy()
    env.pop("PAYOUT_DISPATCH_MODE", None)
    env["DJANGO_SETTINGS_MODULE"] = "hb.settings_test"
    env["SENTRY_DSN"] = ""
    script = (
        "import json; "
        "from django.conf import settings; "
        "from apps.financials.services import payout_dispatch_enabled; "
        "print(json.dumps({"
        "'mode': settings.PAYOUT_DISPATCH_MODE, "
        "'enabled': payout_dispatch_enabled()}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    effective = json.loads(result.stdout.strip())
    assert effective["mode"] == "manual"
    assert effective["enabled"] is False
