"""Regression tests for audit_framework_saas High findings."""
from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from shifts.billing import BillingError
from shifts.enums import (
    ApiScope,
    CapabilityTier,
    IntegrationStatus,
    SubscriptionStatus,
    TaskState,
)
from shifts.models import (
    IntegrationConnection,
    Notification,
    Subscription,
)
from shifts.services import (
    cancel_subscription,
    issue_api_token,
    materialize_shift_tasks,
    publish_outbox_event,
)
from shifts.tasks import dispatch_handoff
from tests.factories import Tenant, make_user


class ApiStationAndTokenScopingTests(TestCase):
    def setUp(self):
        self.t = Tenant("AuditApi")
        self.owner = self.t.member("own@auditapi.com", CapabilityTier.OWNER)
        self.staff = self.t.member(
            "staff@auditapi.com", CapabilityTier.STAFF, stations=[self.t.bar]
        )
        self.t.item("Bar only", stations=[self.t.bar])
        self.t.item("Kitchen only", stations=[self.t.kitchen])
        materialize_shift_tasks(self.t.shift)
        self.bar = self.t.shift.tasks.get(title="Bar only")
        self.kit = self.t.shift.tasks.get(title="Kitchen only")

    def test_staff_task_list_hides_other_stations(self):
        self.client.force_login(self.staff)
        resp = self.client.get("/api/v1/tasks/")
        self.assertEqual(resp.status_code, 200)
        ids = {row["id"] for row in resp.json()["results"]}
        self.assertIn(self.bar.id, ids)
        self.assertNotIn(self.kit.id, ids)

    def test_location_token_cannot_write_log_for_other_location(self):
        other = Tenant("OtherLoc")
        # Same user owns both; token is bound to self.t only.
        from shifts.models import Membership

        Membership.objects.create(
            organization=other.org,
            user=self.owner,
            location=other.location,
            capability_tier=CapabilityTier.OWNER,
        )
        _, secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="bound",
            scopes=[ApiScope.WRITE_LOG, ApiScope.READ_LOG],
            actor=self.owner,
        )
        materialize_shift_tasks(other.shift)
        resp = self.client.post(
            "/api/v1/manager-log/",
            data={
                "shift": other.shift.id,
                "category": "note",
                "severity": 20,
                "body": "Should not land",
                "carry_forward": False,
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )
        self.assertEqual(resp.status_code, 404)

    def test_location_token_notifications_are_location_scoped(self):
        other = Tenant("NotifOther")
        from shifts.models import Membership

        Membership.objects.create(
            organization=other.org,
            user=self.owner,
            location=other.location,
            capability_tier=CapabilityTier.OWNER,
        )
        Notification.objects.create(
            organization=self.t.org,
            location=self.t.location,
            recipient=self.owner,
            verb="escalated",
            object_type="TaskInstance",
            object_id="1",
            message="here",
        )
        Notification.objects.create(
            organization=other.org,
            location=other.location,
            recipient=self.owner,
            verb="escalated",
            object_type="TaskInstance",
            object_id="2",
            message="elsewhere",
        )
        _, secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="n",
            scopes=[ApiScope.READ_NOTIFICATIONS, ApiScope.WRITE_NOTIFICATIONS],
            actor=self.owner,
        )
        resp = self.client.get(
            "/api/v1/notifications/",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )
        self.assertEqual(resp.status_code, 200)
        messages = {row["message"] for row in resp.json()["results"]}
        self.assertEqual(messages, {"here"})


class WebhookSigningRequiredTests(TestCase):
    def test_unsigned_integration_does_not_deliver(self):
        from shifts.models import OutboxEvent
        from shifts.services import WebhookDeliveryError

        t = Tenant("Unsigned")
        IntegrationConnection.objects.create(
            organization=t.org,
            location=t.location,
            provider="webhook",
            status=IntegrationStatus.CONNECTED,
            config={"url": "https://example.com/hook"},
        )
        event = OutboxEvent.objects.create(
            organization=t.org, event_type="X", payload={}
        )
        with patch("shifts.webhooks.deliver") as deliver:
            with self.assertRaises(WebhookDeliveryError):
                publish_outbox_event(event)
        deliver.assert_not_called()


class BillingCancelFailClosedTests(TestCase):
    def test_gateway_cancel_failure_does_not_flip_local_status(self):
        t = Tenant("BillCancel")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_live",
        )
        gateway = type("G", (), {})()
        gateway.cancel = lambda subscription_id: (_ for _ in ()).throw(
            BillingError("stripe down")
        )
        with patch("shifts.services.get_gateway", return_value=gateway):
            with self.assertRaises(BillingError):
                cancel_subscription(sub)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubscriptionStatus.ACTIVE)


class HandoffNoRedeliverTests(TestCase):
    def test_running_dispatch_is_not_redelivered(self):
        from shifts.enums import DispatchChannel, RunState
        from shifts.models import HandoffDispatch, HandoffPacket
        from shifts.services import freeze_handoff_packet

        from shifts.enums import ShiftState

        t = Tenant("HandoffOnce")
        mgr = t.member("mgr@ho.com", CapabilityTier.MANAGER)
        t.shift.state = ShiftState.CLOSED
        t.shift.save(update_fields=["state", "updated_at"])
        packet = freeze_handoff_packet(t.shift, actor=mgr)
        dispatch = HandoffDispatch.objects.create(
            organization=t.org,
            location=t.location,
            packet=packet,
            channel=DispatchChannel.EMAIL,
            recipient="a@b.com",
            status=RunState.RUNNING,
            idempotency_key="k1",
        )
        result = dispatch_handoff.run(dispatch.pk)
        self.assertEqual(result, {"uncertain_delivery": dispatch.pk})


class ExportWriteScopeTests(TestCase):
    def test_exports_read_cannot_create(self):
        t = Tenant("ExpScope")
        owner = t.member("own@expscope.com", CapabilityTier.OWNER)
        _, secret = issue_api_token(
            location=t.location,
            owner=owner,
            name="ro",
            scopes=[ApiScope.READ_EXPORTS],
            actor=owner,
        )
        resp = self.client.post(
            "/api/v1/exports/",
            data={"location": t.location.id, "kind": "shift_summary", "params": {}},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )
        self.assertEqual(resp.status_code, 403)


class PasswordResetRateLimitTests(TestCase):
    @override_settings(RATELIMIT_ENABLE=True)
    def test_password_reset_trips_limit(self):
        for _ in range(5):
            resp = self.client.post(
                reverse("password_reset"), {"email": "nobody@example.com"}
            )
            self.assertIn(resp.status_code, (200, 302))
        resp = self.client.post(
            reverse("password_reset"), {"email": "nobody@example.com"}
        )
        self.assertEqual(resp.status_code, 429)
