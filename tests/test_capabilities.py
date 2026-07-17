"""Coverage for the capability services and scheduled jobs.

These were built in the remediation pass and shipped almost entirely untested:
shifts/tasks.py sat at 0% and shifts/services.py at 55%. Everything here
exercises a real workflow end to end rather than asserting on internals.
"""
from __future__ import annotations

import csv
import io
from datetime import timedelta

from django.core import mail
from django.test import TestCase
from django.utils import timezone

from shifts.enums import (
    ApiScope,
    AvailabilityState,
    CapabilityTier,
    DispatchChannel,
    EscalationTarget,
    ExportKind,
    ImportSource,
    IntegrationStatus,
    OutboxState,
    Priority,
    RecoveryActionKind,
    ResolutionState,
    RunState,
    ShiftState,
    TaskState,
)
from shifts.models import (
    DataRetentionPolicy,
    DomainError,
    EscalationOccurrence,
    EscalationRule,
    HandoffDispatch,
    ImportRun,
    Incident,
    IntegrationConnection,
    Membership,
    Notification,
    OutboxEvent,
    RecurringRule,
    ServiceStandard,
    Shift,
    StandardMiss,
)
from shifts.policies import InsufficientTier
from shifts.services import (
    expand_recurring_rules,
    freeze_handoff_packet,
    issue_api_token,
    log_incident,
    materialize_shift_tasks,
    queue_handoff_dispatch,
    record_recovery_action,
    record_support_action,
    record_timing_check,
    resolve_incident,
    revoke_api_token,
    run_export,
    run_import,
    sweep_escalations,
)
from tests.factories import Tenant


class RecurringRuleTests(TestCase):
    def setUp(self):
        self.t = Tenant("Recur")
        self.today = self.t.shift.business_date

    def test_rule_creates_shifts_across_the_horizon(self):
        RecurringRule.objects.create(
            organization=self.t.org, location=self.t.location,
            shift_template=self.t.template, name="Daily",
            days_of_week=[1, 2, 3, 4, 5, 6, 7], active_from=self.today,
        )
        self.t.item("Ice")
        created = expand_recurring_rules(location=self.t.location, horizon_days=6)
        # Today's shift already exists from the factory.
        self.assertEqual(created, 6)
        self.assertEqual(Shift.objects.filter(location=self.t.location).count(), 7)

    def test_expansion_is_idempotent(self):
        RecurringRule.objects.create(
            organization=self.t.org, location=self.t.location,
            shift_template=self.t.template, name="Daily",
            days_of_week=[1, 2, 3, 4, 5, 6, 7], active_from=self.today,
        )
        expand_recurring_rules(location=self.t.location, horizon_days=3)
        before = Shift.objects.count()
        self.assertEqual(expand_recurring_rules(location=self.t.location, horizon_days=3), 0)
        self.assertEqual(Shift.objects.count(), before)

    def test_rule_respects_its_active_window_and_weekdays(self):
        rule = RecurringRule.objects.create(
            organization=self.t.org, location=self.t.location,
            shift_template=self.t.template, name="Weekends",
            days_of_week=[6, 7], active_from=self.today,
            active_until=self.today + timedelta(days=2),
        )
        self.assertFalse(rule.covers(self.today + timedelta(days=30)))
        for offset in range(3):
            day = self.today + timedelta(days=offset)
            self.assertEqual(rule.covers(day), day.isoweekday() in (6, 7))

    def test_rule_rejects_a_bad_weekday_list(self):
        from django.core.exceptions import ValidationError

        rule = RecurringRule(
            organization=self.t.org, location=self.t.location,
            shift_template=self.t.template, name="Bad",
            days_of_week=[0, 9], active_from=self.today,
        )
        with self.assertRaises(ValidationError):
            rule.clean()

    def test_overnight_template_produces_a_positive_window(self):
        self.t.template.starts_at_local = "20:00"
        self.t.template.ends_at_local = "02:00"
        self.t.template.ends_next_day = True
        self.t.template.save()
        start, end = self.t.template.window_for(self.today)
        self.assertEqual(end - start, timedelta(hours=6))


