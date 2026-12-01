import logging

from celery import shared_task
from django.core.mail import send_mail
from django.conf import settings

from apps.accounts.models import VerificationRequest
from apps.notifications.email import send_pref_email
from apps.notifications.utils import _admin_recipients

from .models import ReportedContent

logger = logging.getLogger(__name__)


@shared_task
def notify_admins_of_new_report(report_id):
    """Notify admins asynchronously when a new report is submitted."""
    try:
        report = ReportedContent.objects.get(pk=report_id)
        subject = f"🚨 New Content Report ({report.content_type.model})"
        message = (
            f"A new content report has been submitted.\n\n"
            f"Type: {report.content_type.model}\n"
            f"Reason: {report.reason}\n"
            f"Description: {report.description or 'N/A'}\n\n"
            f"Reported by: {report.reported_by.email}"
        )
        for admin in list(_admin_recipients()):
            try:
                send_pref_email(
                    admin, subject, message, event_key="admin_new_report"
                )
            except Exception:
                # One bad mailbox or SMTP error must not hide the alert from
                # the remaining admins.
                logger.exception(
                    "Could not email report alert to admin %s", admin.pk
                )
    except ReportedContent.DoesNotExist:
        pass


@shared_task
def send_verification_decision_email(verification_id):
    try:
        verification = VerificationRequest.objects.select_related(
            'user').get(pk=verification_id)
        subject = (
            "✅ Verification Approved" if verification.status == VerificationRequest.Status.APPROVED
            else "❌ Verification Rejected"
        )
        message = f"Hello {verification.user.first_name or verification.user.email},\n\n"
        if verification.status == VerificationRequest.Status.APPROVED:
            message += "Your verification request has been approved! 🎉"
        else:
            message += f"Your verification request has been rejected.\n\nNotes: {verification.admin_notes or 'N/A'}"
        event_key = (
            "verification_approved"
            if verification.status == VerificationRequest.Status.APPROVED
            else "verification_rejected"
        )
        send_pref_email(
            verification.user, subject, message, event_key=event_key
        )
    except VerificationRequest.DoesNotExist:
        pass


@shared_task
def send_admin_invite_email(user_id, token):
    """
    Sends invite email to the newly invited admin user with the custom FRONTEND_URL format.
    """
    from apps.accounts.models import User
    try:
        user = User.objects.get(pk=user_id)
        frontend_url = getattr(settings, "FRONTEND_URL", "http://localhost:3000")
        invite_link = f"{frontend_url}/admin-setup?token={token}"

        subject = "💼 Invitation to join Harbour Hub as Admin"
        message = (
            f"Hello,\n\n"
            f"You have been invited to join the Harbour Hub team as an administrator.\n\n"
            f"Please click the link below to set up your account and password:\n"
            f"{invite_link}\n\n"
            f"This link is secure and unique to you.\n\n"
            f"Best regards,\n"
            f"The Harbour Hub Team"
        )
        send_mail(
            subject,
            message,
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            fail_silently=True,
        )
    except User.DoesNotExist:
        pass
