"""Regression tests for the round-2 findings.

These pin defects found in the *remediation* code, not the original. Several
were security regressions introduced while fixing round-1 issues, which is
exactly why each one is nailed down here.
"""
from __future__ import annotations

import json
import os
from datetime import timedelta

from django.contrib.admin.sites import site
from django.test import TestCase
from django.utils import timezone

from shifts.enums import ApiScope, CapabilityTier, EvidenceKind, OutboxState, ShiftState, TaskState
from shifts.models import (
    AppliedMutation,
    DataRetentionPolicy,
    DomainError,
    EvidenceArtifact,
    OutboxEvent,
    Shift,
    TemplateItem,
)
from shifts.services import (
    apply_retention_policy,
    drain_outbox,
    freeze_handoff_packet,
    issue_api_token,
    materialize_shift_tasks,
    replay_offline_mutation,
    transition_shift,
)
from tests.factories import Tenant, photo_upload


class OfflineReplayScopeTests(TestCase):
    """R1: the replay endpoint bypassed scope enforcement entirely."""

    def setUp(self):
        self.t = Tenant("Scope")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def _token(self, *scopes):
        _, secret = issue_api_token(
            location=self.t.location, owner=self.owner, name="t",
            scopes=list(scopes), actor=self.owner,
        )
        return secret

    def _replay(self, secret, key="k1", action="start"):
        return self.client.post(
            "/api/v1/offline/replay/",
            data=json.dumps({"mutations": [{
                "idempotency_key": key, "action": action,
                "task_id": self.task.id, "location_id": self.t.location.id, "payload": {},
            }]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )

    def test_readonly_token_cannot_write_via_replay(self):
        """A tasks:read token was blocked at /tasks/N/start/ but not here."""
        secret = self._token(ApiScope.READ_TASKS)
        response = self._replay(secret)
        self.assertEqual(response.status_code, 403)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.PENDING)

    def test_replay_parity_with_direct_endpoint(self):
        """Whatever /tasks/N/start/ refuses, replay must refuse too."""
        secret = self._token(ApiScope.READ_TASKS)
        direct = self.client.post(
            f"/api/v1/tasks/{self.task.id}/start/", HTTP_AUTHORIZATION=f"Bearer {secret}"
        )
        self.assertEqual(direct.status_code, self._replay(secret).status_code)

    def test_write_token_can_replay(self):
        secret = self._token(ApiScope.READ_TASKS, ApiScope.WRITE_TASKS)
        self.assertEqual(self._replay(secret).status_code, 200)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.IN_PROGRESS)


class AdminRelationScopingTests(TestCase):
    """R2: get_queryset only filters the changelist, not the form widgets."""

    def setUp(self):
        self.a = Tenant("AdminA")
        self.b = Tenant("AdminB")
        self.owner = self.a.member("owner@x.com", CapabilityTier.OWNER)

    def _request(self):
        return type("R", (), {"user": self.owner, "GET": {}})()

    def test_foreign_key_choices_are_scoped(self):
        from shifts.admin import ShiftAdmin

        admin_obj = ShiftAdmin(Shift, site)
        field = admin_obj.formfield_for_foreignkey(
            Shift._meta.get_field("location"), self._request()
        )
        ids = set(field.queryset.values_list("id", flat=True))
        self.assertIn(self.a.location.id, ids)
        self.assertNotIn(self.b.location.id, ids)

    def test_related_model_choices_are_scoped(self):
        from shifts.admin import TaskInstanceAdmin
        from shifts.models import TaskInstance

        admin_obj = TaskInstanceAdmin(TaskInstance, site)
        field = admin_obj.formfield_for_foreignkey(
            TaskInstance._meta.get_field("shift"), self._request()
        )
        ids = set(field.queryset.values_list("id", flat=True))
        self.assertIn(self.a.shift.id, ids)
        self.assertNotIn(self.b.shift.id, ids)

    def test_superuser_is_unrestricted(self):
        from django.contrib.auth import get_user_model
        from shifts.admin import ShiftAdmin

        su = get_user_model().objects.create_superuser("root@x.com", password="pw-12345678")
        admin_obj = ShiftAdmin(Shift, site)
        req = type("R", (), {"user": su, "GET": {}})()
        field = admin_obj.formfield_for_foreignkey(Shift._meta.get_field("location"), req)
        ids = set(field.queryset.values_list("id", flat=True))
        self.assertEqual(ids, {self.a.location.id, self.b.location.id})


