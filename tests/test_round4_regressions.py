"""Regression tests for the round-4 findings."""
from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from shifts.enums import (
    CapabilityTier,
    ExportKind,
    IntegrationStatus,
    OutboxState,
    RunState,
    ShiftState,
)
from shifts.models import (
    ExportRun,
    IntegrationConnection,
    Location,
    ManagerLogEntry,
    OutboxEvent,
    Shift,
)
from shifts.services import WebhookDeliveryError, drain_outbox, publish_outbox_event
from tests.factories import Tenant


class DeferredLoadTests(TestCase):
    """#20: from_db used getattr, which recursed on any deferred field."""

    def setUp(self):
        self.t = Tenant("Defer")
        self.other = Tenant("DeferB")
        for i in range(5):
            ManagerLogEntry.objects.create(
                organization=self.t.org, location=self.t.location,
                shift=self.t.shift, body=f"note {i}",
            )

    def test_only_does_not_recurse(self):
        """`.only()` raised RecursionError on every tenant-scoped model."""
        with CaptureQueriesContext(connection) as ctx:
            rows = list(ManagerLogEntry.objects.only("body"))
        self.assertEqual(len(rows), 5)
        self.assertEqual(len(ctx.captured_queries), 1, "from_db fired a query per row")

    def test_defer_does_not_recurse(self):
        with CaptureQueriesContext(connection) as ctx:
            rows = list(ManagerLogEntry.objects.defer("location", "organization"))
        self.assertEqual(len(rows), 5)
        self.assertEqual(len(ctx.captured_queries), 1)

    def test_a_partially_loaded_row_still_guards_its_tenancy(self):
        """A deferred row cannot vouch for tenancy, so it must be verified."""
        entry = ManagerLogEntry.objects.only("body").first()
        entry.location_id = self.other.location.id
        with self.assertRaises(ValidationError):
            entry.save()

    def test_a_partial_refresh_does_not_bless_a_move(self):
        """DeferredAttribute loads via refresh_from_db(fields=[...]).

        Re-stamping the remembered tenancy there would adopt the caller's
        assignment as though the database had returned it.
        """
        entry = ManagerLogEntry.objects.only("body").first()
        entry.location_id = self.other.location.id
        entry.refresh_from_db(fields=["organization"])  # partial: must not re-stamp
        with self.assertRaises(ValidationError):
            entry.save()

    def test_a_full_refresh_re_establishes_tenancy_cheaply(self):
        entry = ManagerLogEntry.objects.first()
        entry.refresh_from_db()
        with CaptureQueriesContext(connection) as ctx:
            entry.body = "changed"
            entry.save(update_fields=["body", "updated_at"])
        selects = [q for q in ctx.captured_queries if q["sql"].strip().upper().startswith("SELECT")]
        self.assertEqual(selects, [])

    def test_a_fully_loaded_plain_update_costs_nothing_extra(self):
        entry = ManagerLogEntry.objects.first()
        with CaptureQueriesContext(connection) as ctx:
            entry.body = "changed"
            entry.save(update_fields=["body", "updated_at"])
        selects = [q for q in ctx.captured_queries if q["sql"].strip().upper().startswith("SELECT")]
        self.assertEqual(selects, [])


