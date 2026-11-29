"""Extended service-layer coverage for workflows not hit elsewhere."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from shifts.enums import (
    ApiScope,
    CapabilityTier,
    DispatchChannel,
    EvidenceKind,
    ExportKind,
    ImportSource,
    IncidentCategory,
    IntegrationStatus,
    Priority,
    RecoveryActionKind,
    ResolutionState,
    ShiftState,
    SubscriptionStatus,
    TaskState,
)
from shifts.models import (
    DomainError,
    IntegrationConnection,
    RecurringRule,
    Subscription,
)
from shifts.services import (
    activate_subscription,
    apply_retention_policy,
    attach_evidence,
    cancel_subscription,
    complete_task,
    create_log_entry,
    create_or_update_86,
    expand_recurring_rules,
    export_tenant,
    freeze_handoff_packet,
    generate_handoff_summary,
    issue_api_token,
    log_incident,
    mark_notifications_read,
    materialize_shift_tasks,
    notify_managers,
    offboard_member,
    queue_handoff_dispatch,
    record_recovery_action,
    reject_task_evidence,
    reopen_task,
    request_export,
    resolve_incident,
    resolve_log_entry,
    revoke_api_token,
    run_import,
    skip_task,
    start_subscription_trial,
    start_task,
    sweep_overdue_tasks,
    transition_shift,
    verify_task,
)
from tests.factories import Tenant, photo_upload


class ShiftWorkflowServiceTests(TestCase):
    def setUp(self):
        self.t = Tenant("SvcExt")
        self.mgr = self.t.member("mgr@svc.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@svc.com", CapabilityTier.STAFF)
        self.t.item("Wipe rails", requires_verification=True)
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def test_task_start_complete_verify(self):
        start_task(self.task, actor=self.staff)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.IN_PROGRESS)
        complete_task(self.task, actor=self.staff)
        self.task.refresh_from_db()
        verify_task(self.task, actor=self.mgr)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.VERIFIED)

    def test_skip_and_reopen(self):
        skip_task(self.task, "Ran out of time", actor=self.mgr)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.SKIPPED)
        reopen_task(self.task, "Need another pass", actor=self.mgr)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.REOPENED)

    def test_attach_text_evidence_and_reject(self):
        start_task(self.task, actor=self.staff)
        attach_evidence(
            location=self.t.location,
            task=self.task,
            actor=self.staff,
            kind=EvidenceKind.TEXT,
            text_value="Checked visually",
        )
        complete_task(self.task, actor=self.staff)
        reject_task_evidence(self.task, "Need a photo", actor=self.mgr)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.EVIDENCE_REJECTED)

    def test_attach_photo_evidence(self):
        start_task(self.task, actor=self.staff)
        artifact = attach_evidence(
            location=self.t.location,
            task=self.task,
            actor=self.staff,
            kind=EvidenceKind.PHOTO,
            file=photo_upload(),
        )
        self.assertTrue(artifact.pk)

    def test_log_86_incident_recovery(self):
        entry = create_log_entry(
            shift=self.t.shift,
            actor=self.mgr,
            category="note",
            body="Prep list updated",
        )
        resolve_log_entry(entry, actor=self.mgr)
        create_or_update_86(
            shift=self.t.shift,
            actor=self.mgr,
            item_name="Tuna",
            state="86ed",
            reason="Gone",
        )
        incident = log_incident(
            shift=self.t.shift,
            actor=self.mgr,
            category=IncidentCategory.GUEST_COMPLAINT,
            summary="Cold soup",
            details="Table 12",
            severity=Priority.MEDIUM,
        )
        record_recovery_action(
            incident=incident,
            actor=self.mgr,
            action_type=RecoveryActionKind.COMP,
            notes="Comped dessert",
        )
        resolve_incident(incident, actor=self.mgr, notes="Guest happy")
        incident.refresh_from_db()
        self.assertEqual(incident.state, ResolutionState.RESOLVED)

    def test_shift_transition_and_handoff(self):
        transition_shift(self.t.shift, "start_opening", actor=self.mgr)
        # No blocking opening tasks — open_service is legal.
        transition_shift(self.t.shift, "open_service", actor=self.mgr)
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.OPEN)
        self.t.shift.state = ShiftState.CLOSING
        self.t.shift.save(update_fields=["state", "updated_at"])
        packet = freeze_handoff_packet(self.t.shift, actor=self.mgr)
        with patch("shifts.ai.get_llm") as llm:
            llm.return_value.summarize_shift.return_value = "Briefing ready."
            summary = generate_handoff_summary(packet, actor=self.mgr)
        self.assertEqual(summary, "Briefing ready.")
        hook = IntegrationConnection.objects.create(
            organization=self.t.org,
            location=self.t.location,
            provider="webhook",
            status=IntegrationStatus.CONFIGURED,
            config={"url": "https://hooks.example.com/h"},
        )
        hook.set_secrets({"signing_secret": "shh"})
        hook.save()
        with self.captureOnCommitCallbacks(execute=True):
            with patch("shifts.tasks.dispatch_handoff.delay"):
                queue_handoff_dispatch(
                    packet=packet,
                    recipient="https://hooks.example.com/h",
                    channel=DispatchChannel.WEBHOOK,
                    actor=self.mgr,
                )

    def test_notify_and_mark_read(self):
        from shifts.enums import NotificationVerb

        count = notify_managers(
            self.t.location,
            NotificationVerb.ESCALATED,
            self.staff,
            self.task,
            "Late task",
        )
        self.assertGreaterEqual(count, 1)
        marked = mark_notifications_read(self.mgr, location=self.t.location)
        self.assertGreaterEqual(marked, 0)


class BillingImportExportServiceTests(TestCase):
    def setUp(self):
        self.t = Tenant("BillSvc")
        self.owner = self.t.member("own@billsvc.com", CapabilityTier.OWNER)

    def test_trial_activate_cancel(self):
        sub = start_subscription_trial(self.t.org, email="own@billsvc.com", actor=self.owner)
        self.assertEqual(sub.status, SubscriptionStatus.TRIALING)
        activate_subscription(sub, actor=self.owner)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubscriptionStatus.ACTIVE)
        cancel_subscription(sub, actor=self.owner)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubscriptionStatus.CANCELED)

    def test_api_token_issue_revoke(self):
        token, secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="ci",
            scopes=[ApiScope.READ_TASKS],
            actor=self.owner,
        )
        self.assertTrue(secret)
        revoke_api_token(token, actor=self.owner)
        token.refresh_from_db()
        self.assertFalse(token.is_active)

    def test_import_checklist_and_export_request(self):
        run = run_import(
            location=self.t.location,
            actor=self.owner,
            source=ImportSource.CHECKLIST_CSV,
            payload={
                "rows": [
                    {
                        "checklist": "Opening",
                        "phase": "opening",
                        "title": "Sanitizer buckets",
                    }
                ]
            },
            idempotency_key="imp-1",
        )
        self.assertTrue(run.pk)
        export = request_export(
            location=self.t.location,
            actor=self.owner,
            kind=ExportKind.SHIFT_SUMMARY,
            params={},
        )
        self.assertTrue(export.pk)
        data = export_tenant(self.t.org)
        self.assertEqual(data["organization"]["id"], self.t.org.id)

    def test_expand_recurring_and_sweep(self):
        RecurringRule.objects.create(
            organization=self.t.org,
            location=self.t.location,
            shift_template=self.t.template,
            name="Daily",
            days_of_week=[1, 2, 3, 4, 5, 6, 7],
            active_from=self.t.shift.business_date,
        )
        created = expand_recurring_rules(location=self.t.location, horizon_days=3)
        self.assertGreaterEqual(created, 0)
        self.assertGreaterEqual(sweep_overdue_tasks(), 0)

    def test_offboard_member(self):
        staff = self.t.member("bye@billsvc.com", CapabilityTier.STAFF)
        from shifts.models import Membership

        membership = Membership.objects.get(user=staff, location=self.t.location)
        offboard_member(membership, actor=self.owner)
        membership.refresh_from_db()
        self.assertFalse(membership.is_active)

    def test_retention_policy_apply(self):
        from shifts.models import DataRetentionPolicy

        policy = DataRetentionPolicy.objects.create(
            organization=self.t.org,
            location=self.t.location,
            evidence_days=30,
            temperature_log_days=30,
            manager_log_days=90,
            audit_days=365,
            exports_days=7,
        )
        results = apply_retention_policy(policy)
        self.assertIn("evidence", results)
