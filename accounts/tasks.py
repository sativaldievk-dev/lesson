from celery import shared_task
from django.contrib.auth import get_user_model
from django.core.mail import send_mail

from .confirmation import cleanup_expired_confirmation_codes as purge_confirmation_codes
from .models import Notification


@shared_task(name="accounts.tasks.create_user_notification")
def create_user_notification(user_id, message):
    """Persist a notification for a user in the Django database."""
    user = get_user_model().objects.get(pk=user_id)
    notification = Notification.objects.create(user=user, message=message)
    return notification.pk


@shared_task(name="accounts.tasks.cleanup_expired_confirmation_codes")
def cleanup_expired_confirmation_codes():
    """Sweep the existing Redis-backed registration confirmation keys."""
    return purge_confirmation_codes()


@shared_task(name="accounts.tasks.send_email")
def send_email_task(subject, message, recipient_list, from_email=None):
    """Send plain-text email asynchronously using Django's configured backend."""
    return send_mail(
        subject=subject,
        message=message,
        from_email=from_email,
        recipient_list=list(recipient_list),
        fail_silently=False,
    )
