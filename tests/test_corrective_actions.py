"""Corrective Actions (CAPA) — module 1.

Covers the lifecycle, auto-raise from incidents/standard-misses, one-open-per-
source dedup, tier enforcement, separation-of-duties on verify, overdue
escalation, the dashboard surface, tenant isolation, and the API.
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from shifts.enums import (
    ApiScope,
    CapabilityTier,
    CorrectiveActionKind,
    CorrectiveActionSource,
    CorrectiveActionState,
    EscalationTarget,
    Priority,
)
from shifts.models import (
    AuditEvent,
    CorrectiveAction,
    DomainError,
    EscalationRule,
    Notification,
    ServiceStandard,
)
from shifts.policies import InsufficientTier
from shifts.services import (
    assign_corrective_action,
    cancel_corrective_action,
    issue_api_token,
    log_incident,
    materialize_shift_tasks,
    raise_corrective_action,
    record_timing_check,
    resolve_corrective_action,
    start_corrective_action,
    sweep_escalations,
    verify_corrective_action,
)
from tests.factories import Tenant


class LifecycleTests(TestCase):
    def setUp(self):
        self.t = Tenant("Capa")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)

    def _raise(self, **kw):
        return raise_corrective_action(
            location=self.t.location, actor=self.manager,
            title=kw.pop("title", "Fix the walk-in seal"), **kw,
        )

    def test_raise_defaults_and_audits(self):
        capa = self._raise(kind=CorrectiveActionKind.FOOD_SAFETY, severity=Priority.HIGH)
        self.assertEqual(capa.state, CorrectiveActionState.OPEN)
        self.assertIsNotNone(capa.due_at)
        self.assertTrue(
            AuditEvent.objects.filter(target_type="CorrectiveAction", target_id=str(capa.pk), verb="capa.raised").exists()
        )

    def test_due_date_scales_with_severity(self):
        crit = self._raise(severity=Priority.CRITICAL)
        low = self._raise(title="Low thing", severity=Priority.LOW)
        self.assertLess(crit.due_at, low.due_at)

    def test_full_happy_path(self):
        capa = self._raise(severity=Priority.HIGH)
        start_corrective_action(capa, actor=self.staff)
        capa.refresh_from_db()
        self.assertEqual(capa.state, CorrectiveActionState.IN_PROGRESS)

        resolve_corrective_action(capa, root_cause="Gasket perished", notes="Replaced", actor=self.staff)
        capa.refresh_from_db()
        self.assertEqual(capa.state, CorrectiveActionState.RESOLVED)
        self.assertEqual(capa.resolved_by, self.staff)

        verify_corrective_action(capa, actor=self.manager)
        capa.refresh_from_db()
        self.assertEqual(capa.state, CorrectiveActionState.VERIFIED)
        self.assertEqual(capa.verified_by, self.manager)

    def test_resolve_requires_a_root_cause(self):
        capa = self._raise()
        with self.assertRaises(DomainError):
            resolve_corrective_action(capa, root_cause="  ", actor=self.manager)

    def test_verify_is_separation_of_duties(self):
        """The person who resolved it cannot also verify it."""
        capa = self._raise()
        resolve_corrective_action(capa, root_cause="cause", actor=self.manager)
        with self.assertRaises(DomainError):
            verify_corrective_action(capa, actor=self.manager)

    def test_verify_requires_manager(self):
        capa = self._raise()
        resolve_corrective_action(capa, root_cause="cause", actor=self.staff)
        with self.assertRaises(InsufficientTier):
            verify_corrective_action(capa, actor=self.staff)

    def test_cannot_verify_before_resolve(self):
        capa = self._raise()
        with self.assertRaises(DomainError):
            verify_corrective_action(capa, actor=self.manager)

    def test_cancel_requires_manager_and_reason(self):
        capa = self._raise()
        with self.assertRaises(InsufficientTier):
            cancel_corrective_action(capa, reason="nope", actor=self.staff)
        with self.assertRaises(DomainError):
            cancel_corrective_action(capa, reason="  ", actor=self.manager)
        cancel_corrective_action(capa, reason="Duplicate of #12", actor=self.manager)
        capa.refresh_from_db()
        self.assertEqual(capa.state, CorrectiveActionState.CANCELLED)

    def test_assign_notifies_the_assignee(self):
        capa = self._raise()
        assign_corrective_action(capa, self.staff, actor=self.manager)
        capa.refresh_from_db()
        self.assertEqual(capa.assigned_to, self.staff)
        self.assertTrue(
            Notification.objects.filter(recipient=self.staff, object_type="CorrectiveAction").exists()
        )

    def test_assignee_must_be_a_member(self):
        other = Tenant("CapaOther")
        outsider = other.member("out@x.com", CapabilityTier.MANAGER)
        capa = self._raise()
        with self.assertRaises(Exception):
            assign_corrective_action(capa, outsider, actor=self.manager)


class AutoRaiseTests(TestCase):
    def setUp(self):
        self.t = Tenant("AutoCapa")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_a_high_incident_auto_raises_a_capa(self):
        log_incident(
            shift=self.t.shift, actor=self.manager, summary="Sewage backup in prep",
            severity=Priority.HIGH,
        )
        capa = CorrectiveAction.objects.get(source=CorrectiveActionSource.INCIDENT)
        self.assertEqual(capa.severity, Priority.HIGH)
        self.assertIn("Sewage backup", capa.title)

    def test_a_low_incident_does_not_auto_raise(self):
        log_incident(
            shift=self.t.shift, actor=self.manager, summary="Minor note", severity=Priority.LOW
        )
        self.assertFalse(CorrectiveAction.objects.exists())

    def test_a_standard_miss_auto_raises(self):
        standard = ServiceStandard.objects.create(
            organization=self.t.org, location=self.t.location,
            name="Drinks in 7 min", threshold_seconds=420, station=self.t.bar,
        )
        record_timing_check(
            shift=self.t.shift, actor=self.manager, standard=standard, observed_seconds=900
        )
        capa = CorrectiveAction.objects.get(source=CorrectiveActionSource.STANDARD_MISS)
        self.assertEqual(capa.kind, CorrectiveActionKind.SERVICE)

    def test_one_open_capa_per_source(self):
        """A repeatedly-escalating source must not spawn duplicates."""
        incident = log_incident(
            shift=self.t.shift, actor=self.manager, summary="Fridge warm", severity=Priority.CRITICAL
        )
        again = raise_corrective_action(
            location=self.t.location, actor=self.manager, title="dup",
            source=CorrectiveActionSource.INCIDENT, source_obj=incident,
        )
        self.assertEqual(CorrectiveAction.objects.filter(source_type="Incident").count(), 1)
        self.assertEqual(again.source_id, str(incident.pk))

    def test_a_new_capa_can_be_raised_once_the_first_is_closed(self):
        incident = log_incident(
            shift=self.t.shift, actor=self.manager, summary="Fridge warm", severity=Priority.CRITICAL
        )
        first = CorrectiveAction.objects.get(source_type="Incident")
        resolve_corrective_action(first, root_cause="fixed", actor=self.manager)
        verify_corrective_action(first, actor=self.t.member("m2@x.com", CapabilityTier.MANAGER))
        # Source is closed; a fresh one is allowed.
        second = raise_corrective_action(
            location=self.t.location, actor=self.manager, title="recurrence",
            source=CorrectiveActionSource.INCIDENT, source_obj=incident,
        )
        self.assertNotEqual(first.pk, second.pk)


class EscalationTests(TestCase):
    def setUp(self):
        self.t = Tenant("CapaEsc")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_an_overdue_capa_escalates(self):
        EscalationRule.objects.create(
            organization=self.t.org, location=self.t.location, name="CAPA overdue",
            target=EscalationTarget.OVERDUE_CORRECTIVE_ACTION, minimum_severity=Priority.LOW,
            threshold_minutes=30,
        )
        capa = raise_corrective_action(
            location=self.t.location, actor=self.manager, title="Late fix", severity=Priority.HIGH,
        )
        CorrectiveAction.objects.filter(pk=capa.pk).update(due_at=timezone.now() - timedelta(hours=2))
        self.assertEqual(sweep_escalations(), 1)

    def test_a_not_yet_due_capa_does_not_escalate(self):
        EscalationRule.objects.create(
            organization=self.t.org, location=self.t.location, name="CAPA overdue",
            target=EscalationTarget.OVERDUE_CORRECTIVE_ACTION, minimum_severity=Priority.LOW,
            threshold_minutes=30,
        )
        raise_corrective_action(
            location=self.t.location, actor=self.manager, title="Plenty of time", severity=Priority.LOW,
        )
        self.assertEqual(sweep_escalations(), 0)


class DashboardTests(TestCase):
    def setUp(self):
        self.t = Tenant("CapaDash")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)

    def _login(self, who):
        self.assertTrue(self.client.login(username=who, password="floor-pass-9871"))

    def test_open_capa_shows_for_a_manager(self):
        raise_corrective_action(
            location=self.t.location, actor=self.manager, title="Reseal the walk-in",
        )
        self._login("mgr@x.com")
        response = self.client.get(f"/locations/{self.t.location.id}/")
        self.assertContains(response, "Corrective actions")
        self.assertContains(response, "Reseal the walk-in")

    def test_resolve_and_verify_over_http(self):
        capa = raise_corrective_action(
            location=self.t.location, actor=self.manager, title="Fix it",
        )
        self._login("staff@x.com")
        r1 = self.client.post(
            f"/corrective-actions/{capa.id}/resolve/",
            {"root_cause": "worn part", "notes": "swapped"},
        )
        self.assertEqual(r1.status_code, 302)
        capa.refresh_from_db()
        self.assertEqual(capa.state, CorrectiveActionState.RESOLVED)

        self._login("mgr@x.com")
        r2 = self.client.post(f"/corrective-actions/{capa.id}/verify/")
        self.assertEqual(r2.status_code, 302)
        capa.refresh_from_db()
        self.assertEqual(capa.state, CorrectiveActionState.VERIFIED)

    def test_staff_cannot_raise_from_the_dashboard(self):
        self._login("staff@x.com")
        response = self.client.post(
            f"/shifts/{self.t.shift.id}/corrective-actions/",
            {"kind": CorrectiveActionKind.GENERAL, "severity": Priority.MEDIUM, "title": "x"},
        )
        self.assertEqual(response.status_code, 403)


class ApiTests(TestCase):
    def setUp(self):
        self.t = Tenant("CapaApi")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def _token(self, *scopes):
        _, secret = issue_api_token(
            location=self.t.location, owner=self.owner, name="t",
            scopes=list(scopes), actor=self.owner,
        )
        return secret

    def test_list_requires_the_read_scope(self):
        raise_corrective_action(location=self.t.location, actor=self.manager, title="x")
        tasks_token = self._token(ApiScope.READ_TASKS)
        self.assertEqual(
            self.client.get("/api/v1/corrective-actions/", HTTP_AUTHORIZATION=f"Bearer {tasks_token}").status_code,
            403,
        )
        capa_token = self._token(ApiScope.READ_CORRECTIVE_ACTIONS)
        response = self.client.get(
            "/api/v1/corrective-actions/", HTTP_AUTHORIZATION=f"Bearer {capa_token}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 1)

    def test_create_and_resolve_via_api(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        created = self.client.post(
            "/api/v1/corrective-actions/",
            data={"location": self.t.location.id, "title": "Deep clean fryer",
                  "kind": CorrectiveActionKind.CLEANLINESS, "severity": Priority.MEDIUM},
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        capa_id = created.json()["id"]

        resolved = self.client.post(
            f"/api/v1/corrective-actions/{capa_id}/resolve/",
            data={"root_cause": "Grease buildup", "notes": "Scrubbed"},
            content_type="application/json",
        )
        self.assertEqual(resolved.status_code, 200)
        self.assertEqual(resolved.json()["state"], CorrectiveActionState.RESOLVED)

    def test_open_filter(self):
        c1 = raise_corrective_action(location=self.t.location, actor=self.manager, title="open one")
        c2 = raise_corrective_action(location=self.t.location, actor=self.manager, title="closed one")
        cancel_corrective_action(c2, reason="dupe", actor=self.manager)
        token = self._token(ApiScope.READ_CORRECTIVE_ACTIONS)
        response = self.client.get(
            "/api/v1/corrective-actions/?open=true", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        ids = [row["id"] for row in response.json()["results"]]
        self.assertIn(c1.id, ids)
        self.assertNotIn(c2.id, ids)


class TenantIsolationTests(TestCase):
    def test_capa_does_not_leak_across_tenants(self):
        a = Tenant("CapaA")
        b = Tenant("CapaB")
        a_mgr = a.member("a@x.com", CapabilityTier.MANAGER)
        b_owner = b.member("b@x.com", CapabilityTier.OWNER)
        raise_corrective_action(location=a.location, actor=a_mgr, title="A only")

        _, secret = issue_api_token(
            location=b.location, owner=b_owner, name="t",
            scopes=[ApiScope.READ_CORRECTIVE_ACTIONS], actor=b_owner,
        )
        response = self.client.get(
            "/api/v1/corrective-actions/", HTTP_AUTHORIZATION=f"Bearer {secret}"
        )
        self.assertEqual(response.json()["results"], [])

    def test_organization_is_derived_from_location(self):
        t = Tenant("CapaOrg")
        mgr = t.member("m@x.com", CapabilityTier.MANAGER)
        capa = raise_corrective_action(location=t.location, actor=mgr, title="x")
        self.assertEqual(capa.organization_id, t.org.id)
