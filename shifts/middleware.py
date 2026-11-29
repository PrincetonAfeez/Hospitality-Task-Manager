"""Cross-cutting HTTP middleware: request correlation + security headers."""
from __future__ import annotations

import contextvars
import logging
import uuid

from django.conf import settings

# Current request's correlation id, readable by the logging filter below.
_request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


class RequestIDMiddleware:
    """Attach a correlation id to every request/response and expose it to logs.

    Honours an inbound ``X-Request-ID`` (from a proxy) or mints one, stashes it
    on ``request.request_id`` and in a context var, and echoes it back on the
    response so a log line can be tied to a specific request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_id = request.META.get("HTTP_X_REQUEST_ID") or uuid.uuid4().hex[:12]
        request.request_id = request_id
        token = _request_id.set(request_id)
        try:
            response = self.get_response(request)
        finally:
            _request_id.reset(token)
        response["X-Request-ID"] = request_id
        return response


class RequestIDLogFilter(logging.Filter):
    """Inject the current request id into every log record as ``request_id``."""

    def filter(self, record):
        record.request_id = _request_id.get()
        return True


class SecurityHeadersMiddleware:
    """Add response headers Django's SecurityMiddleware does not: a CSP and a
    couple of hardening headers. Uses setdefault so a view can override."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.csp = getattr(settings, "CONTENT_SECURITY_POLICY", "")

    def __call__(self, request):
        response = self.get_response(request)
        if self.csp:
            response.setdefault("Content-Security-Policy", self.csp)
        response.setdefault("Referrer-Policy", "same-origin")
        response.setdefault("X-Content-Type-Options", "nosniff")
        return response
