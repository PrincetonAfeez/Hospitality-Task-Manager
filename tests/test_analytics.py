"""Compliance analytics & scorecards — module 2."""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from shifts.analytics import Window, location_scorecard, rollup
from shifts.enums import (
    ApiScope,
    CapabilityTier,
    EvidenceKind,
    EvidenceStatus,
    Priority,
    ShiftKind,
    TaskState,
)
from shifts.models import CorrectiveAction, EvidenceArtifact, Shift, TaskInstance
from shifts.services import (
    issue_api_token,
    materialize_shift_tasks,
    raise_corrective_action,
    resolve_corrective_action,
)
from tests.factories import Tenant


def _make_tasks(tenant, states):
    """Materialise `len(states)` tasks and force them into the given states.

    Each entry is (state, was_late).
    """
    for i in range(len(states)):
        tenant.item(f"Task {i}")
    materialize_shift_tasks(tenant.shift)
    tasks = list(tenant.shift.tasks.order_by("id"))
    for task, (state, late) in zip(tasks, states):
        TaskInstance.objects.filter(pk=task.pk).update(state=state, was_late=late)
    return tasks


class EmptyScorecardTests(TestCase):
    def test_a_location_with_no_activity_reports_no_data_not_zero(self):
        t = Tenant("Empty")
        card = location_scorecard(t.location)
        self.assertEqual(card["tasks"]["total"], 0)
        self.assertIsNone(card["tasks"]["completion_rate"])
        self.assertIsNone(card["evidence"]["pass_rate"])
        self.assertIsNone(card["compliance_score"], "no data must not read as a perfect score")


class TaskMetricsTests(TestCase):
    def setUp(self):
        self.t = Tenant("Tasks")

    def test_completion_and_on_time_rates(self):
        _make_tasks(
            self.t,
            [
                (TaskState.COMPLETED, False),
                (TaskState.COMPLETED, True),   # late
                (TaskState.VERIFIED, False),
                (TaskState.SKIPPED, False),
                (TaskState.OVERDUE, False),
            ],
        )
        card = location_scorecard(self.t.location)
        tasks = card["tasks"]
        self.assertEqual(tasks["total"], 5)
        self.assertEqual(tasks["done"], 4)  # completed+verified+skipped
        self.assertEqual(tasks["overdue"], 1)
        self.assertEqual(tasks["completion_rate"], 0.8)
        # on time = (completed+verified - late) / (completed+verified) = (3-1)/3
        self.assertAlmostEqual(tasks["on_time_rate"], round(2 / 3, 4))

    def test_tasks_outside_the_window_are_excluded(self):
        # Activity today...
        _make_tasks(self.t, [(TaskState.COMPLETED, False)])
        # ...and a shift from 60 days ago with its own tasks.
        old_start = timezone.now() - timedelta(days=60)
        old_shift = Shift.objects.create(
            organization=self.t.org, location=self.t.location,
            business_date=(timezone.now() - timedelta(days=60)).date(),
            kind=ShiftKind.CLOSING, utc_start=old_start, utc_end=old_start + timedelta(hours=4),
        )
        self.t.item("Old task")
        materialize_shift_tasks(old_shift)

        card = location_scorecard(self.t.location, window=Window.trailing(days=7))
        self.assertEqual(card["tasks"]["total"], 1, "a 60-day-old shift leaked into a 7-day window")


class EvidenceMetricsTests(TestCase):
    def test_evidence_pass_rate(self):
        t = Tenant("Ev")
        task = _make_tasks(t, [(TaskState.COMPLETED, False)])[0]
        EvidenceArtifact.objects.create(
            organization=t.org, location=t.location, task=task,
            kind=EvidenceKind.TEMPERATURE, status=EvidenceStatus.VALIDATED, numeric_value=38,
        )
        EvidenceArtifact.objects.create(
            organization=t.org, location=t.location, task=task,
            kind=EvidenceKind.PHOTO, status=EvidenceStatus.FAILED, failure_reason="blurry",
        )
        card = location_scorecard(t.location)
        self.assertEqual(card["evidence"]["total"], 2)
        self.assertEqual(card["evidence"]["validated"], 1)
        self.assertEqual(card["evidence"]["pass_rate"], 0.5)


class CapaMetricsTests(TestCase):
    def setUp(self):
        self.t = Tenant("Capa")
        self.mgr = self.t.member("m@x.com", CapabilityTier.MANAGER)

    def test_open_overdue_and_resolution_time(self):
        overdue = raise_corrective_action(
            location=self.t.location, actor=self.mgr, title="late", severity=Priority.HIGH
        )
        CorrectiveAction.objects.filter(pk=overdue.pk).update(
            due_at=timezone.now() - timedelta(hours=1)
        )
        resolved = raise_corrective_action(
            location=self.t.location, actor=self.mgr, title="fixed fast"
        )
        CorrectiveAction.objects.filter(pk=resolved.pk).update(
            created_at=timezone.now() - timedelta(hours=3)
        )
        resolve_corrective_action(resolved, root_cause="done", actor=self.mgr)

        card = location_scorecard(self.t.location)
        capa = card["corrective_actions"]
        self.assertEqual(capa["raised"], 2)
        self.assertEqual(capa["open"], 2)  # overdue one + the resolved-but-not-verified one
        self.assertEqual(capa["overdue"], 1)
        self.assertAlmostEqual(capa["avg_resolution_hours"], 3.0, delta=0.2)


