"""A small cache-backed rate limiter for the non-DRF web surface.

DRF endpoints are throttled by REST framework; the session-auth web views
(login, signup, invite acceptance, payment, AI generation) are not, so this
covers them. Keyed in the configured cache, so it is per-process with LocMem
(dev/tests) and shared/correct with Redis (production -- set REDIS_CACHE_URL).

Disabled under the test runner by default (``RATELIMIT_ENABLE``) so the 400+
existing tests don't trip shared-cache counters; the limiter's own tests opt
back in with override_settings.
"""
from __future__ import annotations

from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse


def client_ip(request) -> str:
    from .client_ip import client_ip as _client_ip

    return _client_ip(request) or "unknown"


def _too_many() -> HttpResponse:
    return HttpResponse("Too many requests. Please wait and try again.", status=429)


def _increment(key: str, window: int) -> int:
    """Atomically bump the counter and return the post-increment value.

    Avoids a separate get-then-incr race that let concurrent bursts slip past
    ``limit``. ``cache.add`` wins the create; losers ``incr``. Redis backends
    make incr atomic; LocMem is process-local (acceptable for tests/dev).
    """
    if cache.add(key, 1, timeout=window):
        return 1
    try:
        return int(cache.incr(key))
    except ValueError:
        # Key expired between add failure and incr — re-seed.
        cache.set(key, 1, timeout=window)
        return 1


def rate_limit(scope: str, *, limit: int, window: int, methods=("POST",), by: str = "ip"):
    """Allow ``limit`` requests per ``window`` seconds per client for ``scope``.

    ``by="user"`` keys on the authenticated user (for cost control on
    authenticated actions); otherwise keys on client IP. Only the given
    ``methods`` are counted, so a GET that renders a form is never limited.
    """

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if getattr(settings, "RATELIMIT_ENABLE", True) and request.method in methods:
                if by == "user" and getattr(request.user, "is_authenticated", False):
                    ident = f"u{request.user.pk}"
                else:
                    ident = client_ip(request)
                key = f"rl:{scope}:{ident}"
                if _increment(key, window) > limit:
                    return _too_many()
            return view(request, *args, **kwargs)

        return wrapped

    return decorator