class WebhookDeliveryTests(TestCase):
    """#21: the transport logged and reported success without sending."""

    def setUp(self):
        self.t = Tenant("Hook")
        OutboxEvent.objects.all().delete()
        self.integration = IntegrationConnection.objects.create(
            organization=self.t.org, location=self.t.location, provider="webhook",
            status=IntegrationStatus.CONNECTED, config={"url": "https://example.com/hook"},
        )
        self.integration.set_secrets({"signing_secret": "shh"})
        self.integration.save()
        self.event = OutboxEvent.objects.create(
            organization=self.t.org, event_type="TaskCompleted", payload={"late": False}
        )

    def test_a_real_post_is_made(self):
        # Patch the delivery seam (which also does the SSRF validation), so the
        # test exercises the publisher without real DNS or sockets.
        captured = {}

        def _fake_deliver(url, body, headers, timeout):
            captured["url"] = url
            captured["body"] = json.loads(body)
            captured["headers"] = headers
            return 200

        with patch("shifts.webhooks.deliver", _fake_deliver):
            delivered = publish_outbox_event(self.event)

        self.assertEqual(delivered, 1)
        self.assertEqual(captured["url"], "https://example.com/hook")
        self.assertEqual(captured["body"]["type"], "TaskCompleted")
        self.assertEqual(captured["body"]["payload"], {"late": False})

    def test_a_signing_secret_produces_a_signature(self):
        self.integration.encrypted_secrets = {"signing_secret": "shh"}
        self.integration.save()
        captured = {}

        def _fake_deliver(url, body, headers, timeout):
            captured.update(headers)
            return 200

        with patch("shifts.webhooks.deliver", _fake_deliver):
            publish_outbox_event(self.event)
        signature = captured.get("X-ShiftOS-Signature", "")
        self.assertIn("t=", signature)
        self.assertIn("v1=", signature)

    def test_a_rejecting_subscriber_makes_the_event_retry(self):
        """A non-2xx used to be invisible; the event was marked delivered."""

        def _reject(url, body, headers, timeout):
            return 500

        with patch("shifts.webhooks.deliver", _reject):
            result = drain_outbox()

        self.event.refresh_from_db()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.event.state, OutboxState.PENDING)
        self.assertEqual(self.event.attempts, 1)
        self.assertIn("500", self.event.last_error)

    def test_an_unreachable_subscriber_raises_rather_than_reporting_success(self):
        import urllib.error

        def _boom(url, body, headers, timeout):
            raise urllib.error.URLError("connection refused")

        with patch("shifts.webhooks.deliver", _boom):
            with self.assertRaises(WebhookDeliveryError):
                publish_outbox_event(self.event)

    def test_an_internal_target_is_rejected_before_the_network(self):
        """SSRF: a webhook aimed at an internal address must never be sent.

        deliver is deliberately NOT patched: the real validator must refuse the
        metadata endpoint. drain_outbox records it as a failure to retry.
        """
        self.integration.config = {"url": "http://169.254.169.254/latest/meta-data/"}
        self.integration.save()
        result = drain_outbox()
        self.assertEqual(result["failed"], 1)
        self.event.refresh_from_db()
        self.assertIn("non-public", self.event.last_error)

    def test_an_integration_with_no_url_is_a_failure_not_a_success(self):
        self.integration.config = {}
        self.integration.save()
        with self.assertRaises(WebhookDeliveryError):
            publish_outbox_event(self.event)

    def test_a_disconnected_integration_is_not_a_subscriber(self):
        self.integration.status = IntegrationStatus.DISABLED
        self.integration.save()
        self.assertEqual(publish_outbox_event(self.event), 0)


