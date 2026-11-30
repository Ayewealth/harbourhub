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
