"""Regressions for the production-readiness audit fixes."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from shifts.enums import ApiScope, CapabilityTier, SubscriptionStatus
from shifts.models import Membership, Region, RegionMembership, Subscription
from shifts.services import (
    accept_invitation,
    apply_billing_event,
    invite_teammate,
    issue_api_token,
    materialize_shift_tasks,
    notify_managers,
    start_task,
)
from tests.factories import Tenant, make_user


class EntitlementApiTests(TestCase):
    def setUp(self):
        self.t = Tenant("PaywallAPI")
        self.owner = self.t.member("owner@paywall.com", CapabilityTier.OWNER)
        self.t.item("Wipe bar")
        materialize_shift_tasks(self.t.shift)
        Subscription.objects.create(
            organization=self.t.org,
            plan="pro",
            status=SubscriptionStatus.CANCELED,
            canceled_at=timezone.now(),
        )

    def test_canceled_subscription_blocks_api_task_start(self):
        self.client.force_login(self.owner)
        task = self.t.shift.tasks.first()
        response = self.client.post(f"/api/v1/tasks/{task.id}/start/")
        # Writes use accessible locations so entitlement returns a real 402.
        self.assertEqual(response.status_code, 402)

    def test_canceled_subscription_hides_locations_from_api_list(self):
        self.client.force_login(self.owner)
        response = self.client.get("/api/v1/locations/")
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["results"]}
        self.assertNotIn(self.t.location.id, ids)


class ApiTokenLocationScopeTests(TestCase):
    def setUp(self):
        self.t = Tenant("TokenScopeA")
        self.other = Tenant("TokenScopeB")
        self.owner = self.t.member("multi@x.com", CapabilityTier.OWNER)
        Membership.objects.create(
            organization=self.other.org,
            user=self.owner,
            location=self.other.location,
            capability_tier=CapabilityTier.OWNER,
        )
        self.t.item("Task A")
        self.other.item("Task B")
        materialize_shift_tasks(self.t.shift)
        materialize_shift_tasks(self.other.shift)

    def test_token_cannot_list_other_location_tasks(self):
        _, secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="site-a",
            scopes=[ApiScope.READ_TASKS, ApiScope.READ_LOCATIONS],
            actor=self.owner,
        )
        response = self.client.get(
            "/api/v1/locations/", HTTP_AUTHORIZATION=f"Bearer {secret}"
        )
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["results"]}
        self.assertIn(self.t.location.id, ids)
        self.assertNotIn(self.other.location.id, ids)


class InviteReactivationTests(TestCase):
    def setUp(self):
        self.t = Tenant("Rehire")
        self.manager = self.t.member("mgr@rehire.com", CapabilityTier.MANAGER)

    def test_accepting_invite_reactivates_inactive_membership(self):
        user = make_user("alumni@rehire.com", email="alumni@rehire.com")
        membership = Membership.objects.create(
            organization=self.t.org,
            user=user,
            location=self.t.location,
            capability_tier=CapabilityTier.STAFF,
            is_active=False,
        )
        invite = invite_teammate(
            location=self.t.location,
            email="alumni@rehire.com",
            tier=CapabilityTier.STAFF,
            actor=self.manager,
        )
        accept_invitation(token=invite.raw_token)
        membership.refresh_from_db()
        self.assertTrue(membership.is_active)


class BillingSuccessStripeTests(TestCase):
    def setUp(self):
        self.t = Tenant("StripeSuccess")
        self.owner = self.t.member("owner@stripe.com", CapabilityTier.OWNER)
        self.sub = Subscription.objects.create(
            organization=self.t.org,
            plan="pro",
            status=SubscriptionStatus.TRIALING,
            trial_ends_at=timezone.now() + timedelta(days=7),
        )

    @override_settings(BILLING_GATEWAY="stripe", STRIPE_SECRET_KEY="sk_test_x")
    def test_billing_success_does_not_activate_under_stripe(self):
        self.client.force_login(self.owner)
        with patch("shifts.billing.StripeGateway") as gw_cls:
            # Prevent settings import-time issues; view only checks uses_fake_gateway.
            response = self.client.get(reverse("billing_success"))
        self.assertEqual(response.status_code, 302)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.TRIALING)


class BillingEventResolutionTests(TestCase):
    def setUp(self):
        self.t = Tenant("WebhookMap")
        self.sub = Subscription.objects.create(
            organization=self.t.org,
            plan="pro",
            status=SubscriptionStatus.TRIALING,
            gateway_customer_id="cus_abc",
            gateway_subscription_id="sub_abc",
        )

    def test_event_id_is_not_used_as_subscription_id(self):
        from shifts.billing import GatewayEvent

        event = GatewayEvent(
            event_id="evt_not_a_subscription",
            type="customer.subscription.updated",
            organization_id=None,
            new_status="active",
            current_period_end=None,
            gateway_subscription_id=None,
            gateway_customer_id=None,
        )
        record = apply_billing_event(event)
        self.assertFalse(record.processed)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.TRIALING)

    def test_resolves_by_gateway_subscription_id(self):
        from shifts.billing import GatewayEvent

        event = GatewayEvent(
            event_id="evt_ok",
            type="customer.subscription.updated",
            organization_id=None,
            new_status="active",
            current_period_end=None,
            gateway_subscription_id="sub_abc",
            gateway_customer_id=None,
        )
        record = apply_billing_event(event)
        self.assertTrue(record.processed)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.ACTIVE)


class NotifyManagersRegionTests(TestCase):
    def setUp(self):
        self.t = Tenant("RegionNotify")
        self.region = Region.objects.create(organization=self.t.org, name="Downtown")
        self.t.location.region = self.region
        self.t.location.save(update_fields=["region"])
        self.area = make_user("area@x.com", email="area@x.com")
        RegionMembership.objects.create(
            region=self.region,
            user=self.area,
            capability_tier=CapabilityTier.MANAGER,
        )
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)

    def test_region_manager_is_notified(self):
        task = self.t.shift.tasks.first()
        count = notify_managers(
            self.t.location, "escalated", None, task, "Overdue task"
        )
        self.assertGreaterEqual(count, 1)
        from shifts.models import Notification

        self.assertTrue(
            Notification.objects.filter(recipient=self.area, location=self.t.location).exists()
        )


class SecretsEncryptionTests(TestCase):
    def test_integration_secrets_are_sealed_at_rest(self):
        from shifts.models import IntegrationConnection

        t = Tenant("Secrets")
        integration = IntegrationConnection(
            organization=t.org,
            location=t.location,
            provider="webhook",
            config={"url": "https://example.com/hook"},
        )
        integration.set_secrets({"signing_secret": "shh"})
        integration.save()
        integration.refresh_from_db()
        self.assertIn("__fernet__", integration.encrypted_secrets)
        self.assertEqual(integration.secrets()["signing_secret"], "shh")

    def test_decrypt_failure_does_not_wipe_secrets_on_save(self):
        from cryptography.fernet import Fernet

        from shifts.crypto import SecretDecryptionError, seal_secrets
        from shifts.models import IntegrationConnection

        t = Tenant("WipeGuard")
        integration = IntegrationConnection(
            organization=t.org,
            location=t.location,
            provider="webhook",
            config={"url": "https://example.com/hook"},
        )
        integration.set_secrets({"signing_secret": "shh"})
        integration.save()
        sealed = dict(integration.encrypted_secrets)
        # Ciphertext sealed under a different key.
        other = Fernet(Fernet.generate_key())
        integration.encrypted_secrets = {
            "__fernet__": other.encrypt(b'{"signing_secret":"x"}').decode()
        }
        with self.assertRaises(SecretDecryptionError):
            integration.save()
        integration.refresh_from_db()
        # Original row untouched when save aborts.
        self.assertEqual(integration.encrypted_secrets, sealed)


class BlockingStatusTests(TestCase):
    def test_unknown_stripe_status_blocks(self):
        t = Tenant("StatusGate")
        sub = Subscription.objects.create(
            organization=t.org, plan="pro", status="incomplete"
        )
        self.assertTrue(sub.is_blocking())

    def test_apply_billing_event_normalizes_unpaid(self):
        from shifts.billing import GatewayEvent
        from shifts.services import apply_billing_event

        t = Tenant("NormStatus")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.TRIALING,
            gateway_subscription_id="sub_norm",
        )
        apply_billing_event(
            GatewayEvent(
                event_id="evt_unpaid",
                type="customer.subscription.updated",
                organization_id=None,
                new_status="unpaid",
                current_period_end=None,
                gateway_subscription_id="sub_norm",
            )
        )
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubscriptionStatus.PAST_DUE)


class OrgOwnerBillingTests(TestCase):
    def test_organization_membership_owner_reaches_billing(self):
        from shifts.models import OrganizationMembership

        t = Tenant("OrgOwnerBill")
        owner = make_user("orgowner@x.com", email="orgowner@x.com")
        OrganizationMembership.objects.create(
            organization=t.org,
            user=owner,
            capability_tier=CapabilityTier.OWNER,
        )
        self.client.force_login(owner)
        response = self.client.get(reverse("billing"))
        self.assertEqual(response.status_code, 200)


class Round3PastDueGraceTests(TestCase):
    def test_past_due_without_period_end_blocks(self):
        t = Tenant("PastDueNull")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.PAST_DUE,
            current_period_end=None,
        )
        self.assertTrue(sub.is_blocking())


class Round3MultiOrgBillingTests(TestCase):
    def test_multi_org_owner_must_pick_organization(self):
        a = Tenant("MultiOrgA")
        b = Tenant("MultiOrgB")
        owner = a.member("multiowner@x.com", CapabilityTier.OWNER)
        Membership.objects.create(
            organization=b.org,
            user=owner,
            location=b.location,
            capability_tier=CapabilityTier.OWNER,
        )
        self.client.force_login(owner)
        response = self.client.get(reverse("billing"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose a restaurant")
        response = self.client.get(f"{reverse('billing')}?organization={b.org.id}")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, b.org.name)


class Round3PaywallNonOwnerTests(TestCase):
    def test_staff_sees_paywall_not_billing_404(self):
        t = Tenant("PaywallStaff")
        staff = t.member("staff@paywall.com", CapabilityTier.STAFF)
        Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.CANCELED,
            canceled_at=timezone.now(),
        )
        self.client.force_login(staff)
        response = self.client.get(
            reverse("shift_dashboard_location", kwargs={"location_id": t.location.id})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ask an owner")
        self.assertNotContains(response, "Go to billing")


class Round3ClientIpTests(TestCase):
    @override_settings(NUM_PROXIES=1)
    def test_short_xff_chain_falls_back_to_remote_addr(self):
        from django.test import RequestFactory

        from shifts.client_ip import client_ip

        request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="1.2.3.4")
        request.META["REMOTE_ADDR"] = "10.0.0.1"
        self.assertEqual(client_ip(request), "10.0.0.1")

    @override_settings(NUM_PROXIES=1)
    def test_appended_proxy_chain_uses_client(self):
        from django.test import RequestFactory

        from shifts.client_ip import client_ip

        request = RequestFactory().get(
            "/", HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.1"
        )
        request.META["REMOTE_ADDR"] = "10.0.0.1"
        self.assertEqual(client_ip(request), "1.2.3.4")


class Round3BillableSeatsTests(TestCase):
    def test_org_and_region_grants_count_as_seats(self):
        from shifts.models import OrganizationMembership
        from shifts.services import billable_seats

        t = Tenant("SeatGrants")
        t.member("loc@seats.com", CapabilityTier.OWNER)
        region = Region.objects.create(organization=t.org, name="North")
        t.location.region = region
        t.location.save(update_fields=["region"])
        area = make_user("area@seats.com", email="area@seats.com")
        RegionMembership.objects.create(
            region=region, user=area, capability_tier=CapabilityTier.MANAGER
        )
        org_user = make_user("org@seats.com", email="org@seats.com")
        OrganizationMembership.objects.create(
            organization=t.org, user=org_user, capability_tier=CapabilityTier.OWNER
        )
        # location owner + region manager + org owner
        self.assertEqual(billable_seats(t.org), 3)


class Round3CheckoutPaymentStatusTests(TestCase):
    def test_unpaid_checkout_session_does_not_activate(self):
        """StripeGateway maps unpaid checkout.session.completed to no status."""
        from shifts.billing import StripeGateway

        gw = StripeGateway.__new__(StripeGateway)
        # Exercise the mapping logic via a tiny stub of construct_event shape.
        # We call the private helpers indirectly by patching the client.
        event = {
            "id": "evt_checkout_unpaid",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "object": "checkout.session",
                    "payment_status": "unpaid",
                    "status": "complete",
                    "metadata": {"organization_id": "1"},
                    "customer": "cus_x",
                    "subscription": "sub_x",
                }
            },
        }

        class _Stripe:
            class Webhook:
                @staticmethod
                def construct_event(body, signature, secret):
                    return event

            class Customer:
                @staticmethod
                def retrieve(cid):
                    return {"metadata": {}}

        with patch.object(StripeGateway, "_client", return_value=_Stripe()):
            with override_settings(STRIPE_WEBHOOK_SECRET="whsec_test"):
                parsed = StripeGateway().parse_webhook(body=b"{}", signature="sig")
        self.assertIsNone(parsed.new_status)


class Round3HandoffWebhookRecipientTests(TestCase):
    def test_webhook_ignores_post_recipient(self):
        from shifts.enums import IntegrationStatus
        from shifts.models import HandoffPacket, IntegrationConnection
        from shifts.services import freeze_handoff_packet

        from shifts.enums import ShiftState

        t = Tenant("HandoffHook")
        manager = t.member("mgr@hook.com", CapabilityTier.MANAGER)
        IntegrationConnection.objects.create(
            organization=t.org,
            location=t.location,
            provider="webhook",
            status=IntegrationStatus.CONFIGURED,
            config={"url": "https://hooks.example.com/real"},
        )
        t.shift.state = ShiftState.CLOSED
        t.shift.save(update_fields=["state", "updated_at"])
        packet = freeze_handoff_packet(t.shift, actor=manager)
        self.client.force_login(manager)
        with patch("shifts.views.queue_handoff_dispatch") as queue:
            response = self.client.post(
                reverse("send_handoff", kwargs={"shift_id": t.shift.id}),
                {"channel": "webhook", "recipient": "https://evil.example/steal"},
            )
        self.assertEqual(response.status_code, 302)
        queue.assert_called_once()
        self.assertEqual(queue.call_args.kwargs["recipient"], "https://hooks.example.com/real")
        self.assertTrue(HandoffPacket.objects.filter(pk=packet.pk).exists())


class Round3ErasureRequestTests(TestCase):
    def test_owner_can_request_erasure(self):
        from shifts.models import SupportAction

        t = Tenant("EraseMe")
        owner = t.member("owner@erase.com", CapabilityTier.OWNER)
        self.client.force_login(owner)
        response = self.client.post(
            reverse("tenant_erase_request"),
            {"organization_id": t.org.id, "reason": "Closing the restaurant"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            SupportAction.objects.filter(
                organization=t.org, action="tenant_erasure_requested"
            ).exists()
        )


class Round3ExportCoverageTests(TestCase):
    def test_export_includes_evidence_and_billing(self):
        from shifts.services import export_tenant

        t = Tenant("ExportWide")
        Subscription.objects.create(
            organization=t.org, plan="pro", status=SubscriptionStatus.ACTIVE
        )
        data = export_tenant(t.org)
        self.assertIn("evidence", data)
        self.assertIn("handoffs", data)
        self.assertIn("invoices", data)
        self.assertIn("subscription", data)
        self.assertIn("notifications", data)
        self.assertIn("payments", data)
        self.assertIn("api_tokens", data)


class Round4TrialBlockingTests(TestCase):
    def test_trialing_without_end_blocks(self):
        t = Tenant("TrialNull")
        sub = Subscription.objects.create(
            organization=t.org, plan="pro", status=SubscriptionStatus.TRIALING
        )
        self.assertTrue(sub.is_blocking())


class Round4InvoicePaidCanceledTests(TestCase):
    def test_invoice_paid_does_not_resurrect_canceled(self):
        from shifts.billing import GatewayEvent
        from shifts.services import apply_billing_event

        t = Tenant("NoResurrect")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.CANCELED,
            canceled_at=timezone.now(),
            gateway_subscription_id="sub_dead",
        )
        apply_billing_event(
            GatewayEvent(
                event_id="evt_paid_after_cancel",
                type="invoice.paid",
                organization_id=t.org.id,
                new_status="active",
                current_period_end=None,
                gateway_subscription_id="sub_dead",
            )
        )
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubscriptionStatus.CANCELED)


class Round4EmptyEventIdTests(TestCase):
    def test_empty_event_id_rejected(self):
        from shifts.billing import BillingError, GatewayEvent
        from shifts.services import apply_billing_event

        with self.assertRaises(BillingError):
            apply_billing_event(
                GatewayEvent(
                    event_id="",
                    type="customer.subscription.updated",
                    organization_id=1,
                    new_status="active",
                    current_period_end=None,
                )
            )


class Round4OfflineEntitlementTests(TestCase):
    def test_offline_replay_blocked_when_canceled(self):
        self.t = Tenant("OfflinePaywall")
        self.owner = self.t.member("owner@offline.com", CapabilityTier.OWNER)
        self.t.item("Wipe")
        materialize_shift_tasks(self.t.shift)
        Subscription.objects.create(
            organization=self.t.org,
            plan="pro",
            status=SubscriptionStatus.CANCELED,
            canceled_at=timezone.now(),
        )
        task = self.t.shift.tasks.first()
        self.client.force_login(self.owner)
        response = self.client.post(
            "/api/v1/offline/replay/",
            data={
                "mutations": [
                    {
                        "idempotency_key": "k1",
                        "action": "start",
                        "task_id": task.id,
                        "location_id": self.t.location.id,
                    }
                ]
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 402)


class Round4OutboxStatusTests(TestCase):
    def test_configured_webhook_receives_outbox(self):
        from shifts.enums import IntegrationStatus
        from shifts.models import IntegrationConnection, OutboxEvent
        from shifts.services import publish_outbox_event

        t = Tenant("OutboxCfg")
        hook = IntegrationConnection.objects.create(
            organization=t.org,
            location=t.location,
            provider="webhook",
            status=IntegrationStatus.CONFIGURED,
            config={"url": "https://hooks.example.com/out"},
        )
        hook.set_secrets({"signing_secret": "shh"})
        hook.save()
        event = OutboxEvent.objects.create(
            organization=t.org,
            event_type="test.ping",
            payload={"ok": True},
        )
        with patch("shifts.webhooks.deliver", return_value=200) as deliver:
            n = publish_outbox_event(event)
        self.assertEqual(n, 1)
        deliver.assert_called_once()


class Round4OffboardTests(TestCase):
    def test_manager_can_offboard_staff(self):
        t = Tenant("OffboardUI")
        manager = t.member("mgr@off.com", CapabilityTier.MANAGER)
        staff = t.member("staff@off.com", CapabilityTier.STAFF)
        membership = Membership.objects.get(user=staff, location=t.location)
        self.client.force_login(manager)
        response = self.client.post(reverse("team_offboard", kwargs={"membership_id": membership.id}))
        self.assertEqual(response.status_code, 302)
        membership.refresh_from_db()
        self.assertFalse(membership.is_active)
