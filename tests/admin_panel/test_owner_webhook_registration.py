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
