"""Envelope encryption for sensitive JSON blobs (integration secrets).

Uses Fernet with FIELD_ENCRYPTION_KEY, or a key derived from SECRET_KEY when
unset (dev/tests only). Ciphertext is stored as ``{"__fernet__": "<token>"}`` so
plaintext rows from before encryption remain readable and are re-sealed on
the next write.
"""
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class SecretDecryptionError(Exception):
    """Ciphertext could not be opened with the configured key."""


def _fernet():
    from cryptography.fernet import Fernet

    raw = getattr(settings, "FIELD_ENCRYPTION_KEY", "") or ""
    if raw:
        key = raw.encode() if isinstance(raw, str) else raw
    else:
        digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
        key = base64.urlsafe_b64encode(digest)
    try:
        return Fernet(key)
    except Exception as exc:  # noqa: BLE001
        raise ImproperlyConfigured(
            "FIELD_ENCRYPTION_KEY must be a url-safe base64-encoded 32-byte key "
            "(Fernet.generate_key())."
        ) from exc


def seal_secrets(data: dict[str, Any] | None) -> dict[str, Any]:
    """Encrypt a secrets dict for storage."""
    payload = data or {}
    if list(payload.keys()) == ["__fernet__"]:
        return payload
    token = _fernet().encrypt(json.dumps(payload, separators=(",", ":")).encode())
    return {"__fernet__": token.decode()}


def open_secrets(data: dict[str, Any] | None) -> dict[str, Any]:
    """Decrypt a secrets dict; plaintext legacy rows pass through unchanged.

    Fail closed on ``InvalidToken`` — never return ``{}`` for ciphertext that
    was present, or a later save would reseal an empty blob and wipe secrets.
    """
    payload = data or {}
    token = payload.get("__fernet__")
    if not token:
        return dict(payload)
    from cryptography.fernet import InvalidToken

    try:
        raw = _fernet().decrypt(token.encode())
    except InvalidToken as exc:
        raise SecretDecryptionError(
            "Could not decrypt integration secrets with the configured "
            "FIELD_ENCRYPTION_KEY. Refusing to overwrite ciphertext."
        ) from exc
    return json.loads(raw.decode())
