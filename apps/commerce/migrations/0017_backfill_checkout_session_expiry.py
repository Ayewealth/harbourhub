from datetime import timedelta

from django.db import migrations
from django.utils import timezone


def backfill_expiry(apps, schema_editor):
    CheckoutSession = apps.get_model("commerce", "CheckoutSession")
    Payment = apps.get_model("commerce", "Payment")
    now = timezone.now()

    for session in CheckoutSession.objects.filter(
        expires_at__isnull=True
    ).iterator():
        session.expires_at = session.created_at + timedelta(minutes=30)
        session.save(update_fields=["expires_at"])

    # Reconcile sessions that were already charged before the status field
    # existed. They must never be marked expired by the stale-session pass.
    # Refunded payments were charged too, so their sessions count as paid.
    for payment in Payment.objects.filter(
        status__in=("success", "refunded", "partially_refunded"),
        checkout_session__isnull=False
    ).select_related("checkout_session").iterator():
        session = payment.checkout_session
        session.status = "paid"
        session.paid_at = payment.paid_at or now
        session.save(update_fields=["status", "paid_at"])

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
