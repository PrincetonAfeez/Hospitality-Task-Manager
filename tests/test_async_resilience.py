"""Async enqueue must not couple the web request to broker availability.

A launch/export/dispatch that happens while the broker is briefly down should
complete the request (leaving the row PENDING), and a reconcile sweep should
later run the stranded work.
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from shifts.enums import (
    CapabilityTier,
    ExportKind,
    RolloutScope,
    RolloutState,
    RunState,
)
from shifts.models import ExportRun, TemplateRollout
from shifts.tasks import reconcile_pending_jobs
from tests.factories import Tenant
from tests.test_rollout_governance import Chain


class BrokerOutageTests(TestCase):
    def setUp(self):
        self.t = Tenant("Broker")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        from shifts.services import materialize_shift_tasks

        materialize_shift_tasks(self.t.shift)

    def test_export_request_survives_a_broker_outage(self):
        """apply_async raising (broker down) must not fail the request; the run
        is left PENDING for the sweep."""
        from shifts.services import request_export

        with patch("shifts.tasks.build_export.apply_async", side_effect=OSError("broker down")):
            with self.captureOnCommitCallbacks(execute=True):
                run = request_export(
                    location=self.t.location, actor=self.manager, kind=ExportKind.AUDIT_TRAIL
                )
        run.refresh_from_db()
        self.assertEqual(run.status, RunState.PENDING, "a broker outage should not fail the request")

    def test_the_enqueue_error_is_swallowed_not_raised(self):
        from shifts.services import request_export

        # No exception should escape even though the enqueue fails.
        with patch("shifts.tasks.build_export.apply_async", side_effect=OSError("broker down")):
            with self.captureOnCommitCallbacks(execute=True):
                request_export(
                    location=self.t.location, actor=self.manager, kind=ExportKind.AUDIT_TRAIL
                )
        self.assertEqual(ExportRun.objects.filter(status=RunState.PENDING).count(), 1)


class ReconcileTests(TestCase):
    def setUp(self):
        self.t = Tenant("Reconcile")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        from shifts.services import materialize_shift_tasks

        materialize_shift_tasks(self.t.shift)

    def test_reconcile_completes_a_stranded_export(self):
        run = ExportRun.objects.create(
            organization=self.t.org, location=self.t.location,
            kind=ExportKind.AUDIT_TRAIL, params={}, status=RunState.PENDING, created_by=self.manager,
        )
        # Age it past the grace period.
        ExportRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(minutes=5))
        result = reconcile_pending_jobs()
        run.refresh_from_db()
        self.assertEqual(result["exports"], 1)
        self.assertEqual(run.status, RunState.SUCCEEDED)

    def test_reconcile_leaves_fresh_pending_rows_alone(self):
        # A row that is only seconds old is probably about to be picked up.
        ExportRun.objects.create(
            organization=self.t.org, location=self.t.location,
            kind=ExportKind.AUDIT_TRAIL, params={}, status=RunState.PENDING, created_by=self.manager,
        )
        self.assertEqual(reconcile_pending_jobs()["exports"], 0)

    def test_reconcile_completes_a_stranded_rollout(self):
        c = Chain("Recon")
        owner = c.owner()
        # Create a rollout without executing (simulate the enqueue never firing).
        with patch("shifts.services.enqueue_on_commit"):
            from shifts.services import request_template_rollout

            rollout = request_template_rollout(
                actor=owner, source_version=c.v1, scope=RolloutScope.ORGANIZATION
            )
        self.assertEqual(rollout.state, RolloutState.PENDING)
        TemplateRollout.objects.filter(pk=rollout.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )
        result = reconcile_pending_jobs()
        rollout.refresh_from_db()
        self.assertEqual(result["rollouts"], 1)
        self.assertEqual(rollout.state, RolloutState.COMPLETED)
        self.assertEqual(rollout.applied, 3)
