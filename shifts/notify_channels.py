"""Outbound notification channels beyond in-app + email.

Web push and SMS are optional adapters. Defaults are no-op / log-only so local
and CI stay silent; wire Twilio / VAPID keys in production when ready.
"""
from __future__ import annotations

import base64
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)


class NotifyChannelError(Exception):
    pass


def send_sms(*, to: str, body: str) -> bool:
    """Send an SMS. Returns True if a provider accepted the message."""
    to = (to or "").strip()
    body = (body or "").strip()
    if not to or not body:
        return False
    backend = getattr(settings, "SMS_BACKEND", "fake")
    if backend == "twilio":
        return _twilio_sms(to=to, body=body)
    logger.info("SMS[%s] to=%s body=%s", backend, to, body[:120])
    return True


def send_web_push(*, subscription: dict, title: str, body: str, url: str = "/") -> bool:
    """Send a Web Push payload to one browser subscription dict.

    Without ``WEB_PUSH_VAPID_PRIVATE_KEY`` this logs and returns True (dev).
    """
    if not subscription:
        return False
    private_key = getattr(settings, "WEB_PUSH_VAPID_PRIVATE_KEY", "")
    if not private_key:
        logger.info("WebPush[fake] title=%s body=%s", title, body[:120])
        return True
    try:
        from pywebpush import webpush  # type: ignore
    except ImportError:
        logger.warning("pywebpush not installed; skipping real web push")
        return False
    payload = json.dumps({"title": title, "body": body, "url": url})
    try:
        webpush(
            subscription_info=subscription,
            data=payload,
            vapid_private_key=private_key,
            vapid_claims={"sub": getattr(settings, "WEB_PUSH_VAPID_SUBJECT", "mailto:ops@shiftos.local")},
        )
    except Exception:  # noqa: BLE001
        logger.exception("Web push failed")
        return False
    return True


def _twilio_sms(*, to: str, body: str) -> bool:
    sid = getattr(settings, "TWILIO_ACCOUNT_SID", "")
    token = getattr(settings, "TWILIO_AUTH_TOKEN", "")
    from_number = getattr(settings, "TWILIO_FROM_NUMBER", "")
    if not (sid and token and from_number):
        raise NotifyChannelError("Twilio SMS requires TWILIO_ACCOUNT_SID, AUTH_TOKEN, FROM_NUMBER.")
    data = urllib.parse.urlencode(
        {"To": to, "From": from_number, "Body": body[:1500]}
    ).encode()
    auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        data=data,
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "ShiftOS-Notify/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise NotifyChannelError(f"Twilio HTTP {exc.code}: {detail}") from exc
