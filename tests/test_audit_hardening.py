"""Regression tests for the production-readiness audit fixes (A1-A14)."""
from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from shifts.ai import AISummaryError
from shifts.enums import CapabilityTier, EvidenceKind
from shifts.models import EvidenceArtifact, Subscription, TaskInstance
from shifts.services import _send_email, materialize_shift_tasks, signup_restaurant
from tests.factories import Tenant


@override_settings(RATELIMIT_ENABLE=True)
class RateLimitTests(TestCase):
    def setUp(self):
        cache.clear()  # counters are shared per-process

    def test_signup_is_rate_limited(self):
        # limit=5/hour per IP; the 6th POST is refused with 429.
        payload = {"restaurant_name": "", "email": "", "password": "", "timezone_name": "America/Los_Angeles"}
        statuses = [self.client.post("/signup/", payload).status_code for _ in range(6)]
        self.assertNotIn(429, statuses[:5])
        self.assertEqual(statuses[5], 429)

    def test_login_is_rate_limited(self):
        for _ in range(10):
            self.client.post("/accounts/login/", {"username": "x@x.com", "password": "nope"})
        self.assertEqual(
            self.client.post("/accounts/login/", {"username": "x@x.com", "password": "nope"}).status_code,
            429,
        )


class EvidenceAccessTests(TestCase):
    def setUp(self):
        self.t = Tenant("Ev Co")
        self.member = self.t.member("member@x.com", CapabilityTier.STAFF)
        self.t.item("Temp check")
        materialize_shift_tasks(self.t.shift)
        task = TaskInstance.objects.filter(shift=self.t.shift).first()
        self.artifact = EvidenceArtifact.objects.create(
            organization=self.t.org, location=self.t.location, task=task, kind=EvidenceKind.PHOTO,
            file=SimpleUploadedFile("e.jpg", b"\xff\xd8\xff\xd9", content_type="image/jpeg"),
            content_type="image/jpeg",
        )

    def test_member_can_fetch_evidence(self):
        self.assertTrue(self.client.login(username="member@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/evidence/{self.artifact.id}/")
        self.assertEqual(response.status_code, 200)

    def test_non_member_gets_404(self):
        other = Tenant("Other Co")
        other.member("outsider@x.com", CapabilityTier.OWNER)
        self.assertTrue(self.client.login(username="outsider@x.com", password="floor-pass-9871"))
        self.assertEqual(self.client.get(f"/evidence/{self.artifact.id}/").status_code, 404)

    def test_anonymous_is_redirected(self):
        response = self.client.get(f"/evidence/{self.artifact.id}/")
        self.assertEqual(response.status_code, 302)  # to login


class SignupDegradationTests(TestCase):
    def test_signup_survives_a_billing_gateway_outage(self):
        from shifts.billing import BillingError

        with mock.patch("shifts.services.start_subscription_trial", side_effect=BillingError("down")):
            owner, org, location = signup_restaurant(
                email="resilient@x.com", password="ferment-2026-xyz",
                restaurant_name="Resilient", timezone_name="America/Los_Angeles",
            )
        # Account is fully created; a fail-closed local subscription blocks access
        # until billing recovers (never leave self-serve orgs permanently ungated).
        self.assertTrue(get_user_model().objects.filter(username="resilient@x.com").exists())
        sub = Subscription.objects.get(organization=org)
        self.assertTrue(sub.is_blocking())


class EmailLoggingTests(TestCase):
    def test_send_email_swallows_but_reports_failure(self):
        message = mock.Mock()
        message.send.side_effect = OSError("smtp down")
        message.subject = "Test"
        with self.assertLogs("shifts.services", level="ERROR"):
            self.assertFalse(_send_email(message))


class AIGracefulFailureTests(TestCase):
    def setUp(self):
        from shifts.enums import ShiftState
        from shifts.services import freeze_handoff_packet

        self.t = Tenant("AI Fail Co")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save(update_fields=["state", "updated_at"])
        self.packet = freeze_handoff_packet(self.t.shift, actor=self.manager)

    def test_provider_failure_does_not_500(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        with mock.patch(
            "shifts.ai.FakeLLM.summarize_shift", side_effect=AISummaryError("provider down")
        ):
            response = self.client.post(f"/shifts/{self.t.shift.id}/handoff/summary/")
        self.assertEqual(response.status_code, 302)  # graceful redirect, not a 500
        self.packet.refresh_from_db()
        self.assertEqual(self.packet.ai_summary, "")


class PasswordResetTests(TestCase):
    def test_reset_request_sends_an_email(self):
        get_user_model().objects.create_user("reset@x.com", email="reset@x.com", password="floor-pass-9871")
        self.assertEqual(self.client.get("/accounts/password_reset/").status_code, 200)
        response = self.client.post("/accounts/password_reset/", {"email": "reset@x.com"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("reset", mail.outbox[0].subject.lower())


class OpenAPISchemaTests(TestCase):
    def test_schema_endpoint_serves_openapi(self):
        get_user_model().objects.create_user("api@x.com", password="floor-pass-9871")
        self.assertTrue(self.client.login(username="api@x.com", password="floor-pass-9871"))
        response = self.client.get("/api/v1/schema/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("openapi", response.content[:64].decode(errors="ignore").lower())


class PublicPagesAndHeadersTests(TestCase):
    def test_terms_and_privacy_render(self):
        self.assertEqual(self.client.get("/terms/").status_code, 200)
        self.assertContains(self.client.get("/privacy/"), "Anthropic")

    def test_security_headers_present(self):
        response = self.client.get("/terms/")
        self.assertIn("Content-Security-Policy", response)
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertIn("X-Request-ID", response)
