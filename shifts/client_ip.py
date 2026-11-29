"""Client IP extraction with an explicit trusted-proxy boundary."""
from __future__ import annotations

from django.conf import settings


def client_ip(request) -> str | None:
    """Return the client IP honouring ``NUM_PROXIES``.

    When ``NUM_PROXIES`` is 0 (default), ``X-Forwarded-For`` is ignored and
    ``REMOTE_ADDR`` is used — safe without a stripping reverse proxy. When set
    to N ≥ 1, the client is taken as the Nth address from the right of the
    forwarded chain (the hop immediately outside the N trusted proxies).

    If the forwarded chain is shorter than ``NUM_PROXIES + 1``, fall back to
    ``REMOTE_ADDR`` rather than trusting a spoofable left-most value.
    """
    remote = request.META.get("REMOTE_ADDR")
    proxies = int(getattr(settings, "NUM_PROXIES", 0) or 0)
    if proxies <= 0:
        return remote
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if not forwarded:
        return remote
    parts = [p.strip() for p in forwarded.split(",") if p.strip()]
    if len(parts) < proxies + 1:
        return remote
    # parts = [client, proxy1, ..., proxyN]; with N trusted proxies the client
    # sits at index len - N - 1 when proxies append.
    return parts[len(parts) - proxies - 1]