class ExportGenerationTests(TestCase):
    """#22: exports rendered inline and buffered the whole file in memory."""

    def setUp(self):
        self.t = Tenant("Exp4")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        # Materialising writes TASK_GENERATED audit rows, which is what the
        # audit-trail export actually reads.
        from shifts.services import materialize_shift_tasks

        materialize_shift_tasks(self.t.shift)

    def test_request_export_returns_immediately_and_queues(self):
        from shifts.services import request_export

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            run = request_export(
                location=self.t.location, actor=self.manager, kind=ExportKind.AUDIT_TRAIL
            )
        self.assertEqual(run.status, RunState.PENDING)
        self.assertFalse(run.artifact)
        self.assertEqual(len(callbacks), 1, "nothing was queued")

    def test_the_worker_fills_the_run_in(self):
        from shifts.services import request_export

        with self.captureOnCommitCallbacks(execute=True):
            run = request_export(
                location=self.t.location, actor=self.manager, kind=ExportKind.AUDIT_TRAIL
            )
        run.refresh_from_db()
        self.assertEqual(run.status, RunState.SUCCEEDED)
        self.assertTrue(run.artifact)
        self.assertGreater(run.row_count, 0)

    def test_a_large_export_streams_rather_than_buffering(self):
        for i in range(300):
            ManagerLogEntry.objects.create(
                organization=self.t.org, location=self.t.location,
                shift=self.t.shift, body=f"entry {i}",
            )
        run = ExportRun.objects.create(
            organization=self.t.org, location=self.t.location,
            kind=ExportKind.AUDIT_TRAIL, params={}, created_by=self.manager,
        )
        from shifts.services import generate_export

        generate_export(run)
        run.refresh_from_db()
        self.assertEqual(run.status, RunState.SUCCEEDED)
        run.artifact.open("r")
        try:
            lines = run.artifact.read().strip().splitlines()
        finally:
            run.artifact.close()
        self.assertEqual(len(lines) - 1, run.row_count)

    def test_a_failed_render_records_the_error(self):
        run = ExportRun.objects.create(
            organization=self.t.org, location=self.t.location,
            kind=ExportKind.AUDIT_TRAIL, params={}, created_by=self.manager,
        )
        from shifts.services import generate_export

        with patch("shifts.services._render_export", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                generate_export(run)
        run.refresh_from_db()
        self.assertEqual(run.status, RunState.FAILED)
        self.assertIn("disk full", run.error)

    def test_the_task_is_idempotent_for_a_finished_run(self):
        from shifts.tasks import build_export

        run = ExportRun.objects.create(
            organization=self.t.org, location=self.t.location,
            kind=ExportKind.AUDIT_TRAIL, params={}, status=RunState.SUCCEEDED,
            created_by=self.manager,
        )
        self.assertEqual(build_export(run.pk)["already_handled"], run.pk)

    def test_the_task_survives_a_missing_run(self):
        from shifts.tasks import build_export

        self.assertEqual(build_export(999999), {"missing": 999999})


class ExportEndpointTests(TestCase):
    """The export capability had no HTTP surface at all."""

    def setUp(self):
        self.t = Tenant("ExpApi")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.t.item("Task")
        from shifts.services import materialize_shift_tasks

        materialize_shift_tasks(self.t.shift)

    def _login(self, who="mgr@x.com"):
        self.assertTrue(self.client.login(username=who, password="floor-pass-9871"))

    def test_requesting_an_export_returns_202_and_does_not_block(self):
        self._login()
        response = self.client.post(
            "/api/v1/exports/",
            data={"location": self.t.location.id, "kind": ExportKind.AUDIT_TRAIL},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], RunState.PENDING)

    def test_staff_cannot_request_an_export(self):
        self._login("staff@x.com")
        response = self.client.post(
            "/api/v1/exports/",
            data={"location": self.t.location.id, "kind": ExportKind.AUDIT_TRAIL},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_another_tenants_location_is_404(self):
        other = Tenant("ExpApiB")
        self._login()
        response = self.client.post(
            "/api/v1/exports/",
            data={"location": other.location.id, "kind": ExportKind.AUDIT_TRAIL},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    def test_downloading_a_pending_export_is_refused(self):
        self._login()
        run = ExportRun.objects.create(
            organization=self.t.org, location=self.t.location,
            kind=ExportKind.AUDIT_TRAIL, params={}, created_by=self.manager,
        )
        response = self.client.get(f"/api/v1/exports/{run.pk}/download/")
        self.assertEqual(response.status_code, 400)

    def test_a_finished_export_downloads(self):
        from shifts.services import generate_export

        self._login()
        run = generate_export(
            ExportRun.objects.create(
                organization=self.t.org, location=self.t.location,
                kind=ExportKind.AUDIT_TRAIL, params={}, created_by=self.manager,
            )
        )
        response = self.client.get(f"/api/v1/exports/{run.pk}/download/")
        self.assertEqual(response.status_code, 200)
        body = b"".join(response.streaming_content).decode()
        self.assertIn("verb", body.splitlines()[0])

    def test_an_expired_export_is_gone(self):
        from shifts.services import generate_export

        self._login()
        run = generate_export(
            ExportRun.objects.create(
                organization=self.t.org, location=self.t.location,
                kind=ExportKind.AUDIT_TRAIL, params={}, created_by=self.manager,
            )
        )
        ExportRun.objects.filter(pk=run.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(
            self.client.get(f"/api/v1/exports/{run.pk}/download/").status_code, 404
        )

    def test_exports_do_not_leak_across_tenants(self):
        other = Tenant("ExpApiC")
        ExportRun.objects.create(
            organization=other.org, location=other.location,
            kind=ExportKind.AUDIT_TRAIL, params={},
        )
        self._login()
        self.assertEqual(self.client.get("/api/v1/exports/").json()["results"], [])


class SeedDemoTests(TestCase):
    """#23: the demo entrypoint shipped at 0% coverage."""

    def test_seed_demo_builds_a_working_demo(self):
        from django.contrib.auth import get_user_model
        from shifts.models import Organization, RecurringRule, TaskInstance

        call_command("seed_demo", verbosity=0)

        owner = get_user_model().objects.get(username="owner@example.com")
        self.assertTrue(owner.check_password("shiftos-demo"))
        self.assertTrue(Organization.objects.filter(name="North Star Hospitality").exists())

        location = Location.objects.get(name="North Star Bar")
        shift = Shift.objects.get(location=location, kind="service")
        self.assertEqual(shift.state, ShiftState.OPENING)
        self.assertEqual(TaskInstance.objects.filter(shift=shift).count(), 8)
        self.assertTrue(RecurringRule.objects.filter(location=location).exists())

    def test_seed_demo_is_idempotent(self):
        from shifts.models import TaskInstance

        call_command("seed_demo", verbosity=0)
        counts = (Shift.objects.count(), TaskInstance.objects.count(), Location.objects.count())
        call_command("seed_demo", verbosity=0)
        self.assertEqual(
            (Shift.objects.count(), TaskInstance.objects.count(), Location.objects.count()),
            counts,
            "re-seeding duplicated demo data",
        )

    def test_the_demo_shift_uses_the_venues_business_date(self):
        from shifts.business_time import business_date_for

        call_command("seed_demo", verbosity=0)
        location = Location.objects.get(name="North Star Bar")
        shift = Shift.objects.get(location=location, kind="service")
        self.assertEqual(shift.business_date, business_date_for(timezone.now(), location))

    def test_the_demo_dashboard_loads(self):
        call_command("seed_demo", verbosity=0)
        self.assertTrue(self.client.login(username="owner@example.com", password="shiftos-demo"))
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ice wells filled")
