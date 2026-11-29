"""Celery app for scheduled Shift OS jobs."""
import logging
import os

from celery import Celery
from celery.signals import task_failure

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("shift_os")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

logger = logging.getLogger("shifts.celery")


@task_failure.connect
def _log_task_failure(sender=None, task_id=None, exception=None, **kwargs):
    """Every unhandled task failure surfaces at ERROR -- so a job that dies (or
    exhausts its retries) is captured by Sentry / whatever tails ERROR logs,
    rather than disappearing into the worker. This is the alerting hook for the
    async pipeline's dead-lettered work."""
    logger.error(
        "Celery task failed: %s [%s]: %r",
        getattr(sender, "name", sender), task_id, exception,
    )
