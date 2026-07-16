"""Ensure the Celery app is loaded when Django starts.

Without this import, ``shared_task`` in the web process binds to Celery's
default app and silently publishes to amqp://localhost instead of the broker
configured in settings.
"""
from .celery import app as celery_app

__all__ = ("celery_app",)