class ComplianceScoreTests(TestCase):
    def test_overdue_capa_penalises_the_score(self):
        t = Tenant("Score")
        mgr = t.member("m@x.com", CapabilityTier.MANAGER)
        # Perfect task execution -> base 100.
        _make_tasks(t, [(TaskState.COMPLETED, False), (TaskState.VERIFIED, False)])
        clean = location_scorecard(t.location)
        self.assertEqual(clean["compliance_score"], 100.0)

        for i in range(2):
            capa = raise_corrective_action(location=t.location, actor=mgr, title=f"late {i}")
            CorrectiveAction.objects.filter(pk=capa.pk).update(
                due_at=timezone.now() - timedelta(hours=1)
            )
        penalised = location_scorecard(t.location)
        self.assertEqual(penalised["compliance_score"], 90.0)  # 100 - 2*5


class RollupTests(TestCase):
    def test_rollup_orders_worst_compliance_first(self):
        good = Tenant("Good")
        bad = Tenant("Bad")
        bad_mgr = bad.member("b@x.com", CapabilityTier.MANAGER)
        _make_tasks(good, [(TaskState.COMPLETED, False)])
        _make_tasks(bad, [(TaskState.OVERDUE, False)])  # 0% completion
        capa = raise_corrective_action(location=bad.location, actor=bad_mgr, title="x")
        CorrectiveAction.objects.filter(pk=capa.pk).update(due_at=timezone.now() - timedelta(hours=1))

        cards = rollup([good.location, bad.location])
        self.assertEqual(cards[0]["location_name"], bad.location.name)
        self.assertEqual(cards[-1]["location_name"], good.location.name)


class ApiTests(TestCase):
    def setUp(self):
        self.t = Tenant("Api")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        _make_tasks(self.t, [(TaskState.COMPLETED, False)])

    def _token(self, *scopes):
        _, secret = issue_api_token(
            location=self.t.location, owner=self.owner, name="t",
            scopes=list(scopes), actor=self.owner,
        )
        return secret

    def test_scorecard_requires_analytics_scope(self):
        wrong = self._token(ApiScope.READ_TASKS)
        self.assertEqual(
            self.client.get(
                f"/api/v1/analytics/{self.t.location.id}/", HTTP_AUTHORIZATION=f"Bearer {wrong}"
            ).status_code,
            403,
        )
        right = self._token(ApiScope.READ_ANALYTICS)
        response = self.client.get(
            f"/api/v1/analytics/{self.t.location.id}/", HTTP_AUTHORIZATION=f"Bearer {right}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["tasks"]["total"], 1)

    def test_rollup_lists_accessible_locations(self):
        token = self._token(ApiScope.READ_ANALYTICS)
        response = self.client.get("/api/v1/analytics/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1)

    def test_bad_window_params_are_400(self):
        token = self._token(ApiScope.READ_ANALYTICS)
        self.assertEqual(
            self.client.get("/api/v1/analytics/?days=abc", HTTP_AUTHORIZATION=f"Bearer {token}").status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/v1/analytics/?since=garbage", HTTP_AUTHORIZATION=f"Bearer {token}").status_code,
            400,
        )

    def test_tenant_isolation(self):
        other = Tenant("Other")
        other_owner = other.member("o@x.com", CapabilityTier.OWNER)
        _, secret = issue_api_token(
            location=other.location, owner=other_owner, name="t",
            scopes=[ApiScope.READ_ANALYTICS], actor=other_owner,
        )
        # The rollup shows only the caller's locations.
        rollup_resp = self.client.get("/api/v1/analytics/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        names = [c["location_name"] for c in rollup_resp.json()["results"]]
        self.assertNotIn(self.t.location.name, names)
        # And a direct fetch of another tenant's location is 404.
        self.assertEqual(
            self.client.get(
                f"/api/v1/analytics/{self.t.location.id}/", HTTP_AUTHORIZATION=f"Bearer {secret}"
            ).status_code,
            404,
        )


class WebPageTests(TestCase):
    def setUp(self):
        self.t = Tenant("Web")
        self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.member("staff@x.com", CapabilityTier.STAFF)
        _make_tasks(self.t, [(TaskState.COMPLETED, False)])

    def test_scorecard_page_renders_for_a_manager(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/scorecard/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Compliance scorecard")
        self.assertContains(response, "Compliance score")

    def test_staff_cannot_view_the_scorecard(self):
        self.assertTrue(self.client.login(username="staff@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/scorecard/")
        self.assertEqual(response.status_code, 403)

    def test_another_tenants_scorecard_is_404(self):
        other = Tenant("WebOther")
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{other.location.id}/scorecard/")
        self.assertEqual(response.status_code, 404)