class ReplayIdempotencyTests(TestCase):
    """R3/R5: dedup lived in one overwritable column and matched on blanks."""

    def setUp(self):
        self.t = Tenant("Replay")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def _replay(self, key, action):
        return replay_offline_mutation(
            actor=self.owner, location=self.t.location, idempotency_key=key,
            action=action, task_id=self.task.id, payload={"reason": "offline"},
        )

    def test_blank_key_is_refused_not_treated_as_duplicate(self):
        """A blank key matched every task and silently discarded the work."""
        with self.assertRaises(DomainError):
            self._replay("", "start")
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.PENDING)

    def test_each_key_is_remembered_independently(self):
        """start(K1) then complete(K2) used to leave only K2 recorded."""
        self.assertEqual(self._replay("K1", "start")["status"], "applied")
        self.assertEqual(self._replay("K2", "complete")["status"], "applied")
        self.assertEqual(self._replay("K1", "start")["status"], "duplicate")
        self.assertEqual(self._replay("K2", "complete")["status"], "duplicate")

    def test_duplicate_does_not_re_apply(self):
        self._replay("K1", "start")
        self._replay("K1", "start")
        self.assertEqual(
            AppliedMutation.objects.filter(location=self.t.location, idempotency_key="K1").count(), 1
        )

    def test_conflict_is_recorded_and_not_retried(self):
        from shifts.models import OfflineReplayConflict

        self._replay("K1", "complete")
        result = self._replay("K2", "start")  # illegal: already completed
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(OfflineReplayConflict.objects.count(), 1)
        # Re-delivery of the same key must not create a second conflict.
        self.assertEqual(self._replay("K2", "start")["status"], "duplicate")
        self.assertEqual(OfflineReplayConflict.objects.count(), 1)

    def test_offline_complete_carries_evidence(self):
        """R11: `complete` is the primary action and must survive an outage."""
        self.t.item("Temp", evidence_kinds=[EvidenceKind.TEMPERATURE])
        materialize_shift_tasks(self.t.shift)
        task = self.t.shift.tasks.get(title="Temp")
        result = replay_offline_mutation(
            actor=self.owner, location=self.t.location, idempotency_key="E1",
            action="complete", task_id=task.id,
            payload={"evidence": {"kind": EvidenceKind.TEMPERATURE, "numeric_value": "3.5"},
                     "evidence_key": "ev-1"},
        )
        task.refresh_from_db()
        self.assertEqual(result["status"], "applied")
        self.assertEqual(task.state, TaskState.COMPLETED)
        evidence = task.evidence.get()
        self.assertTrue(evidence.captured_offline)
        self.assertEqual(float(evidence.numeric_value), 3.5)


class RetentionFileTests(TestCase):
    """R4: rows were purged while the files stayed on disk forever."""

    def setUp(self):
        self.t = Tenant("Retention")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def test_evidence_files_are_deleted_with_their_rows(self):
        from shifts.services import attach_evidence

        evidence = attach_evidence(
            location=self.t.location, actor=self.owner, task=self.task,
            kind=EvidenceKind.PHOTO, file=photo_upload(),
        )
        path = evidence.file.path
        self.assertTrue(os.path.exists(path))

        EvidenceArtifact.objects.filter(pk=evidence.pk).update(
            received_at=timezone.now() - timedelta(days=9999)
        )
        policy = DataRetentionPolicy.objects.create(
            organization=self.t.org, location=self.t.location
        )
        results = apply_retention_policy(policy)

        self.assertEqual(results["evidence"], 1)
        self.assertEqual(results["evidence_files"], 1)
        self.assertFalse(EvidenceArtifact.objects.filter(pk=evidence.pk).exists())
        self.assertFalse(os.path.exists(path), "retention left the blob on disk")


