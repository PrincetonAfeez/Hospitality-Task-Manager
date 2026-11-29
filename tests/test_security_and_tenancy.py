"""Regression tests for the remediation pass.

Each test here pins a defect that was empirically confirmed against the original
code. The docstrings say what used to happen, so a future change that reopens
one of these holes fails loudly instead of silently.
"""
from __future__ import annotations

from datetime import timedelta

from django.test import Client, TestCase
from django.utils import timezone

from shifts.enums import CapabilityTier, EvidenceKind, Priority, ShiftState, TaskState
from shifts.models import (
    AppendOnlyViolation,
    AuditEvent,
    DomainError,
    EvidenceArtifact,
    ManagerLogEntry,
    Shift,
)
from shifts.policies import InsufficientTier
from shifts.services import (
    complete_task,
    freeze_handoff_packet,
    materialize_shift_tasks,
    skip_task,
    start_task,
    transition_shift,
)
from tests.factories import Tenant


def login(username: str) -> Client:
    client = Client()
    assert client.login(username=username, password="floor-pass-9871")
    return client


class ShiftActionDispatchTests(TestCase):
    def setUp(self):
        self.t = Tenant("Dispatch")
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_arbitrary_model_methods_are_not_dispatchable(self):
        """`getattr(shift, action)` reached any public method.

        POST /shifts/N/delete/ previously called Shift.delete(actor=...) and
        raised TypeError -> 500.
        """
        client = login("mgr@x.com")
        for action in ["delete", "save", "refresh_from_db", "build_handoff_payload"]:
            response = client.post(f"/shifts/{self.t.shift.id}/{action}/", {})
            self.assertEqual(response.status_code, 404, f"{action} should not dispatch")
        self.assertTrue(Shift.objects.filter(pk=self.t.shift.pk).exists())

    def test_staff_cannot_cancel_a_shift(self):
        """`cancel` was missing from the tier map, so it defaulted to STAFF."""
        client = login("staff@x.com")
        response = client.post(f"/shifts/{self.t.shift.id}/cancel/", {"reason": "because"})
        self.assertEqual(response.status_code, 403)
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.SCHEDULED)

    def test_manager_can_cancel_with_a_reason(self):
        client = login("mgr@x.com")
        response = client.post(
            f"/shifts/{self.t.shift.id}/cancel/", {"reason": "Kitchen flood"}
        )
        self.assertEqual(response.status_code, 302)
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.CANCELLED)

    def test_cancel_without_a_reason_is_refused(self):
        client = login("mgr@x.com")
        client.post(f"/shifts/{self.t.shift.id}/cancel/", {"reason": ""})
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.SCHEDULED)

    def test_force_open_requires_a_real_reason(self):
        transition_shift(self.t.shift, "start_opening", actor=self.manager)
        with self.assertRaises(DomainError):
            transition_shift(self.t.shift, "force_open", actor=self.manager, reason="   ")


class UrlRoutingTests(TestCase):
    """`<str:action>` sat above the literal routes and shadowed all of them."""

    def setUp(self):
        self.t = Tenant("Routing")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_literal_routes_are_not_shadowed_by_the_action_route(self):
        from django.urls import resolve

        expected = {
            f"/shifts/{self.t.shift.id}/log/": "create_log",
            f"/shifts/{self.t.shift.id}/86/": "update_86",
            f"/shifts/{self.t.shift.id}/incidents/": "create_incident",
            f"/shifts/{self.t.shift.id}/handoff/": "handoff_preview",
        }
        for path, name in expected.items():
            self.assertEqual(resolve(path).url_name, name, f"{path} resolved to the wrong view")

    def test_manager_log_post_actually_creates_an_entry(self):
        client = login("mgr@x.com")
        response = client.post(
            f"/shifts/{self.t.shift.id}/log/",
            {"category": "note", "severity": Priority.MEDIUM, "body": "Walk-in cooler at 41F"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ManagerLogEntry.objects.filter(body="Walk-in cooler at 41F").exists())


class PhaseGateTests(TestCase):
    def setUp(self):
        self.t = Tenant("Gate")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.t.item("Ice wells filled", blocks_phase_exit=True)
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.get()

    def test_skipping_a_blocking_task_does_not_open_the_gate(self):
        """SKIPPED was in DONE_TASK_STATES, so any skip cleared the gate."""
        transition_shift(self.t.shift, "start_opening", actor=self.manager)
        skip_task(self.task, "Ice machine broken", actor=self.manager)

        with self.assertRaises(DomainError):
            transition_shift(self.t.shift, "open_service", actor=self.manager)
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.OPENING)

    def test_staff_cannot_skip_a_blocking_task(self):
        with self.assertRaises(InsufficientTier):
            skip_task(self.task, "cba", actor=self.staff)

    def test_skip_requires_a_reason(self):
        with self.assertRaises(DomainError):
            skip_task(self.task, "  ", actor=self.manager)

    def test_completing_the_blocking_task_does_open_the_gate(self):
        transition_shift(self.t.shift, "start_opening", actor=self.manager)
        complete_task(self.task, actor=self.staff)
        shift = transition_shift(self.t.shift, "open_service", actor=self.manager)
        self.assertEqual(shift.state, ShiftState.OPEN)

    def test_a_task_awaiting_verification_does_not_open_the_gate(self):
        """COMPLETED satisfied the gate even when verification was required."""
        self.t.shift.tasks.update(requires_verification=True)
        transition_shift(self.t.shift, "start_opening", actor=self.manager)
        complete_task(self.task, actor=self.staff)
        with self.assertRaises(DomainError):
            transition_shift(self.t.shift, "open_service", actor=self.manager)


