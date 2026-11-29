"""Billing monetization — module 9 (plans, seats, metering, simulated pay, dunning)."""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.utils import timezone

from shifts.billing import BillingError
from shifts.enums import CapabilityTier, InvoiceStatus, SubscriptionStatus
from shifts.models import Invoice, Membership, Payment, Plan, Subscription
from shifts.services import (
    attach_payment_method,
    billable_seats,
    change_plan,
    close_billing_periods,
    pay_now,
    run_dunning,
    signup_restaurant,
    subscription_amount_cents,
    subscription_for,
)

GOOD_CARD = "4242424242424242"
DECLINE_CARD = "4000000000000002"  # last four 0002 -> declined

class PlanPricingTests(TestCase):
    def test_metered_plan_charges_per_seat_over_the_allotment(self):
        # Seed migration 0013 ships Starter as $29 + $3/seat over 3 included.
        plan = Plan.objects.get(code="starter")
        self.assertEqual(plan.price_cents(2), 2900)   # within included
        self.assertEqual(plan.price_cents(3), 2900)   # exactly included
        self.assertEqual(plan.price_cents(5), 3500)   # 2 seats over @ $3

    def test_flat_plan_ignores_seats(self):
        pro = Plan.objects.get(code="pro")
        self.assertEqual(pro.price_cents(1), 4900)
        self.assertEqual(pro.price_cents(50), 4900)


class SeatMeteringTests(TestCase):
    def setUp(self):
        self.owner, self.org, self.location = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Metered", timezone_name="America/Los_Angeles",
        )

    def test_billable_seats_counts_distinct_active_members(self):
        self.assertEqual(billable_seats(self.org), 1)  # the owner
        staff = get_user_model().objects.create_user("cook@x.com", password="pw-123456789")
        Membership.objects.create(
            organization=self.org, user=staff, location=self.location,
            capability_tier=CapabilityTier.STAFF,
        )
        self.assertEqual(billable_seats(self.org), 2)

    def test_amount_follows_the_plan(self):
        sub = subscription_for(self.org)  # defaults to "pro" (flat $49)
        self.assertEqual(subscription_amount_cents(sub), 4900)
        change_plan(sub, plan_code="starter")
        self.assertEqual(subscription_amount_cents(sub), 2900)  # 1 seat, within allotment


class PaymentMethodTests(TestCase):
    def setUp(self):
        _, self.org, _ = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Cards", timezone_name="America/Los_Angeles",
        )
        self.sub = subscription_for(self.org)

    def test_attaching_a_card_stores_only_brand_and_last_four(self):
        attach_payment_method(self.sub, card_number=GOOD_CARD)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.card_brand, "visa")
        self.assertEqual(self.sub.card_last4, "4242")

    def test_an_invalid_card_is_rejected(self):
        with self.assertRaises(BillingError):
            attach_payment_method(self.sub, card_number="123")


class ChargeTests(TestCase):
    def setUp(self):
        _, self.org, _ = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Charge", timezone_name="America/Los_Angeles",
        )
        self.sub = subscription_for(self.org)

    def test_pay_now_activates_on_a_good_card(self):
        invoice = pay_now(self.sub, card_number=GOOD_CARD)
        self.assertEqual(invoice.status, InvoiceStatus.PAID)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.ACTIVE)
        self.assertEqual(self.sub.current_period_end, invoice.period_end)
        self.assertEqual(self.sub.dunning_attempts, 0)

    def test_paying_an_active_subscription_again_does_not_double_charge(self):
        pay_now(self.sub, card_number=GOOD_CARD)  # -> ACTIVE, one paid invoice
        invoices_before = Invoice.objects.filter(subscription=self.sub).count()
        # A double-submitted "Pay" / "Update card" on an active plan.
        pay_now(self.sub, card_number=GOOD_CARD)
        self.assertEqual(Invoice.objects.filter(subscription=self.sub).count(), invoices_before)
        self.assertEqual(
            Payment.objects.filter(invoice__subscription=self.sub, succeeded=True).count(), 1
        )

    def test_a_declined_card_moves_the_subscription_past_due(self):
        invoice = pay_now(self.sub, card_number=DECLINE_CARD)  # does not raise
        self.assertEqual(invoice.status, InvoiceStatus.FAILED)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.PAST_DUE)
        self.assertEqual(self.sub.dunning_attempts, 1)
        self.assertEqual(invoice.payments.first().failure_reason, "card_declined")

    def test_closing_a_lapsed_period_charges_and_advances_it(self):
        pay_now(self.sub, card_number=GOOD_CARD)  # now ACTIVE with a card on file
        Subscription.objects.filter(pk=self.sub.pk).update(
            current_period_end=timezone.now() - timedelta(days=1)
        )
        result = close_billing_periods()
        self.assertEqual(result["charged"], 1)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.ACTIVE)
        self.assertGreater(self.sub.current_period_end, timezone.now())
        self.assertEqual(Invoice.objects.filter(subscription=self.sub, status=InvoiceStatus.PAID).count(), 2)


