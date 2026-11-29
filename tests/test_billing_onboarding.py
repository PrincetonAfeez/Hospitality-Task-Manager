"""Billing & self-serve onboarding — module 7 (independent restaurant)."""
from __future__ import annotations

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from shifts.billing import sign_fake_webhook
from shifts.enums import CapabilityTier, SubscriptionStatus
from shifts.models import (
    Membership,
    Organization,
    Shift,
    Subscription,
    TaskInstance,
)
from shifts.services import (
    activate_subscription,
    cancel_subscription,
    signup_restaurant,
    start_subscription_trial,
    subscription_for,
)
from tests.factories import Tenant


class SignupTests(TestCase):
    def test_signup_stands_up_a_working_restaurant(self):
        owner, org, location = signup_restaurant(
            email="chef@bistro.com", password="ferment-2026-xyz",
            restaurant_name="Corner Bistro", timezone_name="America/New_York",
            owner_name="Sam",
        )
        self.assertEqual(location.timezone, "America/New_York")
        membership = Membership.objects.get(user=owner, location=location)
        self.assertEqual(membership.capability_tier, CapabilityTier.OWNER)
        # Starter content: a shift with materialized tasks so the dashboard works.
        shift = Shift.objects.get(location=location)
        self.assertEqual(TaskInstance.objects.filter(shift=shift).count(), 5)
        # A trialing subscription exists.
        self.assertEqual(subscription_for(org).status, SubscriptionStatus.TRIALING)

    def test_signup_is_atomic_on_a_duplicate_email(self):
        get_user_model().objects.create_user("taken@x.com", password="pw-12345678")
        before = Organization.objects.count()
        from shifts.models import DomainError

        with self.assertRaises(DomainError):
            signup_restaurant(
                email="taken@x.com", password="ferment-2026-xyz",
                restaurant_name="Ghost", timezone_name="America/Chicago",
            )
        self.assertEqual(Organization.objects.count(), before)

    def test_duplicate_restaurant_names_are_disambiguated(self):
        signup_restaurant(email="a@x.com", password="ferment-2026-xyz",
                          restaurant_name="Joe's", timezone_name="America/Chicago")
        signup_restaurant(email="b@x.com", password="ferment-2026-xyz",
                          restaurant_name="Joe's", timezone_name="America/Chicago")
        self.assertEqual(Organization.objects.filter(name__startswith="Joe's").count(), 2)

    def test_signup_over_http_logs_the_owner_in(self):
        response = self.client.post(
            "/signup/",
            {"restaurant_name": "Web Grill", "email": "web@grill.com",
             "password": "ferment-2026-xyz", "timezone_name": "America/Los_Angeles"},
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        # Now authenticated: the dashboard loads.
        dash = self.client.get("/")
        self.assertEqual(dash.status_code, 200)

    def test_weak_password_is_rejected(self):
        response = self.client.post(
            "/signup/",
            {"restaurant_name": "X", "email": "weak@x.com",
             "password": "123", "timezone_name": "America/Los_Angeles"},
        )
        self.assertEqual(response.status_code, 200)  # re-rendered with errors
        self.assertFalse(get_user_model().objects.filter(username="weak@x.com").exists())


class SubscriptionLifecycleTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Sub Co")

    def test_trial_then_activate_then_cancel(self):
        sub = start_subscription_trial(self.org, email="o@x.com")
        self.assertEqual(sub.status, SubscriptionStatus.TRIALING)
        self.assertFalse(sub.is_blocking())
        self.assertGreater(sub.trial_days_left(), 0)

        activate_subscription(sub)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubscriptionStatus.ACTIVE)
        self.assertFalse(sub.is_blocking())

        cancel_subscription(sub)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SubscriptionStatus.CANCELED)
        self.assertTrue(sub.is_blocking())

    def test_an_expired_trial_blocks(self):
        sub = start_subscription_trial(self.org, email="o@x.com")
        Subscription.objects.filter(pk=sub.pk).update(
            trial_ends_at=timezone.now() - timedelta(days=1)
        )
        sub.refresh_from_db()
        self.assertTrue(sub.is_blocking())

    def test_past_due_has_a_grace_period(self):
        sub = start_subscription_trial(self.org, email="o@x.com")
        Subscription.objects.filter(pk=sub.pk).update(
            status=SubscriptionStatus.PAST_DUE,
            current_period_end=timezone.now() - timedelta(days=2),
        )
        sub.refresh_from_db()
        self.assertFalse(sub.is_blocking())  # within 7-day grace
        Subscription.objects.filter(pk=sub.pk).update(
            current_period_end=timezone.now() - timedelta(days=10)
        )
        sub.refresh_from_db()
        self.assertTrue(sub.is_blocking())  # grace exhausted


