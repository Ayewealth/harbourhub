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