class HandoffImmutabilityTests(TestCase):
    """R6: update_or_create had no state guard, so 'frozen' was a suggestion."""

    def setUp(self):
        self.t = Tenant("Freeze")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)

    def test_packet_cannot_be_refrozen_after_handoff(self):
        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save()
        packet = freeze_handoff_packet(self.t.shift, actor=self.owner)
        frozen_at = packet.frozen_at
        transition_shift(self.t.shift, "hand_off", actor=self.owner)

        with self.assertRaises(DomainError):
            freeze_handoff_packet(self.t.shift, actor=self.owner)
        packet.refresh_from_db()
        self.assertEqual(packet.frozen_at, frozen_at)


class OutboxLeaseTests(TestCase):
    """R7: a worker crash stranded an event in PROCESSING forever."""

    def setUp(self):
        self.t = Tenant("Outbox")
        OutboxEvent.objects.all().delete()

    def test_stalled_event_is_reclaimed(self):
        event = OutboxEvent.objects.create(
            organization=self.t.org, event_type="X", payload={},
            state=OutboxState.PROCESSING,
            locked_at=timezone.now() - timedelta(hours=6),
        )
        result = drain_outbox()
        event.refresh_from_db()
        self.assertEqual(result["reclaimed"], 1)
        # Reclaimed and processed. No webhook is configured here, so it lands in
        # NO_SUBSCRIBER rather than SENT -- the point is that it moved at all.
        self.assertEqual(event.state, OutboxState.NO_SUBSCRIBER)

    def test_event_within_its_lease_is_left_alone(self):
        event = OutboxEvent.objects.create(
            organization=self.t.org, event_type="X", payload={},
            state=OutboxState.PROCESSING, locked_at=timezone.now(),
        )
        self.assertEqual(drain_outbox()["reclaimed"], 0)
        event.refresh_from_db()
        self.assertEqual(event.state, OutboxState.PROCESSING)


class LibraryDivergenceTests(TestCase):
    """R8: `diverged` never tripped and re-import duplicated edited items."""

    def setUp(self):
        self.t = Tenant("Library")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        from shifts.models import ChecklistLibrary

        self.library = ChecklistLibrary.objects.create(organization=self.t.org, name="Lib")

    def _version(self, number, title="Ice"):
        from shifts.models import LibraryTemplateVersion

        return LibraryTemplateVersion.objects.create(
            organization=self.t.org, library=self.library, version=number,
            payload={"checklists": [{
                "name": "Opening", "phase": "opening", "version": 1,
                "items": [{"key": "ice", "title": title, "sort_order": 1}],
            }]},
        )

    def test_local_edit_is_not_overwritten_and_trips_diverged(self):
        from shifts.services import import_library_template

        import_library_template(
            location=self.t.location, actor=self.owner, source_version=self._version(1)
        )
        item = TemplateItem.objects.get(external_key="ice")
        item.title = "Ice wells (local wording)"
        item.save()

        record = import_library_template(
            location=self.t.location, actor=self.owner, source_version=self._version(2)
        )

        self.assertTrue(record.diverged)
        titles = list(
            TemplateItem.objects.filter(external_key="ice").values_list("title", flat=True)
        )
        self.assertEqual(titles, ["Ice wells (local wording)"], "local edit was clobbered")

    def test_unedited_item_still_receives_updates(self):
        from shifts.services import import_library_template

        import_library_template(
            location=self.t.location, actor=self.owner, source_version=self._version(1)
        )
        record = import_library_template(
            location=self.t.location, actor=self.owner,
            source_version=self._version(2, title="Ice wells filled"),
        )
        self.assertFalse(record.diverged)
        self.assertEqual(TemplateItem.objects.get(external_key="ice").title, "Ice wells filled")


