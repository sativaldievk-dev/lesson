from unittest.mock import patch

from celery.schedules import crontab
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from config.celery import app as celery_app

from .models import Notification
from .tasks import cleanup_expired_confirmation_codes, send_email_task


class FakeExpiringRedis:
    def __init__(self):
        self.ttls = {
            "accounts:registration-confirmation:expired": 0,
            "accounts:registration-confirmation:active": 300_000,
            "accounts:registration-confirmation:no-expiry": -1,
        }

    def scan_iter(self, match, count):
        return iter(list(self.ttls))

    def pttl(self, key):
        return self.ttls[key]

    def delete(self, key):
        return int(self.ttls.pop(key, None) is not None)


class CeleryTaskTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            email="celery-user@example.com",
            password="M0untain-River-2026!",
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_notification_endpoint_queues_delay_and_persists_notification(self):
        client = APIClient()
        client.force_authenticate(self.user)

        response = client.post(
            "/api/notifications/",
            {"message": "Ваш заказ обработан."},
            format="json",
        )

        self.assertEqual(response.status_code, 202, response.data)
        notification = Notification.objects.get()
        self.assertEqual(notification.user, self.user)
        self.assertEqual(notification.message, "Ваш заказ обработан.")
        self.assertFalse(notification.is_read)
        self.assertTrue(response.data["task_id"])

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_cleanup_task_deletes_expired_key_and_keeps_active_key(self):
        redis_client = FakeExpiringRedis()
        with patch("accounts.confirmation.get_redis_client", return_value=redis_client):
            deleted = cleanup_expired_confirmation_codes.delay().get()

        self.assertEqual(deleted, 1)
        self.assertNotIn("accounts:registration-confirmation:expired", redis_client.ttls)
        self.assertIn("accounts:registration-confirmation:active", redis_client.ttls)
        self.assertIn("accounts:registration-confirmation:no-expiry", redis_client.ttls)

    @override_settings(
        CELERY_TASK_ALWAYS_EAGER=True,
        CELERY_TASK_EAGER_PROPAGATES=True,
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="notifications@example.com",
    )
    def test_email_task_uses_django_send_mail_backend(self):
        mail.outbox.clear()

        sent = send_email_task.delay(
            "Тестовое письмо",
            "Сообщение отправлено Celery.",
            ["recipient@example.com"],
        ).get()

        self.assertEqual(sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, "notifications@example.com")
        self.assertEqual(mail.outbox[0].to, ["recipient@example.com"])
        self.assertEqual(mail.outbox[0].body, "Сообщение отправлено Celery.")

    def test_expired_code_cleanup_is_scheduled_daily_at_midnight(self):
        schedule = celery_app.conf.beat_schedule[
            "cleanup-expired-confirmation-codes-daily"
        ]

        self.assertEqual(schedule["task"], "accounts.tasks.cleanup_expired_confirmation_codes")
        self.assertEqual(schedule["schedule"], crontab(hour=0, minute=0))