class EvidenceTests(TestCase):
    def setUp(self):
        self.t = Tenant("Evidence")
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Line temp log", evidence_kinds=[EvidenceKind.TEMPERATURE])
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.get()

    def test_zero_is_a_real_reading(self):
        """`numeric_value or None` discarded a legitimate reading of 0."""
        from shifts.services import attach_evidence

        evidence = attach_evidence(
            location=self.t.location,
            actor=self.staff,
            task=self.task,
            kind=EvidenceKind.TEMPERATURE,
            numeric_value=0,
        )
        evidence.refresh_from_db()
        self.assertEqual(float(evidence.numeric_value), 0.0)

    def test_evidence_must_have_a_parent(self):
        """clean() never ran: attach_evidence uses objects.create()."""
        from shifts.services import attach_evidence

        with self.assertRaises(DomainError):
            attach_evidence(
                location=self.t.location,
                actor=self.staff,
                task=None,
                log_entry=None,
                kind=EvidenceKind.TEXT,
                text_value="orphan",
            )
        self.assertEqual(EvidenceArtifact.objects.count(), 0)

    def test_pending_evidence_is_not_a_dead_end(self):
        """complete/reopen/skip/start were ALL illegal from this state."""
        complete_task(self.task, actor=self.staff)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.COMPLETION_PENDING_EVIDENCE)

        from shifts.services import attach_evidence

        attach_evidence(
            location=self.t.location,
            actor=self.staff,
            task=self.task,
            kind=EvidenceKind.TEMPERATURE,
            numeric_value="38.5",
        )
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.COMPLETED)

    def test_rejected_evidence_returns_the_task_to_the_floor(self):
        from shifts.services import reject_task_evidence

        complete_task(self.task, actor=self.staff)
        task = reject_task_evidence(self.task, "Thermometer not in frame", actor=self.manager)
        self.assertEqual(task.state, TaskState.EVIDENCE_REJECTED)
        # And it can be re-completed rather than being stranded.
        complete_task(task, actor=self.staff)
        task.refresh_from_db()
        self.assertIn(
            task.state, (TaskState.COMPLETED, TaskState.COMPLETION_PENDING_EVIDENCE)
        )


class StationScopingTests(TestCase):
    def setUp(self):
        self.t = Tenant("Stations")
        self.bartender = self.t.member("bar@x.com", CapabilityTier.STAFF, stations=[self.t.bar])
        self.t.item("Walk cooler locked", stations=[self.t.kitchen])
        materialize_shift_tasks(self.t.shift)
        self.kitchen_task = self.t.shift.tasks.get()

    def test_staff_cannot_start_another_stations_task(self):
        """can_see_task guarded complete() only; start/skip/verify were open."""
        with self.assertRaises(DomainError):
            start_task(self.kitchen_task, actor=self.bartender)

    def test_staff_cannot_complete_another_stations_task(self):
        with self.assertRaises(DomainError):
            complete_task(self.kitchen_task, actor=self.bartender)