class EscalationTests(TestCase):
    def setUp(self):
        self.t = Tenant("Escalate")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Critical task", priority=Priority.CRITICAL, due_offset_minutes=-600)
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()
        self.task.state = TaskState.OVERDUE
        self.task.save()

    def _rule(self, **kwargs):
        defaults = dict(
            organization=self.t.org, location=self.t.location, name="Overdue",
            target=EscalationTarget.OVERDUE_TASK, minimum_severity=Priority.HIGH,
            threshold_minutes=15,
        )
        defaults.update(kwargs)
        return EscalationRule.objects.create(**defaults)

    def test_overdue_task_escalates_once(self):
        self._rule()
        self.assertEqual(sweep_escalations(), 1)
        self.assertEqual(EscalationOccurrence.objects.count(), 1)
        self.assertTrue(Notification.objects.filter(recipient=self.manager).exists())

    def test_sweep_is_idempotent_across_runs(self):
        self._rule()
        sweep_escalations()
        self.assertEqual(sweep_escalations(), 0)
        self.assertEqual(EscalationOccurrence.objects.count(), 1)

    def test_quiet_hours_suppress_the_sweep(self):
        now = timezone.now()
        local = now.astimezone(self.t.shift.tz)
        # A window that certainly contains "now" in the venue's wall clock.
        self._rule(quiet_hours={"start": "00:00", "end": "23:59"})
        self.assertEqual(sweep_escalations(now=now), 0)
        self.assertEqual(EscalationOccurrence.objects.count(), 0)
        self.assertTrue(local.hour >= 0)

    def test_quiet_hours_wrapping_midnight(self):
        rule = self._rule(quiet_hours={"start": "23:00", "end": "07:00"})
        tz = self.t.shift.tz
        at_2am = timezone.now().astimezone(tz).replace(hour=2, minute=0)
        at_noon = timezone.now().astimezone(tz).replace(hour=12, minute=0)
        self.assertTrue(rule.in_quiet_hours(at_2am))
        self.assertFalse(rule.in_quiet_hours(at_noon))

    def test_below_minimum_severity_is_ignored(self):
        self.task.priority = Priority.LOW
        self.task.save()
        self._rule(minimum_severity=Priority.CRITICAL)
        self.assertEqual(sweep_escalations(), 0)

    def test_open_incident_escalates(self):
        self._rule(target=EscalationTarget.OPEN_INCIDENT, name="Incidents")
        log_incident(
            shift=self.t.shift, actor=self.manager, summary="Fryer down", severity=Priority.CRITICAL
        )
        Incident.objects.update(created_at=timezone.now() - timedelta(hours=2))
        self.assertEqual(sweep_escalations(), 1)

    def test_tasks_on_a_dead_shift_do_not_escalate(self):
        self._rule()
        self.t.shift.state = ShiftState.CANCELLED
        self.t.shift.save()
        self.assertEqual(sweep_escalations(), 0)


class TimingCheckTests(TestCase):
    def setUp(self):
        self.t = Tenant("Timing")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.standard = ServiceStandard.objects.create(
            organization=self.t.org, location=self.t.location,
            name="First drinks in 7 min", threshold_seconds=420, station=self.t.bar,
        )

    def test_within_threshold_is_not_a_miss(self):
        check = record_timing_check(
            shift=self.t.shift, actor=self.manager, standard=self.standard, observed_seconds=300
        )
        self.assertFalse(check.missed)
        self.assertEqual(StandardMiss.objects.count(), 0)

    def test_breach_records_a_miss_and_notifies(self):
        check = record_timing_check(
            shift=self.t.shift, actor=self.manager, standard=self.standard,
            observed_seconds=600, note="Bar backed up",
        )
        self.assertTrue(check.missed)
        miss = StandardMiss.objects.get()
        self.assertEqual(miss.over_by_seconds, 180)
        self.assertTrue(Notification.objects.filter(recipient=self.manager).exists())

    def test_expectation_is_pinned_from_the_standard(self):
        check = record_timing_check(
            shift=self.t.shift, actor=self.manager, standard=self.standard, observed_seconds=100
        )
        self.assertEqual(check.expected_seconds, 420)
        self.standard.threshold_seconds = 60
        self.standard.save()
        check.refresh_from_db()
        self.assertEqual(check.expected_seconds, 420, "a later edit rewrote history")


