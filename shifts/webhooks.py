"""Guarded outbound webhook delivery.

The destination URL is tenant-supplied config, and delivery is a server-side
request, so an unvalidated URL is a straight SSRF: a tenant could aim the
webhook at the cloud metadata endpoint (169.254.169.254), an internal service
(localhost:6379), or a non-HTTP scheme (file://, gopher://). This module
validates the URL and delivers through an opener that refuses to follow
redirects -- a public URL that 302s to an internal one is the classic bypass.
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .models import DomainError

ALLOWED_SCHEMES = {"http", "https"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn redirects into a non-followed 3xx response.

    Webhooks have no reason to redirect, and following one would let a public
    URL bounce the request to an internal address after validation has passed.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Built once. No redirect handling and no proxy handler.
webhook_opener = urllib.request.build_opener(_NoRedirect)


def _resolve(host: str, port: int):
    """Split out so tests can control resolution without real DNS."""
    return socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)


def validate_webhook_url(url: str) -> None:
    """Reject anything that could reach a non-public destination.

    NOTE: the address check runs against the host's current DNS answer. A
    determined attacker who controls the webhook domain could rebind it to an
    internal address in the window between this check and the socket connect.
    Fully closing that requires pinning the connection to the validated IP;
    until then this blocks the practical cases -- IP literals, localhost,
    internal hostnames, non-HTTP schemes, and redirects -- and the residual is a
    controlled-domain rebind race, which is a much higher bar than typing an
    internal URL into a config field.
    """
    if not url or not isinstance(url, str):
        raise DomainError("Webhook URL is required.")
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise DomainError(
            f"Webhook URL scheme {parsed.scheme or '(none)'!r} is not allowed; use http or https."
        )
    if parsed.username or parsed.password:
        raise DomainError("Webhook URL must not embed credentials.")
    host = parsed.hostname
    if not host:
        raise DomainError("Webhook URL has no host.")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise DomainError("Webhook URL has an invalid port.") from exc

    try:
        infos = _resolve(host, port)
    except socket.gaierror as exc:
        raise DomainError(f"Webhook host {host!r} does not resolve.") from exc

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise DomainError(
                f"Webhook host {host!r} resolves to a non-public address ({ip})."
            )


def deliver(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
    """Validate the destination, then POST. Returns the HTTP status code.

    Validation happens here, immediately before the request, so it is the
    authoritative guard even when a row was written straight through the ORM
    (which skips model.clean()). Raises urllib errors on transport failure.
    """
    validate_webhook_url(url)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with webhook_opener.open(request, timeout=timeout) as response:
        return response.status
