"""Regression tests for the round-5 findings (round-4 surface hardening)."""
from __future__ import annotations

from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase

from shifts.enums import CapabilityTier, ExportKind, IntegrationStatus, RunState
from shifts.models import DomainError, ExportRun, IntegrationConnection, OutboxEvent
from shifts.webhooks import validate_webhook_url
from tests.factories import Tenant


def _addrinfo(ip: str):
    """Shape of one socket.getaddrinfo result tuple, with the address we want."""
    return [(2, 1, 6, "", (ip, 443))]


class WebhookUrlValidationTests(TestCase):
    """#R5-1: the webhook URL was tenant config passed straight to urllib."""

    def test_non_http_schemes_are_rejected(self):
        for url in ["file:///etc/passwd", "gopher://x/_", "ftp://x/", "data:text/plain,hi"]:
            with self.assertRaises(DomainError, msg=url):
                validate_webhook_url(url)

    def test_credentials_in_the_url_are_rejected(self):
        with patch("shifts.webhooks._resolve", return_value=_addrinfo("93.184.216.34")):
            with self.assertRaises(DomainError):
                validate_webhook_url("https://user:pass@example.com/hook")

    def test_the_metadata_ip_literal_is_rejected(self):
        # 169.254.169.254 is link-local; getaddrinfo returns it verbatim.
        with self.assertRaises(DomainError):
            validate_webhook_url("http://169.254.169.254/latest/meta-data/")

    def test_loopback_is_rejected(self):
        with self.assertRaises(DomainError):
            validate_webhook_url("http://127.0.0.1:6379/")

    def test_a_hostname_resolving_internal_is_rejected(self):
        with patch("shifts.webhooks._resolve", return_value=_addrinfo("10.0.0.5")):
            with self.assertRaises(DomainError):
                validate_webhook_url("https://sneaky.example.com/hook")

    def test_a_public_host_is_allowed(self):
        with patch("shifts.webhooks._resolve", return_value=_addrinfo("93.184.216.34")):
            validate_webhook_url("https://example.com/hook")  # no raise

    def test_an_unresolvable_host_is_rejected(self):
        import socket

        with patch("shifts.webhooks._resolve", side_effect=socket.gaierror("nope")):
            with self.assertRaises(DomainError):
                validate_webhook_url("https://does-not-exist.invalid/hook")


class WebhookRedirectTests(TestCase):
    """A public URL that 302s to an internal one is the classic SSRF bypass."""

    def test_delivery_does_not_follow_redirects(self):
        """http.client returns 3xx as the status and never auto-follows."""
        import http.client

        from shifts import webhooks

        target = webhooks.ResolvedWebhook(
            url="https://example.com/hook",
            scheme="http",
            host="example.com",
            port=80,
            path="/hook",
            ip="93.184.216.34",
        )

        class _Resp:
            status = 302

            def read(self):
                return b""

        class _Conn:
            def __init__(self, *a, **k):
                pass

            def request(self, *a, **k):
                return None

            def getresponse(self):
                return _Resp()

            def close(self):
                return None

        with patch.object(webhooks, "validate_webhook_url", return_value=target), patch(
            "shifts.webhooks.socket.create_connection", return_value=object()
        ), patch.object(http.client, "HTTPConnection", _Conn):
            status = webhooks.deliver("https://example.com/hook", b"{}", {}, 1.0)
        self.assertEqual(status, 302)


class IntegrationConfigValidationTests(TestCase):
    """Config-time fail-fast, so an operator sees the error in the form."""

    def setUp(self):
        self.t = Tenant("Cfg")

    def test_clean_rejects_an_internal_webhook_url(self):
        integration = IntegrationConnection(
            organization=self.t.org, location=self.t.location, provider="webhook",
            status=IntegrationStatus.CONNECTED, config={"url": "http://localhost/hook"},
        )
        with self.assertRaises(ValidationError):
            integration.full_clean()

    def test_clean_allows_a_public_webhook_url(self):
        integration = IntegrationConnection(
            organization=self.t.org, location=self.t.location, provider="webhook",
            status=IntegrationStatus.CONNECTED, config={"url": "https://example.com/hook"},
        )
        with patch("shifts.webhooks._resolve", return_value=_addrinfo("93.184.216.34")):
            integration.full_clean()  # no raise

    def test_non_webhook_providers_are_not_url_checked(self):
        integration = IntegrationConnection(
            organization=self.t.org, location=self.t.location, provider="pos",
            status=IntegrationStatus.CONNECTED, config={"host": "internal-pos"},
        )
        integration.full_clean()  # no raise: not a webhook


class WebhookDeliveryGuardTests(TestCase):
    """Delivery is the authoritative guard: objects.create() skips clean()."""

    def setUp(self):
        self.t = Tenant("Deliver")
        OutboxEvent.objects.all().delete()

    def test_a_row_written_past_clean_is_still_refused_at_send(self):
        from shifts.services import publish_outbox_event

        # objects.create bypasses clean(), so an internal URL can land in the DB.
        hook = IntegrationConnection.objects.create(
            organization=self.t.org, location=self.t.location, provider="webhook",
            status=IntegrationStatus.CONNECTED, config={"url": "http://127.0.0.1:6379/"},
        )
        hook.set_secrets({"signing_secret": "shh"})
        hook.save()
        event = OutboxEvent.objects.create(
            organization=self.t.org, event_type="X", payload={}
        )
        from shifts.services import WebhookDeliveryError

        with self.assertRaises(WebhookDeliveryError):
            publish_outbox_event(event)


class ExportParamValidationTests(TestCase):
    """#R5-2: a bad `since` failed inside the worker, not at request time."""

    def setUp(self):
        self.t = Tenant("ExpParam")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_a_bad_since_is_rejected_synchronously(self):
        from shifts.services import request_export

        with self.assertRaises(DomainError):
            request_export(
                location=self.t.location, actor=self.manager,
                kind=ExportKind.AUDIT_TRAIL, params={"since": "not-a-date"},
            )
        # Nothing was queued or persisted.
        self.assertEqual(ExportRun.objects.count(), 0)

    def test_a_valid_since_is_accepted(self):
        from shifts.services import request_export

        with self.captureOnCommitCallbacks(execute=False):
            run = request_export(
                location=self.t.location, actor=self.manager,
                kind=ExportKind.AUDIT_TRAIL, params={"since": "2026-01-01"},
            )
        self.assertEqual(run.status, RunState.PENDING)

    def test_a_full_timestamp_is_accepted(self):
        from shifts.services import request_export

        with self.captureOnCommitCallbacks(execute=False):
            request_export(
                location=self.t.location, actor=self.manager,
                kind=ExportKind.AUDIT_TRAIL, params={"since": "2026-01-01T08:30:00Z"},
            )

    def test_the_api_returns_400_not_a_failed_run(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.post(
            "/api/v1/exports/",
            data={"location": self.t.location.id, "kind": ExportKind.AUDIT_TRAIL,
                  "params": {"since": "garbage"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ExportRun.objects.count(), 0)