class ExportTests(TestCase):
    def setUp(self):
        self.t = Tenant("Export")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)

    def test_audit_export_produces_readable_csv(self):
        run = run_export(location=self.t.location, actor=self.manager, kind=ExportKind.AUDIT_TRAIL)
        self.assertEqual(run.status, RunState.SUCCEEDED)
        self.assertGreater(run.row_count, 0)
        run.artifact.open("r")
        rows = list(csv.reader(io.StringIO(run.artifact.read())))
        run.artifact.close()
        self.assertEqual(rows[0], ["created_at", "verb", "actor", "target_type", "target_id", "meta"])
        self.assertEqual(len(rows) - 1, run.row_count)

    def test_incident_export_contains_the_incident(self):
        log_incident(shift=self.t.shift, actor=self.manager, summary="Broken tap")
        run = run_export(
            location=self.t.location, actor=self.manager, kind=ExportKind.INCIDENT_REPORT
        )
        run.artifact.open("r")
        content = run.artifact.read()
        run.artifact.close()
        self.assertIn("Broken tap", content)

    def test_staff_cannot_export(self):
        with self.assertRaises(InsufficientTier):
            run_export(location=self.t.location, actor=self.staff, kind=ExportKind.AUDIT_TRAIL)

    def test_unknown_kind_is_refused(self):
        with self.assertRaises(DomainError):
            run_export(location=self.t.location, actor=self.manager, kind="nonsense")

    def test_export_expiry_follows_the_retention_policy(self):
        DataRetentionPolicy.objects.create(
            organization=self.t.org, location=self.t.location, exports_days=7
        )
        run = run_export(location=self.t.location, actor=self.manager, kind=ExportKind.SHIFT_SUMMARY)
        self.assertLess(run.expires_at, timezone.now() + timedelta(days=8))


class ImportTests(TestCase):
    def setUp(self):
        self.t = Tenant("Import")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_roster_import_creates_memberships(self):
        run = run_import(
            location=self.t.location, actor=self.manager, source=ImportSource.STAFF_ROSTER,
            idempotency_key="roster-1",
            payload={"rows": [
                {"username": "newhire@x.com", "email": "newhire@x.com", "tier": CapabilityTier.STAFF},
                {"username": "sous@x.com", "tier": CapabilityTier.MANAGER, "title": "Sous"},
            ]},
        )
        self.assertEqual(run.status, RunState.SUCCEEDED)
        self.assertEqual(run.rows_applied, 2)
        self.assertEqual(Membership.objects.filter(location=self.t.location).count(), 3)

    def test_import_is_idempotent_by_key(self):
        payload = {"rows": [{"username": "a@x.com"}]}
        first = run_import(
            location=self.t.location, actor=self.manager, source=ImportSource.STAFF_ROSTER,
            idempotency_key="same", payload=payload,
        )
        second = run_import(
            location=self.t.location, actor=self.manager, source=ImportSource.STAFF_ROSTER,
            idempotency_key="same", payload=payload,
        )
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(ImportRun.objects.count(), 1)

    def test_a_bad_row_is_reported_not_swallowed(self):
        run = run_import(
            location=self.t.location, actor=self.manager, source=ImportSource.STAFF_ROSTER,
            idempotency_key="bad-1",
            payload={"rows": [{"username": "ok@x.com"}, {"no_username": True}]},
        )
        self.assertEqual(run.status, RunState.FAILED)
        self.assertEqual(run.rows_applied, 1)
        self.assertEqual(len(run.errors), 1)

    def test_checklist_import_creates_template_items(self):
        from shifts.models import TemplateItem

        run = run_import(
            location=self.t.location, actor=self.manager, source=ImportSource.CHECKLIST_CSV,
            idempotency_key="cl-1",
            payload={"rows": [{
                "checklist": "Opening", "phase": "opening", "title": "Ice wells",
                "blocks_phase_exit": True, "due_offset_minutes": 15,
            }]},
        )
        self.assertEqual(run.status, RunState.SUCCEEDED)
        self.assertTrue(TemplateItem.objects.filter(title="Ice wells").exists())

    def test_unknown_source_is_refused(self):
        with self.assertRaises(DomainError):
            run_import(
                location=self.t.location, actor=self.manager, source="telepathy",
                idempotency_key="x", payload={},
            )