class TenantIsolationTests(TestCase):
    def setUp(self):
        self.a = Tenant("Alpha")
        self.b = Tenant("Beta")
        self.a_user = self.a.member("alpha@x.com", CapabilityTier.OWNER)
        self.b_user = self.b.member("beta@x.com", CapabilityTier.OWNER)
        self.a.item("Alpha task")
        materialize_shift_tasks(self.a.shift)

    def test_dashboard_of_another_tenant_is_a_404(self):
        client = login("beta@x.com")
        response = client.get(f"/locations/{self.a.location.id}/")
        self.assertEqual(response.status_code, 404)

    def test_api_task_list_never_leaks_across_tenants(self):
        client = login("beta@x.com")
        response = client.get("/api/v1/tasks/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])

    def test_api_shift_filter_from_another_tenant_is_404_not_500(self):
        """require_member raised NotAMember, which DRF turned into a 500."""
        client = login("beta@x.com")
        response = client.get(f"/api/v1/tasks/?shift={self.a.shift.id}")
        self.assertEqual(response.status_code, 404)

    def test_task_action_on_another_tenant_is_404(self):
        client = login("beta@x.com")
        task = self.a.shift.tasks.first()
        response = client.post(f"/tasks/{task.id}/start/", {})
        self.assertEqual(response.status_code, 404)

    def test_organization_mismatch_is_refused(self):
        """organization was denormalised and never checked against location."""
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            Shift.objects.create(
                organization=self.b.org,  # wrong org for this location
                location=self.a.location,
                business_date=timezone.now().date(),
                utc_start=timezone.now(),
                utc_end=timezone.now() + timedelta(hours=4),
            )

    def test_deactivated_location_loses_access(self):
        """is_active existed on Location/Organization and was never consulted."""
        client = login("alpha@x.com")
        self.assertEqual(client.get("/").status_code, 200)

        self.a.location.is_active = False
        self.a.location.save()
        response = client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "shifts/no_access.html")

    def test_deactivated_organization_loses_access(self):
        client = login("alpha@x.com")
        self.a.org.is_active = False
        self.a.org.save()
        self.assertTemplateUsed(client.get("/"), "shifts/no_access.html")


