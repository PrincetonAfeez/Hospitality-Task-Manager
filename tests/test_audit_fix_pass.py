"""Regression coverage for the production-audit fix pass (F01–F27)."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.cache import caches
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from shifts.billing import BillingError, StripeGateway
from shifts.enums import (
    CapabilityTier,
    DispatchChannel,
    ExportKind,
    NotificationVerb,
    RolloutState,
    RunState,
    ShiftKind,
    ShiftState,
    SubscriptionStatus,
    TaskState,
)
from shifts.models import (
    DomainError,
    ExportRun,
    HandoffDispatch,
    Membership,
    Notification,
    Region,
    RegionMembership,
    Subscription,
    TaskInstance,
)
from shifts.selectors import current_shift_for
from shifts.services import (
    attach_evidence,
    freeze_handoff_packet,
    issue_api_token,
    offboard_member,
    signup_restaurant,
)
from shifts.tasks import reconcile_pending_jobs
from tests.factories import Tenant, photo_upload


class StalledJobReclaimTests(TestCase):
    def test_reconcile_reclaims_stale_running_handoff_export_rollout(self):
        t = Tenant("Reclaim")
        mgr = t.member("mgr@reclaim.com", CapabilityTier.MANAGER)
        t.shift.state = ShiftState.CLOSED
        t.shift.save(update_fields=["state", "updated_at"])
        packet = freeze_handoff_packet(t.shift, actor=mgr)
        stale = timezone.now() - timedelta(minutes=10)

        dispatch = HandoffDispatch.objects.create(
            organization=t.org,
            location=t.location,
            packet=packet,
            channel=DispatchChannel.EMAIL,
            recipient="a@b.com",
            status=RunState.RUNNING,
            idempotency_key="reclaim-d1",
        )
        HandoffDispatch.objects.filter(pk=dispatch.pk).update(updated_at=stale, created_at=stale)

        export = ExportRun.objects.create(
            organization=t.org,
            location=t.location,
            kind=ExportKind.SHIFT_SUMMARY,
            params={},
            status=RunState.RUNNING,
            created_by=mgr,
        )
        ExportRun.objects.filter(pk=export.pk).update(updated_at=stale, created_at=stale)

        from shifts.enums import RolloutScope
        from shifts.models import ChecklistLibrary, LibraryTemplateVersion, TemplateRollout

        library = ChecklistLibrary.objects.create(organization=t.org, name="Lib")
        version = LibraryTemplateVersion.objects.create(
            organization=t.org, library=library, version=1, payload={"checklists": []}
        )
        rollout = TemplateRollout.objects.create(
            organization=t.org,
            source_version=version,
            scope=RolloutScope.ORGANIZATION,
            state=RolloutState.RUNNING,
            initiated_by=mgr,
            total=0,
        )
        TemplateRollout.objects.filter(pk=rollout.pk).update(updated_at=stale, created_at=stale)

        with patch("shifts.tasks.dispatch_handoff.apply"):
            with patch("shifts.services.generate_export", return_value=export):
                with patch("shifts.services.execute_rollout", return_value=rollout):
                    counts = reconcile_pending_jobs(stale_seconds=60)

        self.assertGreaterEqual(counts["reclaimed"], 3)
        dispatch.refresh_from_db()
        export.refresh_from_db()
        rollout.refresh_from_db()
        self.assertEqual(dispatch.status, RunState.PENDING)
        self.assertEqual(export.status, RunState.PENDING)
        self.assertEqual(rollout.state, RolloutState.PENDING)


class OrgOwnerScopeTests(TestCase):
    def test_region_owner_cannot_open_org_billing(self):
        t = Tenant("RegionBill")
        area = t.member("area@rb.com", CapabilityTier.STAFF)
        region = Region.objects.create(organization=t.org, name="West")
        region.locations.add(t.location)
        RegionMembership.objects.create(
            region=region,
            user=area,
            capability_tier=CapabilityTier.OWNER,
            is_active=True,
        )
        self.client.force_login(area)
        response = self.client.get(reverse("billing"))
        self.assertEqual(response.status_code, 404)


class FreezeHandoffGuardTests(TestCase):
    def test_cannot_freeze_while_open(self):
        t = Tenant("FreezeOpen")
        mgr = t.member("mgr@fo.com", CapabilityTier.MANAGER)
        t.shift.state = ShiftState.OPEN
        t.shift.save(update_fields=["state", "updated_at"])
        with self.assertRaises(DomainError):
            freeze_handoff_packet(t.shift, actor=mgr)


class CurrentShiftPriorityTests(TestCase):
    def test_prefers_open_over_later_scheduled_kind(self):
        t = Tenant("CurShift")
        now = timezone.now()
        t.shift.state = ShiftState.OPEN
        t.shift.save(update_fields=["state", "updated_at"])
        from shifts.models import Shift

        closing = Shift.objects.create(
            organization=t.org,
            location=t.location,
            template=t.template,
            business_date=t.shift.business_date,
            kind=ShiftKind.CLOSING,
            state=ShiftState.SCHEDULED,
            utc_start=now + timedelta(hours=1),
            utc_end=now + timedelta(hours=3),
        )
        current = current_shift_for(t.location, now=now)
        self.assertEqual(current.pk, t.shift.pk)
        self.assertNotEqual(current.pk, closing.pk)


class OffboardRevokesTokenTests(TestCase):
    def test_offboard_revokes_api_tokens(self):
        t = Tenant("OffTok")
        owner = t.member("own@ot.com", CapabilityTier.OWNER)
        staff = t.member("staff@ot.com", CapabilityTier.STAFF)
        from shifts.enums import ApiScope

        token, secret = issue_api_token(
            location=t.location,
            owner=staff,
            name="pad",
            scopes=[ApiScope.READ_LOCATIONS],
            actor=owner,
        )
        membership = Membership.objects.get(user=staff, location=t.location)
        offboard_member(membership, actor=owner)
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)
        response = self.client.get(
            "/api/v1/locations/",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )
        self.assertEqual(response.status_code, 401)


class SignupBillingFailClosedTests(TestCase):
    def test_billing_error_creates_blocking_subscription(self):
        with patch("shifts.services.start_subscription_trial", side_effect=BillingError("down")):
            _owner, org, _loc = signup_restaurant(
                email="blocked@x.com",
                password="ferment-2026-xyz",
                restaurant_name="Blocked Trial",
                timezone_name="America/Los_Angeles",
            )
        sub = Subscription.objects.get(organization=org)
        self.assertEqual(sub.status, SubscriptionStatus.TRIALING)
        self.assertTrue(sub.is_blocking())


class BillingWebhookUnprocessedTests(TestCase):
    def test_unprocessed_event_returns_503(self):
        record = MagicMock(processed=False)
        event = MagicMock()
        with patch("shifts.billing.get_gateway") as gw:
            gw.return_value.parse_webhook.return_value = event
            with patch("shifts.services.apply_billing_event", return_value=record):
                response = self.client.post(
                    "/billing/webhook/",
                    data=b"{}",
                    content_type="application/json",
                    HTTP_X_SIGNATURE="sig",
                )
        self.assertEqual(response.status_code, 503)


class EvidencePromoteNotificationTests(TestCase):
    def test_promote_path_requests_verification(self):
        t = Tenant("EvNotify")
        t.member("mgr@en.com", CapabilityTier.MANAGER)
        staff = t.member("staff@en.com", CapabilityTier.STAFF)
        from shifts.enums import EvidenceKind
        from shifts.services import materialize_shift_tasks

        item = t.item(
            "Photo task",
            evidence_kinds=[EvidenceKind.PHOTO],
            requires_verification=True,
        )
        materialize_shift_tasks(t.shift)
        task = TaskInstance.objects.get(shift=t.shift, title=item.title)
        task.state = TaskState.COMPLETION_PENDING_EVIDENCE
        task.requires_verification = True
        task.evidence_kinds = [EvidenceKind.PHOTO]
        task.save(
            update_fields=[
                "state",
                "requires_verification",
                "evidence_kinds",
                "updated_at",
            ]
        )
        attach_evidence(
            location=t.location,
            actor=staff,
            task=task,
            kind=EvidenceKind.PHOTO,
            file=photo_upload(),
        )
        task.refresh_from_db()
        self.assertEqual(task.state, TaskState.COMPLETED)
        self.assertTrue(
            Notification.objects.filter(verb=NotificationVerb.VERIFICATION_REQUESTED).exists()
        )


class AdapterCoverageTests(TestCase):
    def test_stripe_gateway_requires_secret(self):
        with override_settings(STRIPE_SECRET_KEY=""):
            with self.assertRaises(BillingError):
                StripeGateway()._client()

    def test_anthropic_requires_key(self):
        from shifts.ai import AISummaryError, AnthropicLLM

        with override_settings(ANTHROPIC_API_KEY=""):
            with self.assertRaises(AISummaryError):
                AnthropicLLM().summarize_shift({})

    def test_tests_force_locmem_cache(self):
        backend = caches["default"].__class__.__module__
        self.assertIn("locmem", backend)


class ExportClaimTests(TestCase):
    def test_second_generate_export_is_idempotent(self):
        t = Tenant("ExpClaim")
        owner = t.member("own@ec.com", CapabilityTier.OWNER)
        run = ExportRun.objects.create(
            organization=t.org,
            location=t.location,
            kind=ExportKind.SHIFT_SUMMARY,
            params={},
            status=RunState.PENDING,
            created_by=owner,
        )
        from shifts.services import generate_export

        first = generate_export(run)
        second = generate_export(run)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.status, RunState.SUCCEEDED)
