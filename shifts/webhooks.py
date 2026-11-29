"""Guarded outbound webhook delivery.

The destination URL is tenant-supplied config, and delivery is a server-side
request, so an unvalidated URL is a straight SSRF: a tenant could aim the
webhook at the cloud metadata endpoint (169.254.169.254), an internal service
(localhost:6379), or a non-HTTP scheme (file://, gopher://). This module
validates the URL and delivers by connecting to the validated IP with the
original Host header — closing the DNS-rebinding TOCTOU window.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urlparse

from .models import DomainError

ALLOWED_SCHEMES = {"http", "https"}


@dataclass(frozen=True)
class ResolvedWebhook:
    url: str
    scheme: str
    host: str
    port: int
    path: str
    ip: str


def _resolve(host: str, port: int):
    """Split out so tests can control resolution without real DNS."""
    return socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)


def _public_ip(host: str, port: int) -> str:
    try:
        infos = _resolve(host, port)
    except socket.gaierror as exc:
        raise DomainError(f"Webhook host {host!r} does not resolve.") from exc

    chosen = None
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
        if chosen is None:
            chosen = str(ip)
    if chosen is None:
        raise DomainError(f"Webhook host {host!r} does not resolve.")
    return chosen


def validate_webhook_url(url: str) -> ResolvedWebhook:
    """Reject anything that could reach a non-public destination.

    Returns a resolved target so ``deliver`` can dial the validated IP and set
    the Host header, pinning the connection against DNS rebinding.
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

    ip = _public_ip(host, port)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return ResolvedWebhook(
        url=url, scheme=parsed.scheme, host=host, port=port, path=path, ip=ip
    )


def deliver(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
    """Validate the destination, then POST to the pinned IP. Returns HTTP status."""
    target = validate_webhook_url(url)
    hdrs = {**headers, "Host": target.host}
    sock = socket.create_connection((target.ip, target.port), timeout=timeout)
    try:
        if target.scheme == "https":
            context = ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=target.host)
        # HTTPConnection with a pre-connected socket avoids a second DNS lookup.
        conn = http.client.HTTPConnection(target.host, target.port, timeout=timeout)
        conn.sock = sock
        try:
            conn.request("POST", target.path, body=body, headers=hdrs)
            response = conn.getresponse()
            status = response.status
            response.read()
            return status
        finally:
            conn.close()
            sock = None  # closed by conn
    finally:
        if sock is not None:
            sock.close()