class ApiContractTests(TestCase):
    def setUp(self):
        self.t = Tenant("Api")
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Bathroom check")
        materialize_shift_tasks(self.t.shift)

    def test_list_endpoints_paginate_instead_of_500(self):
        """CursorPagination defaulted to ordering="created"; no model has it."""
        client = login("mgr@x.com")
        for path in ["/api/v1/tasks/", "/api/v1/locations/", "/api/v1/manager-log/", "/api/v1/notifications/"]:
            response = client.get(path)
            self.assertEqual(response.status_code, 200, f"{path} -> {response.status_code}")
            self.assertIn("results", response.json())

    def test_staff_cannot_delete_a_manager_log_entry(self):
        """ModelViewSet exposed destroy/update to any member, past the audit trail."""
        entry = ManagerLogEntry.objects.create(
            organization=self.t.org,
            location=self.t.location,
            shift=self.t.shift,
            author=self.manager,
            body="Private note",
        )
        client = login("staff@x.com")
        response = client.delete(f"/api/v1/manager-log/{entry.id}/")
        self.assertEqual(response.status_code, 405)
        self.assertTrue(ManagerLogEntry.objects.filter(pk=entry.pk).exists())

    def test_staff_cannot_patch_a_manager_log_entry(self):
        entry = ManagerLogEntry.objects.create(
            organization=self.t.org,
            location=self.t.location,
            shift=self.t.shift,
            author=self.manager,
            body="Original",
        )
        client = login("staff@x.com")
        response = client.patch(
            f"/api/v1/manager-log/{entry.id}/",
            data='{"body": "Rewritten"}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 405)
        entry.refresh_from_db()
        self.assertEqual(entry.body, "Original")

    def test_staff_verifying_gets_403_not_500(self):
        task = self.t.shift.tasks.first()
        complete_task(task, actor=self.staff)
        client = login("staff@x.com")
        response = client.post(f"/api/v1/tasks/{task.id}/verify/")
        self.assertEqual(response.status_code, 403)


class ApiTokenTests(TestCase):
    def setUp(self):
        self.t = Tenant("Tokens")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.t.item("Bathroom check")
        materialize_shift_tasks(self.t.shift)

    def _issue(self, **kwargs):
        from shifts.services import issue_api_token

        return issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="integration",
            scopes=[kwargs.pop("scope", "tasks:read")],
            actor=self.owner,
            **kwargs,
        )

    def test_a_valid_token_authenticates(self):
        """ApiToken existed but no authentication backend ever consumed it."""
        _, secret = self._issue()
        response = self.client.get("/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 200)

    def test_a_revoked_token_is_rejected(self):
        """matches() checked the digest but never revoked_at or expires_at."""
        token, secret = self._issue()
        token.revoke()
        token.save()
        response = self.client.get("/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 401)

    def test_an_expired_token_is_rejected(self):
        token, secret = self._issue(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.client.get("/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 401)

    def test_a_forged_token_is_rejected(self):
        token, _ = self._issue()
        response = self.client.get(
            "/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {token.prefix}.not-the-secret"
        )
        self.assertEqual(response.status_code, 401)

    def test_scopes_are_enforced(self):
        _, secret = self._issue(scope="tasks:read")
        task = self.t.shift.tasks.first()
        response = self.client.post(
            f"/api/v1/tasks/{task.id}/start/", HTTP_AUTHORIZATION=f"Bearer {secret}"
        )
        self.assertEqual(response.status_code, 403)


class AuditIntegrityTests(TestCase):
    def setUp(self):
        self.t = Tenant("Audit")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)

    def test_bulk_delete_is_refused(self):
        """delete() on the model is never consulted by QuerySet.delete()."""
        self.assertGreater(AuditEvent.objects.count(), 0)
        with self.assertRaises(AppendOnlyViolation):
            AuditEvent.objects.all().delete()
        self.assertGreater(AuditEvent.objects.count(), 0)

    def test_bulk_update_is_refused(self):
        with self.assertRaises(AppendOnlyViolation):
            AuditEvent.objects.all().update(verb="task.completed")

    def test_instance_delete_is_refused(self):
        with self.assertRaises(AppendOnlyViolation):
            AuditEvent.objects.first().delete()

    def test_editing_an_existing_event_is_refused(self):
        event = AuditEvent.objects.first()
        event.verb = "task.completed"
        with self.assertRaises(AppendOnlyViolation):
            event.save()

    def test_retention_purge_is_the_sanctioned_path(self):
        deleted = AuditEvent.objects.purge_for_retention(timezone.now() + timedelta(days=1))
        self.assertGreater(deleted[0], 0)
        self.assertEqual(AuditEvent.objects.count(), 0)


class ShiftSelectionTests(TestCase):
    def setUp(self):
        self.t = Tenant("Selection")
        self.user = self.t.member("owner@x.com", CapabilityTier.OWNER)

    def _shift_on(self, business_date, **kwargs):
        start = timezone.now() + timedelta(days=(business_date - self.t.shift.business_date).days)
        return Shift.objects.create(
            organization=self.t.org,
            location=self.t.location,
            business_date=business_date,
            kind="custom",
            utc_start=start,
            utc_end=start + timedelta(hours=4),
            **kwargs,
        )

    def test_a_future_shift_does_not_hijack_the_dashboard(self):
        """order_by("-business_date") surfaced a shift 14 days out."""
        from shifts.selectors import current_shift_for

        self._shift_on(self.t.shift.business_date + timedelta(days=14))
        self.assertEqual(current_shift_for(self.t.location), self.t.shift)

    def test_a_closed_shift_stops_being_current(self):
        """Only CANCELLED/HANDED_OFF were excluded, so CLOSED pinned forever."""
        from shifts.selectors import current_shift_for

        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save()
        self.assertIsNone(current_shift_for(self.t.location))

    def test_handoff_retires_the_shift(self):
        """HANDED_OFF was unreachable: no transition ever set it."""
        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save()
        freeze_handoff_packet(self.t.shift, actor=self.user)
        shift = transition_shift(self.t.shift, "hand_off", actor=self.user)
        self.assertEqual(shift.state, ShiftState.HANDED_OFF)

    def test_handoff_requires_a_frozen_packet(self):
        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save()
        with self.assertRaises(DomainError):
            transition_shift(self.t.shift, "hand_off", actor=self.user)


class HandoffFlowTests(TestCase):
    def setUp(self):
        self.t = Tenant("Handoff")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_freezing_is_reachable_over_http(self):
        """The dashboard linked with <a href>, but freeze only ran on POST."""
        from shifts.enums import ShiftState

        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save(update_fields=["state"])
        client = login("mgr@x.com")
        response = client.post(f"/shifts/{self.t.shift.id}/handoff/freeze/", {})
        self.assertEqual(response.status_code, 302)
        self.t.shift.refresh_from_db()
        self.assertTrue(hasattr(self.t.shift, "handoff_packet"))

    def test_preview_get_does_not_freeze(self):
        client = login("mgr@x.com")
        client.get(f"/shifts/{self.t.shift.id}/handoff/")
        self.t.shift.refresh_from_db()
        self.assertFalse(hasattr(self.t.shift, "handoff_packet"))


class OverdueSweepTests(TestCase):
    def setUp(self):
        self.t = Tenant("Sweep")
        self.t.item("Late task", due_offset_minutes=-600)
        materialize_shift_tasks(self.t.shift)

    def test_tasks_on_a_cancelled_shift_are_not_swept(self):
        """The sweep ignored shift state and manufactured permanent noise."""
        from shifts.services import sweep_overdue_tasks

        self.t.shift.state = ShiftState.CANCELLED
        self.t.shift.save()
        self.assertEqual(sweep_overdue_tasks(), 0)

    def test_tasks_on_a_live_shift_are_swept(self):
        from shifts.services import sweep_overdue_tasks

        self.assertEqual(sweep_overdue_tasks(), 1)
        self.assertEqual(self.t.shift.tasks.get().state, TaskState.OVERDUE)
