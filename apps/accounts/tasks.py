# apps/accounts/tasks.py
import logging
from celery import shared_task

from apps.notifications.email import send_pref_email
from apps.notifications.utils import _admin_recipients

from .models import PasswordResetToken, User, VerificationRequest
from .emails import EmailService

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3, default_retry_delay=10)
def send_welcome_email_task(self, user_id):
    try:
        user = User.objects.get(pk=user_id)
        EmailService.send_welcome_email(user)
        logger.info("Sent welcome email to %s", user.email)
    except User.DoesNotExist:
        logger.warning(
            "send_welcome_email_task: user %s does not exist", user_id)
    except Exception as exc:
        logger.exception("send_welcome_email_task failed: %s", exc)
        raise self.retry(exc=exc)


@shared_task
def send_otp_email_task(email, code, purpose, ttl_minutes=30):
    """Async task to send OTP email"""
    return EmailService.send_otp_email(email, code, purpose, ttl_minutes)


@shared_task(bind=True, max_retries=3, default_retry_delay=10)
def send_password_reset_email_task(self, reset_token_id):
    try:
        token = PasswordResetToken.objects.get(pk=reset_token_id)
        EmailService.send_password_reset_email(token.user, token)
        logger.info("Sent password reset email to %s", token.user.email)
    except PasswordResetToken.DoesNotExist:
        logger.warning(
            "send_password_reset_email_task: token %s does not exist", reset_token_id)
    except Exception as exc:
        logger.exception("send_password_reset_email_task failed: %s", exc)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=10)
def send_password_reset_confirmation_email_task(self, user_id):
    try:
        user = User.objects.get(pk=user_id)
        EmailService.send_password_reset_confirmation_email(user)
        logger.info("Sent password reset confirmation to %s", user.email)
    except User.DoesNotExist:
        logger.warning(
            "send_password_reset_confirmation_email_task: user %s not found", user_id)
    except Exception as exc:
        logger.exception(
            "send_password_reset_confirmation_email_task failed: %s", exc)
        raise self.retry(exc=exc)


@shared_task
def notify_admins_verification_request(request_id, user_email):
    """Notify admins when a new verification request is submitted."""
    try:
        verification_request = VerificationRequest.objects.get(id=request_id)
        subject = "New Verification Request Submitted"
        message = (
            f"A new service provider verification request was submitted by {user_email}.\n\n"
            f"Company: {verification_request.company_name}\n"
            f"Status: {verification_request.status}\n\n"
            f"View in admin panel for review."
        )

        admins = list(_admin_recipients())
        for admin in admins:
            try:
                send_pref_email(
                    admin, subject, message,
                    event_key="admin_verification_request",
                )
            except Exception:
                logger.exception(
                    "Could not email verification alert to admin %s", admin.pk
                )

        return f"Sent notification to {len(admins)} admin(s)"
    except VerificationRequest.DoesNotExist:
        return "Verification request not found"