class DunningTests(TestCase):
    def setUp(self):
        self.owner, self.org, _ = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Dunning", timezone_name="America/Los_Angeles",
        )
        self.sub = subscription_for(self.org)

    def test_dunning_retries_a_recoverable_past_due_subscription(self):
        # A past-due sub whose card now works and an outstanding failed invoice.
        Subscription.objects.filter(pk=self.sub.pk).update(
            status=SubscriptionStatus.PAST_DUE, card_brand="visa", card_last4="4242",
            dunning_attempts=1,
        )
        self.sub.refresh_from_db()
        Invoice.objects.create(
            organization=self.org, subscription=self.sub, plan_code="pro",
            period_start=timezone.now(), period_end=timezone.now() + timedelta(days=30),
            seats=1, amount_cents=4900, status=InvoiceStatus.FAILED,
        )
        result = run_dunning()
        self.assertEqual(result["recovered"], 1)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.ACTIVE)

    def test_dunning_cancels_after_the_attempt_budget_and_emails_the_owner(self):
        Subscription.objects.filter(pk=self.sub.pk).update(
            status=SubscriptionStatus.PAST_DUE, dunning_attempts=3,  # == BILLING_DUNNING_MAX_ATTEMPTS
        )
        result = run_dunning()
        self.assertEqual(result["canceled"], 1)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SubscriptionStatus.CANCELED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("canceled", mail.outbox[0].subject.lower())
        self.assertEqual(mail.outbox[0].to, ["owner@x.com"])

    def test_a_failed_retry_emails_a_dunning_notice(self):
        Subscription.objects.filter(pk=self.sub.pk).update(
            status=SubscriptionStatus.PAST_DUE, card_brand="visa", card_last4="0002",
            dunning_attempts=1,
        )
        self.sub.refresh_from_db()
        Invoice.objects.create(
            organization=self.org, subscription=self.sub, plan_code="pro",
            period_start=timezone.now(), period_end=timezone.now() + timedelta(days=30),
            seats=1, amount_cents=4900, status=InvoiceStatus.FAILED,
        )
        result = run_dunning()
        self.assertEqual(result["retried"], 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Payment failed", mail.outbox[0].subject)


class BillingWebTests(TestCase):
    def setUp(self):
        self.owner, self.org, _ = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Web Bill", timezone_name="America/Los_Angeles",
        )
        self.assertTrue(self.client.login(username="owner@x.com", password="ferment-2026-xyz"))

    def test_billing_page_shows_plans(self):
        response = self.client.get("/billing/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Starter")
        self.assertContains(response, "Pro")

    def test_paying_over_http_activates(self):
        response = self.client.post(
            "/billing/pay/", {"card_number": GOOD_CARD, "exp": "12/30", "cvc": "123"}
        )
        self.assertRedirects(
            response,
            f"/billing/?organization={self.org.id}",
            fetch_redirect_response=False,
        )
        self.assertEqual(subscription_for(self.org).status, SubscriptionStatus.ACTIVE)

    def test_changing_plan_over_http(self):
        self.client.post("/billing/plan/", {"plan_code": "starter"})
        self.assertEqual(subscription_for(self.org).plan, "starter")