class HandoffDispatchTests(TestCase):
    def setUp(self):
        self.t = Tenant("Dispatch")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save()
        self.packet = freeze_handoff_packet(self.t.shift, actor=self.manager)

    def _queue(self, packet=None, recipient="incoming@x.com"):
        # The task is enqueued via transaction.on_commit, which deliberately
        # never fires inside TestCase's wrapping transaction -- that is the
        # point: a rolled-back dispatch must not reach the broker.
        with self.captureOnCommitCallbacks(execute=True):
            dispatch = queue_handoff_dispatch(
                packet=packet or self.packet, recipient=recipient,
                channel=DispatchChannel.EMAIL, actor=self.manager,
            )
        dispatch.refresh_from_db()
        return dispatch

    def test_queueing_sends_the_email(self):
        dispatch = self._queue()
        self.assertEqual(dispatch.status, RunState.SUCCEEDED)
        self.assertIsNotNone(dispatch.dispatched_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Shift handoff", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["incoming@x.com"])

    def test_queueing_twice_is_idempotent(self):
        self._queue()
        self._queue()
        self.assertEqual(HandoffDispatch.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_rolled_back_dispatch_never_reaches_the_broker(self):
        queue_handoff_dispatch(
            packet=self.packet, recipient="x@x.com",
            channel=DispatchChannel.EMAIL, actor=self.manager,
        )
        self.assertEqual(mail.outbox, [])

    def test_email_body_carries_the_operational_content(self):
        log_incident(shift=self.t.shift, actor=self.manager, summary="Walk-in warm")
        packet = freeze_handoff_packet(self.t.shift, actor=self.manager)
        self._queue(packet=packet, recipient="x@x.com")
        self.assertIn("Walk-in warm", mail.outbox[-1].body)


class OutboxDrainTests(TestCase):
    def setUp(self):
        self.t = Tenant("Drain")
        OutboxEvent.objects.all().delete()

    def _accepting_subscriber(self):
        """Stand in for a receiver that 200s. The transport really does POST now."""
        from unittest.mock import patch

        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return patch("shifts.services.urllib.request.urlopen", lambda req, timeout=None: _Resp())

    def test_pending_events_are_published(self):
        from shifts.enums import IntegrationStatus
        from shifts.models import IntegrationConnection
        from shifts.services import drain_outbox

        IntegrationConnection.objects.create(
            organization=self.t.org, location=self.t.location, provider="webhook",
            status=IntegrationStatus.CONNECTED, config={"url": "https://example.com/h"},
        )
        OutboxEvent.objects.create(organization=self.t.org, event_type="TaskCompleted", payload={})
        with self._accepting_subscriber():
            result = drain_outbox()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(OutboxEvent.objects.get().state, OutboxState.SENT)

    def test_an_event_with_no_subscriber_is_not_called_sent(self):
        from shifts.services import drain_outbox

        OutboxEvent.objects.create(organization=self.t.org, event_type="TaskCompleted", payload={})
        result = drain_outbox()
        self.assertEqual(result["sent"], 0)
        self.assertEqual(OutboxEvent.objects.get().state, OutboxState.NO_SUBSCRIBER)

    def test_a_failing_publisher_backs_off_and_retries(self):
        from unittest.mock import patch

        from shifts.services import drain_outbox

        OutboxEvent.objects.create(organization=self.t.org, event_type="X", payload={})
        with patch("shifts.services.publish_outbox_event", side_effect=RuntimeError("down")):
            result = drain_outbox()
        event = OutboxEvent.objects.get()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(event.state, OutboxState.PENDING)
        self.assertEqual(event.attempts, 1)
        self.assertIn("down", event.last_error)
        self.assertGreater(event.next_attempt_at, timezone.now())

    def test_events_exhaust_into_failed(self):
        from unittest.mock import patch

        from shifts.services import drain_outbox

        OutboxEvent.objects.create(
            organization=self.t.org, event_type="X", payload={}, attempts=7, max_attempts=8
        )
        with patch("shifts.services.publish_outbox_event", side_effect=RuntimeError("down")):
            drain_outbox()
        self.assertEqual(OutboxEvent.objects.get().state, OutboxState.FAILED)

    def test_publisher_targets_connected_webhooks_only(self):
        from shifts.services import publish_outbox_event

        IntegrationConnection.objects.create(
            organization=self.t.org, location=self.t.location, provider="webhook",
            status=IntegrationStatus.DISABLED, config={"url": "https://example.com/hook"},
        )
        event = OutboxEvent.objects.create(
            organization=self.t.org, event_type="X", payload={}
        )
        # Disabled: not a subscriber, and no request is attempted.
        self.assertEqual(publish_outbox_event(event), 0)

        IntegrationConnection.objects.update(status=IntegrationStatus.CONNECTED)
        with self._accepting_subscriber():
            self.assertEqual(publish_outbox_event(event), 1)


class ScheduledJobTests(TestCase):
    """shifts/tasks.py shipped at 0% coverage."""

    def setUp(self):
        self.t = Tenant("Jobs")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_sweep_overdue_job(self):
        from shifts.tasks import sweep_overdue

        self.t.item("Late", due_offset_minutes=-600)
        materialize_shift_tasks(self.t.shift)
        self.assertEqual(sweep_overdue()["swept"], 1)

    def test_materialize_upcoming_job(self):
        from shifts.tasks import materialize_upcoming

        self.t.item("Task")
        self.assertEqual(materialize_upcoming()["created"], 1)
        self.assertEqual(materialize_upcoming()["created"], 0)

    def test_expand_recurring_rules_job(self):
        from shifts.tasks import expand_recurring_rules as job

        RecurringRule.objects.create(
            organization=self.t.org, location=self.t.location,
            shift_template=self.t.template, name="Daily",
            days_of_week=[1, 2, 3, 4, 5, 6, 7], active_from=self.t.shift.business_date,
        )
        self.assertGreater(job()["created"], 0)

    def test_drain_outbox_job(self):
        from shifts.tasks import drain_outbox as job

        OutboxEvent.objects.all().delete()
        OutboxEvent.objects.create(organization=self.t.org, event_type="X", payload={})
        # No integration is configured, so the event is processed but undelivered.
        self.assertEqual(job(), {"sent": 0, "failed": 0, "reclaimed": 0, "no_subscriber": 1})

    def test_sweep_escalations_job(self):
        from shifts.tasks import sweep_escalations as job

        self.assertEqual(job()["fired"], 0)

    def test_retention_job_runs_every_policy(self):
        from shifts.tasks import apply_retention_policies

        DataRetentionPolicy.objects.create(organization=self.t.org, location=self.t.location)
        results = apply_retention_policies()
        self.assertEqual(len(results), 1)

    def test_retention_job_survives_one_bad_policy(self):
        from unittest.mock import patch

        from shifts.tasks import apply_retention_policies

        DataRetentionPolicy.objects.create(organization=self.t.org, location=self.t.location)
        with patch("shifts.tasks.apply_retention_policy", side_effect=RuntimeError("boom")):
            self.assertEqual(apply_retention_policies(), {})

    def test_dispatch_of_a_missing_row_is_survivable(self):
        from shifts.tasks import dispatch_handoff

        self.assertEqual(dispatch_handoff(999999), {"missing": 999999})


class TokenLifecycleTests(TestCase):
    def setUp(self):
        self.t = Tenant("Tokens2")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_only_an_owner_may_issue(self):
        with self.assertRaises(InsufficientTier):
            issue_api_token(
                location=self.t.location, owner=self.manager, name="x",
                scopes=[ApiScope.READ_TASKS], actor=self.manager,
            )

    def test_unknown_scope_is_refused(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            issue_api_token(
                location=self.t.location, owner=self.owner, name="x",
                scopes=["root:everything"], actor=self.owner,
            )

    def test_secret_is_returned_once_and_only_hashed_at_rest(self):
        token, secret = issue_api_token(
            location=self.t.location, owner=self.owner, name="x",
            scopes=[ApiScope.READ_TASKS], actor=self.owner,
        )
        self.assertNotIn(secret.split(".", 1)[1], token.secret_hash)
        self.assertTrue(token.matches(secret.split(".", 1)[1]))
        self.assertFalse(token.matches("wrong"))

    def test_revocation_requires_owner_and_deactivates(self):
        token, _ = issue_api_token(
            location=self.t.location, owner=self.owner, name="x",
            scopes=[ApiScope.READ_TASKS], actor=self.owner,
        )
        with self.assertRaises(InsufficientTier):
            revoke_api_token(token, actor=self.manager)
        revoke_api_token(token, actor=self.owner)
        token.refresh_from_db()
        self.assertFalse(token.is_active)

    def test_expiry_deactivates(self):
        token, _ = issue_api_token(
            location=self.t.location, owner=self.owner, name="x",
            scopes=[ApiScope.READ_TASKS], actor=self.owner,
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertFalse(token.is_active)


class IncidentAndRecoveryTests(TestCase):
    def setUp(self):
        self.t = Tenant("Incidents")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)

    def test_resolving_an_incident_closes_its_mirrored_log_entry(self):
        incident = log_incident(
            shift=self.t.shift, actor=self.manager, summary="Guest complaint",
            severity=Priority.HIGH,
        )
        self.assertEqual(incident.manager_log_entry.state, ResolutionState.OPEN)
        resolved = resolve_incident(incident, actor=self.manager, notes="Comped dessert")
        resolved.manager_log_entry.refresh_from_db()
        self.assertEqual(resolved.state, ResolutionState.RESOLVED)
        self.assertEqual(resolved.resolved_by, self.manager)
        self.assertEqual(resolved.manager_log_entry.state, ResolutionState.RESOLVED)

    def test_staff_cannot_resolve(self):
        incident = log_incident(shift=self.t.shift, actor=self.manager, summary="x")
        with self.assertRaises(InsufficientTier):
            resolve_incident(incident, actor=self.staff)

    def test_double_resolution_is_refused(self):
        incident = log_incident(shift=self.t.shift, actor=self.manager, summary="x")
        resolve_incident(incident, actor=self.manager)
        with self.assertRaises(DomainError):
            resolve_incident(incident, actor=self.manager)

    def test_recovery_action_is_recorded(self):
        incident = log_incident(shift=self.t.shift, actor=self.manager, summary="Slow food")
        action = record_recovery_action(
            incident=incident, actor=self.manager, action_type=RecoveryActionKind.COMP,
            notes="Comped entree", reference="V-1042",
        )
        self.assertEqual(action.comp_or_void_reference, "V-1042")
        self.assertEqual(incident.recovery_actions.count(), 1)


class SupportActionTests(TestCase):
    def setUp(self):
        self.t = Tenant("Support")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)

    def test_support_action_requires_a_reason(self):
        with self.assertRaises(DomainError):
            record_support_action(
                actor=self.owner, location=self.t.location, action="impersonate", reason="  "
            )

    def test_support_action_is_audited(self):
        from shifts.models import AuditEvent

        record = record_support_action(
            actor=self.owner, location=self.t.location, action="impersonate",
            reason="Ticket #42: dashboard blank", metadata={"ticket": 42},
        )
        self.assertTrue(
            AuditEvent.objects.filter(target_type="SupportAction", target_id=str(record.pk)).exists()
        )


class EightySixBoardTests(TestCase):
    def setUp(self):
        self.t = Tenant("Board")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_state_changes_are_journalled(self):
        from shifts.services import create_or_update_86

        item = create_or_update_86(
            shift=self.t.shift, actor=self.manager, item_name="Oysters",
            state=AvailabilityState.LOW, station=self.t.bar, reason="Delivery late",
        )
        create_or_update_86(
            shift=self.t.shift, actor=self.manager, item_name="Oysters",
            state=AvailabilityState.EIGHTY_SIXED, reason="Gone",
        )
        self.assertEqual(item.events.count(), 2)
        self.assertEqual(self.t.shift.eighty_six_items.count(), 1)

    def test_restoring_stamps_who_and_when(self):
        from shifts.services import create_or_update_86

        create_or_update_86(
            shift=self.t.shift, actor=self.manager, item_name="Oysters",
            state=AvailabilityState.EIGHTY_SIXED,
        )
        item = create_or_update_86(
            shift=self.t.shift, actor=self.manager, item_name="Oysters",
            state=AvailabilityState.BACK_AVAILABLE,
        )
        self.assertEqual(item.restored_by, self.manager)
        self.assertIsNotNone(item.restored_at)

    def test_unknown_state_is_refused(self):
        from shifts.services import create_or_update_86

        with self.assertRaises(DomainError):
            create_or_update_86(
                shift=self.t.shift, actor=self.manager, item_name="x", state="vibes"
            )

    def test_a_station_from_another_location_is_refused(self):
        from shifts.services import create_or_update_86

        other = Tenant("BoardB")
        with self.assertRaises(DomainError):
            create_or_update_86(
                shift=self.t.shift, actor=self.manager, item_name="x",
                state=AvailabilityState.LOW, station=other.bar,
            )