class EntitlementGateTests(TestCase):
    """The paywall must gate only orgs that actually have a subscription."""

    def test_a_tenant_without_a_subscription_is_never_gated(self):
        # The factory creates no Subscription -- the 300+ existing tests rely on
        # this staying ungated.
        t = Tenant("NoSub")
        t.member("mgr@x.com", CapabilityTier.MANAGER)
        t.item("Task")
        from shifts.services import materialize_shift_tasks

        materialize_shift_tasks(t.shift)
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_a_canceled_subscription_shows_the_paywall(self):
        owner, org, location = signup_restaurant(
            email="chef@x.com", password="ferment-2026-xyz",
            restaurant_name="Paywalled", timezone_name="America/Los_Angeles",
        )
        cancel_subscription(subscription_for(org))
        self.assertTrue(self.client.login(username="chef@x.com", password="ferment-2026-xyz"))
        response = self.client.get("/")
        self.assertContains(response, "trial has ended")

    def test_a_trialing_subscription_shows_a_banner_not_a_paywall(self):
        signup_restaurant(
            email="chef@x.com", password="ferment-2026-xyz",
            restaurant_name="Trialing", timezone_name="America/Los_Angeles",
        )
        self.assertTrue(self.client.login(username="chef@x.com", password="ferment-2026-xyz"))
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Free trial")


class BillingPageTests(TestCase):
    def setUp(self):
        self.owner, self.org, self.location = signup_restaurant(
            email="chef@x.com", password="ferment-2026-xyz",
            restaurant_name="Billing Bistro", timezone_name="America/Los_Angeles",
        )

    def test_billing_page_renders(self):
        self.assertTrue(self.client.login(username="chef@x.com", password="ferment-2026-xyz"))
        response = self.client.get("/billing/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Trialing")

    def test_checkout_then_success_activates(self):
        self.assertTrue(self.client.login(username="chef@x.com", password="ferment-2026-xyz"))
        checkout = self.client.post("/billing/checkout/")
        self.assertEqual(checkout.status_code, 302)  # redirect to (fake) checkout url
        # The fake gateway routes checkout straight to the success handler.
        self.client.get("/billing/success/")
        self.assertEqual(subscription_for(self.org).status, SubscriptionStatus.ACTIVE)

    def test_cancel_over_http(self):
        activate_subscription(subscription_for(self.org))
        self.assertTrue(self.client.login(username="chef@x.com", password="ferment-2026-xyz"))
        self.client.post("/billing/cancel/")
        self.assertEqual(subscription_for(self.org).status, SubscriptionStatus.CANCELED)

    def test_a_non_owner_cannot_reach_billing(self):
        staff = get_user_model().objects.create_user("staff@x.com", password="floor-pass-9871")
        Membership.objects.create(
            organization=self.org, user=staff, location=self.location,
            capability_tier=CapabilityTier.STAFF,
        )
        self.assertTrue(self.client.login(username="staff@x.com", password="floor-pass-9871"))
        self.assertEqual(self.client.get("/billing/").status_code, 404)


class WebhookTests(TestCase):
    def setUp(self):
        self.owner, self.org, self.location = signup_restaurant(
            email="chef@x.com", password="ferment-2026-xyz",
            restaurant_name="Hook Bistro", timezone_name="America/Los_Angeles",
        )

    def _post(self, payload):
        body = json.dumps(payload).encode()
        return self.client.post(
            "/billing/webhook/", data=body, content_type="application/json",
            HTTP_X_SIGNATURE=sign_fake_webhook(body),
        )

    def test_a_valid_webhook_updates_status(self):
        response = self._post(
            {"id": "evt_1", "type": "customer.subscription.updated",
             "organization_id": self.org.id, "status": "canceled"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(subscription_for(self.org).status, SubscriptionStatus.CANCELED)

    def test_a_bad_signature_is_rejected(self):
        body = json.dumps({"id": "evt_2", "type": "x", "organization_id": self.org.id}).encode()
        response = self.client.post(
            "/billing/webhook/", data=body, content_type="application/json",
            HTTP_X_SIGNATURE="wrong",
        )
        self.assertEqual(response.status_code, 400)

    def test_webhooks_are_idempotent(self):
        payload = {"id": "evt_3", "type": "customer.subscription.updated",
                   "organization_id": self.org.id, "status": "past_due"}
        self._post(payload)
        self._post(payload)  # replayed
        from shifts.models import BillingEvent

        self.assertEqual(BillingEvent.objects.filter(gateway_event_id="evt_3").count(), 1)