class HotPathCostTests(TestCase):
    """R13/R14: correctness bought with a query (or a write) on every request."""

    def setUp(self):
        self.t = Tenant("Cost")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)

    def test_plain_update_does_not_refetch_the_location(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from shifts.models import ManagerLogEntry

        entry = ManagerLogEntry.objects.create(
            organization=self.t.org, location=self.t.location, shift=self.t.shift, body="x"
        )
        entry = ManagerLogEntry.objects.get(pk=entry.pk)
        with CaptureQueriesContext(connection) as ctx:
            entry.body = "y"
            entry.save(update_fields=["body", "updated_at"])
        selects = [q for q in ctx.captured_queries if q["sql"].strip().upper().startswith("SELECT")]
        self.assertEqual(selects, [], "_reconcile_tenant refetched the location on a plain update")

    def test_insert_still_validates_the_tenant(self):
        from django.core.exceptions import ValidationError

        other = Tenant("CostB")
        with self.assertRaises(ValidationError):
            Shift.objects.create(
                organization=other.org,
                location=self.t.location,
                business_date=timezone.now().date(),
                kind="custom",
                utc_start=timezone.now(),
                utc_end=timezone.now() + timedelta(hours=1),
            )

    def test_token_use_is_not_stamped_on_every_request(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        _, secret = issue_api_token(
            location=self.t.location, owner=self.owner, name="hot",
            scopes=[ApiScope.READ_TASKS], actor=self.owner,
        )
        self.client.get("/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        with CaptureQueriesContext(connection) as ctx:
            self.client.get("/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        writes = [q for q in ctx.captured_queries if q["sql"].strip().upper().startswith("UPDATE")]
        self.assertEqual(writes, [], "every authenticated GET issued a token UPDATE")


class ServiceWorkerTests(TestCase):
    """R10: served from /static/, so its scope could never cover navigations."""

    def test_worker_is_served_from_the_origin_root(self):
        response = self.client.get("/sw.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("javascript", response["Content-Type"])
        self.assertEqual(response["Service-Worker-Allowed"], "/")

    def test_precache_urls_match_what_pages_request(self):
        from django.templatetags.static import static

        body = self.client.get("/sw.js").content.decode()
        for asset in ["shifts/app.css", "shifts/app.js", "shifts/htmx.min.js"]:
            self.assertIn(static(asset), body, f"{asset} precached under a URL nothing requests")

    def test_worker_never_precaches_a_navigation(self):
        body = self.client.get("/sw.js").content.decode()
        self.assertNotIn('"/"', body.split("const ASSETS")[1].split("]")[0])


class EvidenceIdempotencyTests(TestCase):
    """R12: check-then-insert is not dedup under concurrency."""

    def test_client_key_is_unique_per_location(self):
        from django.db import IntegrityError, transaction

        t = Tenant("EvKey")
        t.item("Task")
        materialize_shift_tasks(t.shift)
        task = t.shift.tasks.first()

        EvidenceArtifact.objects.create(
            organization=t.org, location=t.location, task=task,
            kind=EvidenceKind.TEXT, text_value="a", client_idempotency_key="dup",
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                EvidenceArtifact.objects.create(
                    organization=t.org, location=t.location, task=task,
                    kind=EvidenceKind.TEXT, text_value="b", client_idempotency_key="dup",
                )

    def test_blank_keys_are_exempt_from_the_constraint(self):
        t = Tenant("EvBlank")
        t.item("Task")
        materialize_shift_tasks(t.shift)
        task = t.shift.tasks.first()
        for _ in range(3):
            EvidenceArtifact.objects.create(
                organization=t.org, location=t.location, task=task,
                kind=EvidenceKind.TEXT, text_value="x",
            )
        self.assertEqual(EvidenceArtifact.objects.filter(client_idempotency_key="").count(), 3)


class TimeCoercionTests(TestCase):
    """R24: window_for blew up on a template built in memory."""

    def test_window_for_accepts_unsaved_string_times(self):
        from shifts.models import ShiftTemplate

        t = Tenant("Coerce")
        tpl = ShiftTemplate(
            organization=t.org, location=t.location, name="Overnight",
            starts_at_local="20:00", ends_at_local="02:00", ends_next_day=True,
        )
        start, end = tpl.window_for(timezone.now().date())
        self.assertGreater(end, start)
        self.assertEqual((end - start), timedelta(hours=6))
