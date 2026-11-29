"""Regression tests for the round-3 findings.

Several of these pin defects that only PostgreSQL reveals; they run on both
backends but only assert real locking/length behaviour on Postgres. The suite
being green on SQLite is precisely how #3 and #19 survived two review rounds.
"""
from __future__ import annotations

import io
from datetime import timedelta

from django.conf import settings
from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from shifts.enums import (
    ApiScope,
    AvailabilityState,
    CapabilityTier,
    DispatchChannel,
    EscalationTarget,
    EvidenceKind,
    EvidenceStatus,
    OutboxState,
    Priority,
    ShiftState,
)
from shifts.models import (
    ChecklistLibrary,
    DomainError,
    EscalationRule,
    HandoffDispatch,
    LibraryTemplateVersion,
    ManagerLogEntry,
    Membership,
    Notification,
    OfflineReplayConflict,
    OutboxEvent,
    TemplateItem,
)
from shifts.services import (
    create_or_update_86,
    freeze_handoff_packet,
    import_library_template,
    issue_api_token,
    materialize_shift_tasks,
    queue_handoff_dispatch,
    replay_offline_mutation,
    resolve_incident,
    resolve_offline_conflict,
    sweep_escalations,
)
from tests.factories import Tenant, photo_upload


class TenantReconcileTests(TestCase):
    """#1: the round-2 perf fix only checked when `location` was cached."""

    def setUp(self):
        self.a = Tenant("RecA")
        self.b = Tenant("RecB")

    def test_assigning_location_id_across_tenants_is_refused(self):
        """Django does not clear fields_cache when you set location_id."""
        entry = ManagerLogEntry.objects.create(
            organization=self.a.org, location=self.a.location, shift=self.a.shift, body="x"
        )
        fresh = ManagerLogEntry.objects.get(pk=entry.pk)  # location not cached
        fresh.location_id = self.b.location.id
        with self.assertRaises(ValidationError):
            fresh.save()

    def test_assigning_location_object_across_tenants_is_refused(self):
        entry = ManagerLogEntry.objects.create(
            organization=self.a.org, location=self.a.location, shift=self.a.shift, body="x"
        )
        entry.location = self.b.location
        with self.assertRaises(ValidationError):
            entry.save()

    def test_moving_a_row_within_its_own_tenant_is_allowed(self):
        from shifts.models import Location

        second = Location.objects.create(
            organization=self.a.org, name="Second site", timezone="America/Los_Angeles"
        )
        entry = ManagerLogEntry.objects.create(
            organization=self.a.org, location=self.a.location, shift=self.a.shift, body="x"
        )
        fresh = ManagerLogEntry.objects.get(pk=entry.pk)
        fresh.location_id = second.id
        fresh.save()
        fresh.refresh_from_db()
        self.assertEqual(fresh.location_id, second.id)
        self.assertEqual(fresh.organization_id, self.a.org.id)

    def test_a_plain_update_still_costs_no_extra_select(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        entry = ManagerLogEntry.objects.create(
            organization=self.a.org, location=self.a.location, shift=self.a.shift, body="x"
        )
        fresh = ManagerLogEntry.objects.get(pk=entry.pk)
        with CaptureQueriesContext(connection) as ctx:
            fresh.body = "y"
            fresh.save(update_fields=["body", "updated_at"])
        selects = [q for q in ctx.captured_queries if q["sql"].strip().upper().startswith("SELECT")]
        self.assertEqual(selects, [], "the tenancy check refetched on an untouched tenancy")


class AdminUserScopingTests(TestCase):
    """#2: the user model has no tenant field, so it was offered unfiltered."""

    def setUp(self):
        self.a = Tenant("AdmA")
        self.b = Tenant("AdmB")
        self.owner = self.a.member("owner@x.com", CapabilityTier.OWNER)
        self.b.member("outsider@x.com", CapabilityTier.OWNER)

    def _request(self, user=None):
        return type("R", (), {"user": user or self.owner, "GET": {}})()

    def test_user_dropdown_excludes_other_tenants_staff(self):
        from shifts.admin import TenantScopedAdmin

        admin_obj = TenantScopedAdmin(Membership, site)
        field = admin_obj.formfield_for_foreignkey(
            Membership._meta.get_field("user"), self._request()
        )
        usernames = set(field.queryset.values_list("username", flat=True))
        self.assertIn("owner@x.com", usernames)
        self.assertNotIn("outsider@x.com", usernames)

    def test_superuser_sees_every_user(self):
        from shifts.admin import TenantScopedAdmin

        su = get_user_model().objects.create_superuser("root@x.com", password="pw-12345678")
        admin_obj = TenantScopedAdmin(Membership, site)
        field = admin_obj.formfield_for_foreignkey(
            Membership._meta.get_field("user"), self._request(su)
        )
        self.assertIn("outsider@x.com", set(field.queryset.values_list("username", flat=True)))

    def test_owned_location_ids_is_memoised_per_request(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from shifts.admin import ShiftAdmin
        from shifts.models import Shift

        admin_obj = ShiftAdmin(Shift, site)
        request = self._request()
        # Warm the per-request cache (accessible_locations + effective_tier each
        # touch membership once on a cold request).
        admin_obj.formfield_for_foreignkey(Shift._meta.get_field("location"), request)
        with CaptureQueriesContext(connection) as ctx:
            for _ in range(4):
                admin_obj.formfield_for_foreignkey(Shift._meta.get_field("location"), request)
        membership_queries = [
            q for q in ctx.captured_queries if "shifts_membership" in q["sql"]
        ]
        self.assertEqual(len(membership_queries), 0)


class DispatchKeyTests(TestCase):
    """#3: the composite key overflowed its column. SQLite hid it."""

    def setUp(self):
        self.t = Tenant("Key")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save()
        self.packet = freeze_handoff_packet(self.t.shift, actor=self.owner)

    def test_a_maximal_recipient_fits_the_column(self):
        recipient = ("a" * 180) + "@example.com"
        self.assertEqual(len(recipient), HandoffDispatch._meta.get_field("recipient").max_length - 8)
        dispatch = queue_handoff_dispatch(
            packet=self.packet, recipient=recipient,
            channel=DispatchChannel.EMAIL, actor=self.owner,
        )
        limit = HandoffDispatch._meta.get_field("idempotency_key").max_length
        self.assertLessEqual(len(dispatch.idempotency_key), limit)

    def test_the_key_is_still_idempotent(self):
        recipient = ("b" * 180) + "@example.com"
        for _ in range(2):
            queue_handoff_dispatch(
                packet=self.packet, recipient=recipient,
                channel=DispatchChannel.EMAIL, actor=self.owner,
            )
        self.assertEqual(HandoffDispatch.objects.count(), 1)

    def test_different_recipients_get_different_keys(self):
        for name in ("one@x.com", "two@x.com"):
            queue_handoff_dispatch(
                packet=self.packet, recipient=name,
                channel=DispatchChannel.EMAIL, actor=self.owner,
            )
        self.assertEqual(HandoffDispatch.objects.count(), 2)


class NullableSelectRelatedLockTests(TestCase):
    """#19: FOR UPDATE over a nullable FK's outer join is illegal on Postgres."""

    def setUp(self):
        self.t = Tenant("Lock")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_resolving_an_incident_does_not_blow_up_the_lock(self):
        from shifts.services import log_incident

        incident = log_incident(shift=self.t.shift, actor=self.manager, summary="Fryer")
        resolved = resolve_incident(incident, actor=self.manager, notes="fixed")
        self.assertIsNotNone(resolved.resolved_at)

    def test_locked_only_locks_the_base_table(self):
        from shifts.services import locked
        from shifts.models import Incident

        qs = locked(Incident.objects.select_related("manager_log_entry"))
        if settings.DB_SUPPORTS_ROW_LOCKING:
            self.assertEqual(qs.query.select_for_update_of, ("self",))
        else:
            self.assertFalse(qs.query.select_for_update)


class EvidenceFormatTests(TestCase):
    """#4/#13: HEIF was advertised but undecodable; no bomb guard."""

    def test_heif_is_actually_decodable(self):
        from PIL import Image

        self.assertIn("HEIF", settings.EVIDENCE_ALLOWED_IMAGE_FORMATS)
        self.assertIn("HEIF", Image.OPEN, "HEIF is allowed but this Pillow cannot decode it")

    def test_a_real_heic_photo_validates(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image

        from shifts.evidence import validate_evidence

        buffer = io.BytesIO()
        Image.new("RGB", (32, 32), (10, 20, 30)).save(buffer, format="HEIF")
        upload = SimpleUploadedFile("IMG_0001.HEIC", buffer.getvalue(), content_type="image/heic")
        check = validate_evidence(kind=EvidenceKind.PHOTO, file=upload)
        self.assertEqual(check.status, EvidenceStatus.VALIDATED, check.failure_reason)
        self.assertEqual(check.content_type, "image/heic")

    def test_a_decompression_bomb_is_refused(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image

        from shifts.evidence import validate_evidence

        # Tiny on disk, enormous when decoded.
        buffer = io.BytesIO()
        Image.new("L", (12000, 12000)).save(buffer, format="PNG", compress_level=9)
        upload = SimpleUploadedFile("bomb.png", buffer.getvalue(), content_type="image/png")
        check = validate_evidence(kind=EvidenceKind.PHOTO, file=upload)
        self.assertEqual(check.status, EvidenceStatus.FAILED)
        self.assertIn("pixels", check.failure_reason)

    def test_an_ordinary_photo_still_passes(self):
        from shifts.evidence import validate_evidence

        check = validate_evidence(kind=EvidenceKind.PHOTO, file=photo_upload())
        self.assertEqual(check.status, EvidenceStatus.VALIDATED)


class UploadSizeTests(TestCase):
    """#12: the cap only applied after the body was fully spooled."""

    def setUp(self):
        self.t = Tenant("Size")
        self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def test_an_oversized_body_is_refused_by_content_length(self):
        client = self.client
        self.assertTrue(client.login(username="staff@x.com", password="floor-pass-9871"))
        response = client.post(
            f"/tasks/{self.task.id}/complete/",
            data={"kind": "text", "text_value": "x"},
            CONTENT_LENGTH=str(settings.EVIDENCE_MAX_BYTES * 4),
        )
        self.assertEqual(response.status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, "pending", "oversized upload still completed the task")


class OfflineConflictTests(TestCase):
    """#5: conflicts notified nobody and had no adjudication surface."""

    def setUp(self):
        self.t = Tenant("Conflict")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def _make_conflict(self):
        replay_offline_mutation(
            actor=self.staff, location=self.t.location, idempotency_key="K1",
            action="complete", task_id=self.task.id, payload={},
        )
        Notification.objects.all().delete()
        return replay_offline_mutation(
            actor=self.staff, location=self.t.location, idempotency_key="K2",
            action="start", task_id=self.task.id, payload={},
        )

    def test_a_conflict_notifies_a_manager(self):
        result = self._make_conflict()
        self.assertEqual(result["status"], "conflict")
        self.assertTrue(
            Notification.objects.filter(recipient=self.manager).exists(),
            "the client says a manager will review it; no manager was told",
        )

    def test_open_conflicts_appear_on_the_dashboard(self):
        self._make_conflict()
        client = self.client
        self.assertTrue(client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = client.get(f"/locations/{self.t.location.id}/")
        self.assertContains(response, "Offline work needing a decision")

    def test_a_manager_can_resolve_a_conflict(self):
        self._make_conflict()
        conflict = OfflineReplayConflict.objects.get()
        resolved = resolve_offline_conflict(conflict, actor=self.manager, note="Re-did it")
        self.assertEqual(resolved.resolved_by, self.manager)
        self.assertIsNotNone(resolved.resolved_at)

    def test_staff_cannot_resolve_a_conflict(self):
        from shifts.policies import InsufficientTier

        self._make_conflict()
        conflict = OfflineReplayConflict.objects.get()
        with self.assertRaises(InsufficientTier):
            resolve_offline_conflict(conflict, actor=self.staff)

    def test_double_resolution_is_refused(self):
        self._make_conflict()
        conflict = OfflineReplayConflict.objects.get()
        resolve_offline_conflict(conflict, actor=self.manager)
        with self.assertRaises(DomainError):
            resolve_offline_conflict(conflict, actor=self.manager)

    def test_resolved_conflicts_leave_the_dashboard(self):
        self._make_conflict()
        resolve_offline_conflict(OfflineReplayConflict.objects.get(), actor=self.manager)
        client = self.client
        client.login(username="mgr@x.com", password="floor-pass-9871")
        response = client.get(f"/locations/{self.t.location.id}/")
        self.assertNotContains(response, "Offline work needing a decision")


class LibraryImportTests(TestCase):
    """#6/#7: unkeyed items duplicated; colliding slugs silently dropped one."""

    def setUp(self):
        self.t = Tenant("Lib3")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.library = ChecklistLibrary.objects.create(organization=self.t.org, name="Lib")

    def _version(self, number, items):
        return LibraryTemplateVersion.objects.create(
            organization=self.t.org, library=self.library, version=number,
            payload={"checklists": [{
                "name": "Opening", "phase": "opening", "version": 1, "items": items,
            }]},
        )

    def test_a_hand_made_item_is_adopted_not_duplicated(self):
        self.t.item("Ice")
        import_library_template(
            location=self.t.location, actor=self.owner,
            source_version=self._version(1, [{"title": "Ice"}]),
        )
        rows = list(TemplateItem.objects.filter(checklist=self.t.checklist).values_list("title", flat=True))
        self.assertEqual(rows, ["Ice"], "the library re-added an item the operator already had")
        self.assertEqual(TemplateItem.objects.get(title="Ice").external_key, "ice")

    def test_an_adopted_item_is_treated_as_the_operators(self):
        self.t.item("Ice", description="local wording")
        import_library_template(
            location=self.t.location, actor=self.owner,
            source_version=self._version(1, [{"title": "Ice"}]),
        )
        record = import_library_template(
            location=self.t.location, actor=self.owner,
            source_version=self._version(2, [{"title": "Ice", "description": "library wording"}]),
        )
        self.assertTrue(record.diverged)
        self.assertEqual(TemplateItem.objects.get(title="Ice").description, "local wording")

    def test_colliding_slugs_are_refused_not_silently_merged(self):
        with self.assertRaises(DomainError) as ctx:
            import_library_template(
                location=self.t.location, actor=self.owner,
                source_version=self._version(1, [{"title": "Ice wells"}, {"title": "Ice  Wells"}]),
            )
        self.assertIn("two items with key", str(ctx.exception))
        self.assertFalse(TemplateItem.objects.filter(external_key="ice-wells").exists())

    def test_explicit_keys_defeat_a_slug_collision(self):
        import_library_template(
            location=self.t.location, actor=self.owner,
            source_version=self._version(1, [
                {"key": "ice-a", "title": "Ice wells"},
                {"key": "ice-b", "title": "Ice  Wells"},
            ]),
        )
        self.assertEqual(TemplateItem.objects.filter(checklist=self.t.checklist).count(), 2)


class EightySixEscalationTests(TestCase):
    """#8: escalation measured from row creation, not from the 86 event."""

    def setUp(self):
        self.t = Tenant("Board86")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        EscalationRule.objects.create(
            organization=self.t.org, location=self.t.location, name="86 too long",
            target=EscalationTarget.EIGHTY_SIX_ITEM, minimum_severity=Priority.LOW,
            threshold_minutes=60,
        )

    def test_an_item_86d_just_now_does_not_escalate(self):
        from shifts.models import EightySixItem

        item = create_or_update_86(
            shift=self.t.shift, actor=self.manager, item_name="Oysters",
            state=AvailabilityState.LOW,
        )
        # The row is old; the 86 decision is not.
        EightySixItem.objects.filter(pk=item.pk).update(
            created_at=timezone.now() - timedelta(hours=8)
        )
        create_or_update_86(
            shift=self.t.shift, actor=self.manager, item_name="Oysters",
            state=AvailabilityState.EIGHTY_SIXED,
        )
        self.assertEqual(sweep_escalations(), 0, "escalated on row age, not on the 86 event")

    def test_an_item_86d_long_ago_does_escalate(self):
        from shifts.models import AvailabilityEvent

        create_or_update_86(
            shift=self.t.shift, actor=self.manager, item_name="Oysters",
            state=AvailabilityState.EIGHTY_SIXED,
        )
        AvailabilityEvent.objects.update(created_at=timezone.now() - timedelta(hours=8))
        self.assertEqual(sweep_escalations(), 1)


class OutboxDeliverySemanticsTests(TestCase):
    """#15: SENT was recorded even when nothing consumed the event."""

    def setUp(self):
        self.t = Tenant("Semantics")
        OutboxEvent.objects.all().delete()

    def test_no_subscriber_is_not_sent(self):
        from shifts.services import drain_outbox

        OutboxEvent.objects.create(organization=self.t.org, event_type="X", payload={})
        result = drain_outbox()
        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["no_subscriber"], 1)
        self.assertEqual(OutboxEvent.objects.get().state, OutboxState.NO_SUBSCRIBER)

    def test_a_connected_subscriber_yields_sent(self):
        from unittest.mock import patch

        from shifts.models import IntegrationConnection
        from shifts.enums import IntegrationStatus
        from shifts.services import drain_outbox

        hook = IntegrationConnection.objects.create(
            organization=self.t.org, location=self.t.location, provider="webhook",
            status=IntegrationStatus.CONNECTED, config={"url": "https://example.com/h"},
        )
        hook.set_secrets({"signing_secret": "shh"})
        hook.save()
        OutboxEvent.objects.create(organization=self.t.org, event_type="X", payload={})

        with patch("shifts.webhooks.deliver", lambda url, body, headers, timeout: 200):
            result = drain_outbox()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(OutboxEvent.objects.get().state, OutboxState.SENT)


class NotificationScopeTests(TestCase):
    """#14: notifications were reachable with any token."""

    def setUp(self):
        self.t = Tenant("NScope")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)

    def _token(self, *scopes):
        _, secret = issue_api_token(
            location=self.t.location, owner=self.owner, name="t",
            scopes=list(scopes), actor=self.owner,
        )
        return secret

    def test_a_tasks_token_cannot_read_notifications(self):
        secret = self._token(ApiScope.READ_TASKS)
        response = self.client.get("/api/v1/notifications/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 403)

    def test_a_tasks_token_cannot_clear_notifications(self):
        secret = self._token(ApiScope.READ_TASKS)
        response = self.client.post(
            "/api/v1/notifications/read/", HTTP_AUTHORIZATION=f"Bearer {secret}"
        )
        self.assertEqual(response.status_code, 403)

    def test_the_right_scope_works(self):
        secret = self._token(ApiScope.READ_NOTIFICATIONS)
        response = self.client.get("/api/v1/notifications/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.status_code, 200)

    def test_locations_have_their_own_scope(self):
        secret = self._token(ApiScope.READ_TASKS)
        self.assertEqual(
            self.client.get("/api/v1/locations/", HTTP_AUTHORIZATION=f"Bearer {secret}").status_code,
            403,
        )
        secret = self._token(ApiScope.READ_LOCATIONS)
        self.assertEqual(
            self.client.get("/api/v1/locations/", HTTP_AUTHORIZATION=f"Bearer {secret}").status_code,
            200,
        )


class CsrfOriginDerivationTests(TestCase):
    """#11: a wildcard host derived an origin that can never match."""

    def test_wildcard_hosts_become_valid_origins(self):
        from config.settings import _origin_for_host

        self.assertEqual(_origin_for_host(".example.com"), "https://*.example.com")
        self.assertEqual(_origin_for_host("shiftos.example.com"), "https://shiftos.example.com")
        self.assertIsNone(_origin_for_host("localhost"))
        self.assertIsNone(_origin_for_host("127.0.0.1"))
        self.assertIsNone(_origin_for_host("*"))
