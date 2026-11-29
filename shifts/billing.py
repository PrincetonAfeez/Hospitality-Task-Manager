"""Billing gateway adapter.

The subscription lifecycle is expressed against a small gateway interface so the
whole flow -- signup, trial, checkout, cancel, webhook -- runs end to end in dev
and tests through ``FakeGateway`` without a Stripe account, and swaps to a real
``StripeGateway`` when keys are configured (``BILLING_GATEWAY=stripe``).

Only the interface below is used elsewhere; nothing outside this module imports
``stripe`` or knows the provider.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass

from django.conf import settings
from django.utils import timezone


class BillingError(Exception):
    """A gateway operation failed (bad config, declined card, bad signature)."""


@dataclass(frozen=True)
class GatewaySubscription:
    subscription_id: str
    customer_id: str
    status: str  # matches SubscriptionStatus values
    trial_ends_at: object | None
    current_period_end: object | None


@dataclass(frozen=True)
class GatewayEvent:
    event_id: str
    type: str
    organization_id: int | None
    new_status: str | None
    current_period_end: object | None
    gateway_subscription_id: str | None = None
    gateway_customer_id: str | None = None
    trial_ends_at: object | None = None


@dataclass(frozen=True)
class ChargeResult:
    succeeded: bool
    brand: str
    last4: str
    failure_reason: str = ""


#: Simulated decline triggers, keyed on the card number's last four. Mirrors the
#: idea of a provider's test cards so the whole failure path -- decline, retry,
#: dunning, cancellation -- is exercisable without real money moving.
FAKE_DECLINE_CARDS = {
    "0002": "card_declined",
    "0341": "insufficient_funds",
    "0069": "expired_card",
}


def parse_card(raw_number: str) -> tuple[str, str]:
    """Return ``(brand, last4)`` for a card number, or raise on an obviously
    invalid one. Brand is inferred from the leading digit; this is a simulation,
    not a real BIN lookup."""
    digits = "".join(ch for ch in (raw_number or "") if ch.isdigit())
    if not (12 <= len(digits) <= 19):
        raise BillingError("Enter a valid card number.")
    brand = {"4": "visa", "5": "mastercard", "3": "amex", "6": "discover"}.get(
        digits[0], "card"
    )
    return brand, digits[-4:]


def stripe_price_id_for_plan(plan_code: str) -> str:
    """Resolve a catalog plan code to a Stripe Price id."""
    mapping = {
        "starter": getattr(settings, "STRIPE_PRICE_ID_STARTER", "") or settings.STRIPE_PRICE_ID,
        "pro": getattr(settings, "STRIPE_PRICE_ID_PRO", "") or settings.STRIPE_PRICE_ID,
    }
    return mapping.get(plan_code, "") or settings.STRIPE_PRICE_ID


class BaseGateway:
    def create_customer(self, *, organization, email: str) -> str:  # pragma: no cover
        raise NotImplementedError

    def start_trial(self, *, customer_id: str, plan: str, organization=None) -> GatewaySubscription:  # pragma: no cover
        raise NotImplementedError

    def create_checkout_url(self, *, subscription, success_url: str, cancel_url: str, quantity: int = 1) -> str:  # pragma: no cover
        raise NotImplementedError

    def cancel(self, *, subscription_id: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def parse_webhook(self, *, body: bytes, signature: str) -> GatewayEvent:  # pragma: no cover
        raise NotImplementedError

    def charge(self, *, customer_id: str, amount_cents: int, card_last4: str) -> ChargeResult:  # pragma: no cover
        raise NotImplementedError

    def update_subscription_plan(self, *, subscription_id: str, plan_code: str, quantity: int | None = None) -> None:  # pragma: no cover
        return None

    def update_subscription_quantity(self, *, subscription_id: str, quantity: int) -> None:  # pragma: no cover
        return None


class FakeGateway(BaseGateway):
    """A self-contained gateway for dev and tests. Deterministic, no network.

    Checkout returns an in-app URL that activates the subscription on GET, so the
    upgrade flow is exercisable without Stripe. Webhooks are plain JSON with an
    HMAC over a shared dev secret so signature handling is still tested.
    """

    def create_customer(self, *, organization, email: str) -> str:
        return f"cus_fake_{organization.pk}"

    def start_trial(self, *, customer_id: str, plan: str, organization=None) -> GatewaySubscription:
        now = timezone.now()
        from datetime import timedelta

        trial_days = settings.BILLING_TRIAL_DAYS
        return GatewaySubscription(
            subscription_id=f"sub_fake_{customer_id}",
            customer_id=customer_id,
            status="trialing",
            trial_ends_at=now + timedelta(days=trial_days),
            current_period_end=now + timedelta(days=trial_days),
        )

    def create_checkout_url(self, *, subscription, success_url: str, cancel_url: str, quantity: int = 1) -> str:
        # Land on the in-app success handler, which activates the subscription.
        return success_url

    def cancel(self, *, subscription_id: str) -> None:
        return None

    def charge(self, *, customer_id: str, amount_cents: int, card_last4: str) -> ChargeResult:
        """Deterministically approve or decline a simulated charge against a
        stored card token (its last four).

        Specific tails decline (see ``FAKE_DECLINE_CARDS``); everything else
        approves. A *decline* is a normal, non-exceptional result the caller
        must handle (it drives dunning), not an error."""
        reason = FAKE_DECLINE_CARDS.get(card_last4, "")
        return ChargeResult(
            succeeded=not reason, brand="", last4=card_last4, failure_reason=reason
        )

    def parse_webhook(self, *, body: bytes, signature: str) -> GatewayEvent:
        expected = hmac.new(
            settings.BILLING_WEBHOOK_SECRET.encode(), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature or ""):
            raise BillingError("Invalid webhook signature.")
        data = json.loads(body.decode())
        event_id = str(data.get("id", "") or "").strip()
        if not event_id:
            raise BillingError("Webhook event id is required.")
        return GatewayEvent(
            event_id=event_id,
            type=data.get("type", ""),
            organization_id=data.get("organization_id"),
            new_status=data.get("status"),
            current_period_end=None,
            gateway_subscription_id=data.get("subscription_id"),
            gateway_customer_id=data.get("customer_id"),
            trial_ends_at=None,
        )


class StripeGateway(BaseGateway):
    """Real Stripe integration. Stripe Billing owns invoices and dunning;

    local Invoice/Payment rows are not charged through ``charge()``."""

    def _client(self):
        try:
            import stripe
        except ImportError as exc:
            raise BillingError("The 'stripe' package is required for BILLING_GATEWAY=stripe.") from exc
        stripe.api_key = settings.STRIPE_SECRET_KEY
        if not stripe.api_key:
            raise BillingError("STRIPE_SECRET_KEY is not set.")
        return stripe

    def create_customer(self, *, organization, email: str) -> str:
        stripe = self._client()
        customer = stripe.Customer.create(
            email=email,
            name=organization.name,
            metadata={"organization_id": str(organization.pk)},
        )
        return customer.id

    def start_trial(self, *, customer_id: str, plan: str, organization=None) -> GatewaySubscription:
        """Record a local trial only — Checkout creates the Stripe subscription.

        Creating a Stripe Subscription here and again in Checkout produced
        orphan trial subs; Stripe is the source of truth after checkout.
        """
        now = timezone.now()
        from datetime import timedelta

        trial_days = settings.BILLING_TRIAL_DAYS
        return GatewaySubscription(
            subscription_id="",
            customer_id=customer_id,
            status="trialing",
            trial_ends_at=now + timedelta(days=trial_days),
            current_period_end=now + timedelta(days=trial_days),
        )

    def create_checkout_url(self, *, subscription, success_url: str, cancel_url: str, quantity: int = 1) -> str:
        stripe = self._client()
        price = stripe_price_id_for_plan(subscription.plan)
        if not price:
            raise BillingError("No Stripe price configured for this plan.")
        trial_days = None
        if subscription.trial_ends_at and subscription.trial_ends_at > timezone.now():
            trial_days = max(1, (subscription.trial_ends_at - timezone.now()).days)
        qty = max(1, int(quantity or 1))
        session_kwargs = {
            "mode": "subscription",
            "customer": subscription.gateway_customer_id,
            "line_items": [{"price": price, "quantity": qty}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": str(subscription.organization_id),
            "subscription_data": {
                "metadata": {"organization_id": str(subscription.organization_id)},
            },
            "metadata": {"organization_id": str(subscription.organization_id)},
        }
        if trial_days:
            session_kwargs["subscription_data"]["trial_period_days"] = trial_days
        session = stripe.checkout.Session.create(**session_kwargs)
        return session.url

    def cancel(self, *, subscription_id: str) -> None:
        if not subscription_id:
            return
        stripe = self._client()
        stripe.Subscription.delete(subscription_id)

    def charge(self, *, customer_id: str, amount_cents: int, card_last4: str) -> ChargeResult:
        raise BillingError(
            "Direct charge is not supported with the Stripe gateway; Stripe Billing owns collection."
        )

    def update_subscription_plan(self, *, subscription_id: str, plan_code: str, quantity: int | None = None) -> None:
        if not subscription_id:
            return
        stripe = self._client()
        price = stripe_price_id_for_plan(plan_code)
        if not price:
            raise BillingError("No Stripe price configured for this plan.")
        sub = stripe.Subscription.retrieve(subscription_id)
        item_id = sub["items"]["data"][0]["id"]
        item = {"id": item_id, "price": price}
        if quantity is not None:
            item["quantity"] = max(1, int(quantity))
        stripe.Subscription.modify(
            subscription_id,
            items=[item],
            metadata={"organization_id": sub.get("metadata", {}).get("organization_id", "")},
            proration_behavior="create_prorations",
        )

    def update_subscription_quantity(self, *, subscription_id: str, quantity: int) -> None:
        if not subscription_id:
            return
        stripe = self._client()
        sub = stripe.Subscription.retrieve(subscription_id)
        item_id = sub["items"]["data"][0]["id"]
        stripe.Subscription.modify(
            subscription_id,
            items=[{"id": item_id, "quantity": max(1, int(quantity))}],
            proration_behavior="create_prorations",
        )

    def parse_webhook(self, *, body: bytes, signature: str) -> GatewayEvent:
        stripe = self._client()
        try:
            event = stripe.Webhook.construct_event(
                body, signature, settings.STRIPE_WEBHOOK_SECRET
            )
        except Exception as exc:
            raise BillingError(f"Webhook verification failed: {exc}") from exc
        obj = event["data"]["object"]
        raw_status = obj.get("status")
        # Only statuses our Subscription model understands. Stripe-native
        # values (incomplete, unpaid, paused, …) map to past_due/canceled so
        # is_blocking() never treats them as an open door.
        allowed = {"trialing", "active", "past_due", "canceled"}
        mapped_sub_status = {
            "trialing": "trialing",
            "active": "active",
            "past_due": "past_due",
            "canceled": "canceled",
            "unpaid": "past_due",
            "incomplete": "past_due",
            "incomplete_expired": "canceled",
            "paused": "past_due",
        }.get(raw_status or "", "past_due" if raw_status else None)
        if mapped_sub_status and mapped_sub_status not in allowed:
            mapped_sub_status = "past_due"
        event_type = event["type"]
        event_id = str(event.get("id") or "").strip()
        if not event_id:
            raise BillingError("Webhook event id is required.")
        status_map = {
            "customer.subscription.deleted": "canceled",
            "invoice.payment_failed": "past_due",
            "customer.subscription.updated": mapped_sub_status,
            "customer.subscription.created": mapped_sub_status,
            # invoice.paid must not unilaterally resurrect canceled tenants;
            # apply_billing_event only promotes from past_due/trialing.
            "invoice.paid": "active",
        }
        new_status = status_map.get(event_type)
        if event_type == "checkout.session.completed":
            # Session completion alone is not payment. Unlock only when Stripe
            # reports the session as paid (or no payment was required, e.g. trial).
            payment_status = (obj.get("payment_status") or "").lower()
            if payment_status == "paid":
                new_status = "active"
            elif payment_status == "no_payment_required":
                new_status = "trialing"
            else:
                new_status = None
        org_id = _stripe_organization_id(obj, stripe)
        sub_id = _stripe_subscription_id(obj)
        customer_id = obj.get("customer") if isinstance(obj.get("customer"), str) else None
        if not customer_id and isinstance(obj.get("customer"), dict):
            customer_id = obj["customer"].get("id")
        trial_end = _ts(obj.get("trial_end")) if obj.get("object") == "subscription" else None
        return GatewayEvent(
            event_id=event_id,
            type=event_type,
            organization_id=org_id,
            new_status=new_status,
            current_period_end=_stripe_period_end(obj),
            gateway_subscription_id=sub_id,
            gateway_customer_id=customer_id,
            trial_ends_at=trial_end,
        )


def _stripe_organization_id(obj, stripe) -> int | None:
    meta = obj.get("metadata") or {}
    raw = meta.get("organization_id")
    if raw is not None and str(raw).isdigit():
        return int(raw)
    # Checkout session
    if obj.get("client_reference_id") and str(obj["client_reference_id"]).isdigit():
        return int(obj["client_reference_id"])
    # Subscription nested under invoice
    details = obj.get("subscription_details") or {}
    nested = (details.get("metadata") or {}).get("organization_id")
    if nested is not None and str(nested).isdigit():
        return int(nested)
    customer = obj.get("customer")
    customer_id = customer if isinstance(customer, str) else (customer or {}).get("id")
    if customer_id:
        try:
            cust = stripe.Customer.retrieve(customer_id)
            cmeta = cust.get("metadata") or {}
            if cmeta.get("organization_id") and str(cmeta["organization_id"]).isdigit():
                return int(cmeta["organization_id"])
        except Exception:  # noqa: BLE001
            pass
    return None


def _stripe_subscription_id(obj) -> str | None:
    if obj.get("object") == "subscription":
        return obj.get("id")
    sub = obj.get("subscription")
    if isinstance(sub, str):
        return sub
    if isinstance(sub, dict):
        return sub.get("id")
    return None


def _ts(epoch):  # pragma: no cover - Stripe-only helper
    if not epoch:
        return None
    from datetime import datetime, timezone as dt_tz

    return datetime.fromtimestamp(epoch, tz=dt_tz.utc)


def _stripe_period_end(obj):  # pragma: no cover - Stripe-only helper
    """Resolve period end from subscription or invoice-shaped Stripe objects."""
    end = obj.get("current_period_end") or obj.get("period_end")
    if end:
        return _ts(end)
    lines = (obj.get("lines") or {}).get("data") or []
    if lines:
        period = lines[0].get("period") or {}
        if period.get("end"):
            return _ts(period["end"])
    return None


def get_gateway() -> BaseGateway:
    if getattr(settings, "BILLING_GATEWAY", "fake") == "stripe":
        return StripeGateway()
    return FakeGateway()


def uses_fake_gateway() -> bool:
    return getattr(settings, "BILLING_GATEWAY", "fake") != "stripe"


def sign_fake_webhook(body: bytes) -> str:
    """Helper for tests / local tooling to sign a FakeGateway webhook body."""
    return hmac.new(settings.BILLING_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
