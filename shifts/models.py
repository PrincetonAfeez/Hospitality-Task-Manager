"""Domain models for Shift OS.

The application keeps business rules close to the data, while write orchestration
lives in services. Transition methods validate source state, mutate the record,
and write audit/domain events; callers wrap them in transactions.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from django.utils import timezone

from .enums import (
    ApiScope,
    AuditVerb,
    AvailabilityState,
    CapabilityTier,
    CertificationState,
    ConflictKind,
    CorrectiveActionKind,
    CorrectiveActionSource,
    CorrectiveActionState,
    DispatchChannel,
    EscalationTarget,
    EvidenceKind,
    EvidenceStatus,
    ExportKind,
    ImportSource,
    IncidentCategory,
    IntegrationStatus,
    InvoiceStatus,
    LogCategory,
    NotificationVerb,
    OutboxState,
    Priority,
    RecoveryActionKind,
    ResolutionState,
    RolloutScope,
    RolloutState,
    RolloutTargetState,
    RunState,
    ShiftKind,
    ShiftState,
    SubscriptionStatus,
    TaskPhase,
    TaskState,
    TrainingResourceKind,
    Visibility,
)

USER_MODEL = settings.AUTH_USER_MODEL


class DomainError(Exception):
    """Raised when a guarded domain transition is not legal."""


def require_reason(reason: str) -> str:
    """Normalise an operator-supplied reason, refusing an empty one.

    Module-level rather than a static method on Shift, which TaskInstance was
    reaching across to call purely because Shift happened to be defined first.
    """
    reason = (reason or "").strip()
    if not reason:
        raise DomainError("A reason is required for this action.")
    return reason


def as_time(value) -> time:
    """Coerce a TimeField value that may still be an unsaved string."""
    if isinstance(value, str):
        return time.fromisoformat(value)
    return value


class TimeStamped(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Organization(TimeStamped):
    name = models.CharField(max_length=200, unique=True)
    billing_reference = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self) -> str:
        return self.name


class Plan(TimeStamped):
    """A priced subscription tier in the catalog.

    Pricing is a flat monthly base plus a per-seat charge over an included
    allotment -- enough to express "Starter: $29 + 5 seats" and "Pro: $49 +
    unlimited-ish" without a general metering engine. Amounts are in integer
    cents to keep money exact; a seat is one active member of the restaurant.
    """

    code = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=80)
    base_price_cents = models.PositiveIntegerField(default=0)
    per_seat_cents = models.PositiveIntegerField(default=0)
    included_seats = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["base_price_cents", "name"]

    def __str__(self) -> str:
        return self.name

    def price_cents(self, seats: int) -> int:
        """Total for a billing period at ``seats`` active members."""
        billable = max(0, seats - self.included_seats)
        return self.base_price_cents + billable * self.per_seat_cents

    @property
    def base_price_display(self) -> str:
        return f"${self.base_price_cents / 100:.0f}"

    @property
    def per_seat_display(self) -> str:
        return f"${self.per_seat_cents / 100:.0f}"


class Subscription(TimeStamped):
    """One restaurant's plan and billing state.

    OneToOne with the organization -- for an independent operator, org = one
    restaurant = one subscription. Gating is deliberately opt-in: an org with no
    Subscription row is never blocked, so internal/legacy tenants keep working.
    A self-serve signup always creates one (trialing).
    """

    organization = models.OneToOneField(
        Organization, on_delete=models.CASCADE, related_name="subscription"
    )
    plan = models.CharField(max_length=40, default="pro")
    status = models.CharField(
        max_length=20, choices=SubscriptionStatus.choices, default=SubscriptionStatus.TRIALING
    )
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)
    gateway_customer_id = models.CharField(max_length=120, blank=True)
    gateway_subscription_id = models.CharField(max_length=120, blank=True)
    # Simulated payment method on file. We deliberately store only the display
    # tail (brand + last four), never a full PAN -- the fake gateway is the only
    # thing that ever sees the number, and even it does not persist it.
    card_brand = models.CharField(max_length=20, blank=True)
    card_last4 = models.CharField(max_length=4, blank=True)
    # How many consecutive failed collection attempts have accrued; reset to 0 on
    # any successful charge. Drives the dunning cadence and eventual cancellation.
    dunning_attempts = models.PositiveSmallIntegerField(default=0)

    def __str__(self) -> str:
        return f"{self.organization} · {self.get_status_display()}"

    @property
    def has_payment_method(self) -> bool:
        return bool(self.card_last4)

    def plan_detail(self):
        """The catalog :class:`Plan` for this subscription's plan code, if any.

        ``plan`` stays a plain code string (back-compatible with the flat trial
        subscription that predates the catalog); the priced definition lives in
        the catalog and is resolved here on demand."""
        return Plan.objects.filter(code=self.plan).first()

    def trial_days_left(self, now=None) -> int | None:
        if self.status != SubscriptionStatus.TRIALING or self.trial_ends_at is None:
            return None
        now = now or timezone.now()
        return max(0, (self.trial_ends_at - now).days)

    def is_blocking(self, now=None) -> bool:
        """Whether access should be gated behind a paywall right now.

        Only ``active`` and an unexpired ``trialing`` grant access. Unknown or
        Stripe-native statuses (incomplete, unpaid, paused, …) block.
        """
        now = now or timezone.now()
        if self.status == SubscriptionStatus.ACTIVE:
            return False
        if self.status == SubscriptionStatus.TRIALING:
            # Fail closed when no end is known; prefer trial_ends_at, else period.
            end = self.trial_ends_at or self.current_period_end
            if end is None:
                return True
            return end < now
        if self.status == SubscriptionStatus.PAST_DUE:
            # A short grace period after a failed payment before locking out.
            # Missing period end = no grace (fail closed); invoice webhooks that
            # omit the field must not leave the tenant permanently unlocked.
            grace = self.current_period_end
            if grace is None:
                return True
            return grace + timedelta(days=7) < now
        # canceled, and any unmapped/foreign status written by a webhook.
        return True


class BillingEvent(TimeStamped):
    """An audited record of a gateway webhook, idempotent on the event id."""

    organization = models.ForeignKey(
        Organization, on_delete=models.SET_NULL, null=True, blank=True, related_name="billing_events"
    )
    gateway_event_id = models.CharField(max_length=200)
    event_type = models.CharField(max_length=120)
    payload = models.JSONField(default=dict, blank=True)
    processed = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["gateway_event_id"],
                condition=~models.Q(gateway_event_id=""),
                name="uniq_billing_event_id",
            )
        ]


class Invoice(TimeStamped):
    """One billing period's charge for a subscription.

    Seats and amount are snapshotted at issue time so a later change in the
    restaurant's headcount never rewrites history. Status walks OPEN -> PAID or
    OPEN -> FAILED; ``attempts`` counts collection tries for the dunning cadence.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="invoices"
    )
    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="invoices"
    )
    plan_code = models.CharField(max_length=40, blank=True)
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    seats = models.PositiveIntegerField(default=0)
    amount_cents = models.PositiveIntegerField(default=0)
    status = models.CharField(
        max_length=10, choices=InvoiceStatus.choices, default=InvoiceStatus.OPEN
    )
    attempts = models.PositiveSmallIntegerField(default=0)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["subscription", "status"])]

    def __str__(self) -> str:
        return f"Invoice {self.pk} · {self.get_status_display()}"

    @property
    def amount_display(self) -> str:
        return f"${self.amount_cents / 100:.2f}"


class Payment(TimeStamped):
    """A single (simulated) collection attempt against an invoice."""

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    amount_cents = models.PositiveIntegerField(default=0)
    succeeded = models.BooleanField(default=False)
    card_brand = models.CharField(max_length=20, blank=True)
    card_last4 = models.CharField(max_length=4, blank=True)
    failure_reason = models.CharField(max_length=80, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Payment {self.pk} · {'ok' if self.succeeded else 'failed'}"


class TenantScoped(TimeStamped):
    """Base for rows that belong to exactly one organization.

    ``organization`` is denormalised so tenant filters never need a join, which
    means it can drift from ``location.organization`` and silently split a
    tenant across two orgs. Every write therefore reconciles the two: a missing
    organization is derived from the location, and a conflicting one is refused.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="%(class)ss"
    )

    class Meta:
        abstract = True

    def _tenant_mismatch(self, location_org_id: int) -> None:
        raise ValidationError(
            {
                "organization": (
                    f"{self.__class__.__name__}.organization "
                    f"({self.organization_id}) does not match "
                    f"location.organization ({location_org_id})."
                )
            }
        )

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        # Remember the tenancy we loaded with, so save() can tell whether this
        # write is trying to move the row to a different location.
        #
        # Read the raw loaded columns, never getattr: on a deferred field
        # (.only()/.defer()) getattr fires DeferredAttribute -> refresh_from_db
        # -> from_db -> getattr, which recursed until the stack blew. A column
        # that was not loaded is simply absent here, and _reconcile_tenant
        # falls back to verifying against the database.
        loaded = dict(zip(field_names, values))
        instance._loaded_location_id = loaded.get("location_id")
        instance._loaded_organization_id = loaded.get("organization_id")
        instance._tenancy_fully_loaded = (
            "organization_id" in loaded
            and ("location_id" in loaded or not cls._has_location_field())
        )
        return instance

    @classmethod
    def _has_location_field(cls) -> bool:
        try:
            cls._meta.get_field("location")
        except FieldDoesNotExist:
            return False
        return True

    def _reconcile_tenant(self) -> bool:
        """Return True if organization was derived from the location.

        This runs on every write, so it must not fetch the location just to
        re-prove an invariant the write cannot break. It verifies when the
        tenancy could actually be wrong:

        * on insert -- nothing is established yet;
        * when location_id or organization_id differs from what was loaded --
          the caller is moving the row;
        * when `location` is already in the instance cache -- the check is free.

        The middle case matters: Django does not clear fields_cache when you
        assign `location_id` directly, so a cache-only check silently accepted
        `row.location_id = other_tenants_location.id`.
        """
        try:
            self._meta.get_field("location")
        except FieldDoesNotExist:
            return False
        if self.location_id is None:
            return False

        if self.organization_id is None:
            self.organization_id = self.location.organization_id
            return True

        loaded_location_id = getattr(self, "_loaded_location_id", None)
        loaded_organization_id = getattr(self, "_loaded_organization_id", None)
        # A partially-loaded row cannot vouch for its own tenancy, so it is
        # never treated as unchanged.
        tenancy_moved = (
            not getattr(self, "_tenancy_fully_loaded", False)
            or self.location_id != loaded_location_id
            or self.organization_id != loaded_organization_id
        )

        if not self._state.adding and not tenancy_moved:
            cached = self._state.fields_cache.get("location")
            if cached is not None and cached.organization_id != self.organization_id:
                self._tenant_mismatch(cached.organization_id)
            return False

        # Insert, or a move: resolve the authoritative organization for this
        # location. `location` may be a stale cache entry, so read the column.
        location_org_id = (
            Location.objects.filter(pk=self.location_id)
            .values_list("organization_id", flat=True)
            .first()
        )
        if location_org_id is None:
            raise ValidationError({"location": f"Location {self.location_id} does not exist."})
        if location_org_id != self.organization_id:
            self._tenant_mismatch(location_org_id)
        return False

    def clean(self) -> None:
        super().clean()
        self._reconcile_tenant()

    def save(self, *args, **kwargs):
        derived = self._reconcile_tenant()
        update_fields = kwargs.get("update_fields")
        if derived and update_fields is not None and "organization" not in update_fields:
            kwargs["update_fields"] = list(update_fields) + ["organization"]
        super().save(*args, **kwargs)
        # This row's tenancy is now what is on disk.
        self._loaded_location_id = getattr(self, "location_id", None)
        self._loaded_organization_id = self.organization_id
        self._tenancy_fully_loaded = True

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        # Only a *full* refresh re-establishes tenancy. A partial refresh is how
        # Django loads a single deferred field (DeferredAttribute.__get__ calls
        # refresh_from_db(fields=[name])); re-stamping there would adopt whatever
        # the caller had just assigned as though it came from the database, and
        # silently bless a cross-tenant move.
        if fields is None:
            self._loaded_location_id = getattr(self, "location_id", None)
            self._loaded_organization_id = self.organization_id
            self._tenancy_fully_loaded = True


class Region(TenantScoped):
    """A district: a grouping of locations within one organization.

    The tier between Organization and Location that multi-unit operators need.
    A regional/area manager holds a membership at this level and inherits their
    tier at every location in the region, without a per-location row each.
    """

    name = models.CharField(max_length=160)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uniq_region_name_per_org"
            )
        ]

    def __str__(self) -> str:
        return self.name


class Location(TenantScoped):
    name = models.CharField(max_length=200)
    region = models.ForeignKey(
        Region, on_delete=models.SET_NULL, null=True, blank=True, related_name="locations"
    )
    timezone = models.CharField(max_length=64, default="America/Los_Angeles")
    business_day_cutoff = models.TimeField(default=time(4, 0))
    address = models.CharField(max_length=300, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uniq_location_name_per_org"
            )
        ]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        super().clean()
        # A region must belong to the same organization as the location it
        # groups, or a district could span tenants.
        if self.region_id and self.region.organization_id != self.organization_id:
            raise ValidationError(
                {"region": "Region belongs to a different organization."}
            )


class Station(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="stations")
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "slug"], name="uniq_station_slug_per_location"
            )
        ]

    def __str__(self) -> str:
        return f"{self.location} / {self.name}"


class Membership(TenantScoped):
    user = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="memberships")
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="memberships")
    stations = models.ManyToManyField(Station, blank=True, related_name="memberships")
    capability_tier = models.PositiveSmallIntegerField(
        choices=CapabilityTier.choices, default=CapabilityTier.STAFF
    )
    title = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "location"], name="uniq_membership_user_location"
            )
        ]

    def __str__(self) -> str:
        return f"{self.user} @ {self.location}"


class Invitation(TenantScoped):
    """A pending offer to join a location's team at a given tier.

    The accept link carries ``prefix.secret``; only a SHA-256 digest of the
    secret is stored (same shape as ``ApiToken``). Single-use and time-boxed --
    accepting stamps ``accepted_at`` and revoking stamps ``revoked_at``. Scoped
    to one location, matching the independent-restaurant model.
    """

    PREFIX_LENGTH = 8

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    capability_tier = models.PositiveSmallIntegerField(
        choices=CapabilityTier.choices, default=CapabilityTier.STAFF
    )
    token_prefix = models.CharField(max_length=16, unique=True)
    token_hash = models.CharField(max_length=64)
    invited_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="sent_invitations"
    )
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "accepted_at"])]

    def __str__(self) -> str:
        return f"invite<{self.email} @ {self.location}>"

    @staticmethod
    def _digest(secret: str) -> str:
        return hashlib.sha256(secret.encode()).hexdigest()

    @classmethod
    def mint_secret(cls) -> tuple[str, str, str]:
        """Return ``(prefix, secret, digest)``. Only the digest is persisted."""
        prefix = secrets.token_hex(cls.PREFIX_LENGTH // 2)
        secret = secrets.token_urlsafe(32)
        return prefix, secret, cls._digest(secret)

    @classmethod
    def raw_token(cls, prefix: str, secret: str) -> str:
        return f"{prefix}.{secret}"

    def matches(self, secret: str) -> bool:
        return secrets.compare_digest(self.token_hash, self._digest(secret))

    @classmethod
    def lookup_raw(cls, raw: str):
        """Resolve a URL token to an Invitation, or None.

        Accepts ``prefix.secret``. Legacy plaintext rows (pre-hash migration)
        are looked up by hashing the entire string when no ``.`` is present.
        """
        if not raw:
            return None
        if "." in raw:
            prefix, _sep, secret = raw.partition(".")
            if not prefix or not secret:
                return None
            invite = cls.objects.select_related("location", "organization").filter(
                token_prefix=prefix
            ).first()
            if invite is None or not invite.matches(secret):
                return None
            return invite
        # Legacy accept links emailed before hashing shipped.
        digest = cls._digest(raw)
        return (
            cls.objects.select_related("location", "organization")
            .filter(token_hash=digest)
            .first()
        )

    @property
    def is_accepted(self) -> bool:
        return self.accepted_at is not None

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def is_expired(self, now=None) -> bool:
        return (now or timezone.now()) >= self.expires_at

    @property
    def is_pending(self) -> bool:
        return not self.is_accepted and not self.is_revoked and not self.is_expired()


class RegionMembership(TimeStamped):
    """A capability tier held across every location in a region.

    Additive to Membership, not a replacement: the per-location model and its
    station scoping are untouched. Effective access at a location is the highest
    tier granted by any source (direct, region, or organization).
    """

    user = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="region_memberships")
    region = models.ForeignKey(Region, on_delete=models.CASCADE, related_name="region_memberships")
    capability_tier = models.PositiveSmallIntegerField(
        choices=CapabilityTier.choices, default=CapabilityTier.MANAGER
    )
    title = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "region"], name="uniq_region_membership")
        ]

    def __str__(self) -> str:
        return f"{self.user} @ region {self.region}"


class OrganizationMembership(TimeStamped):
    """A capability tier held across every location in an organization."""

    user = models.ForeignKey(
        USER_MODEL, on_delete=models.CASCADE, related_name="organization_memberships"
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="organization_memberships"
    )
    capability_tier = models.PositiveSmallIntegerField(
        choices=CapabilityTier.choices, default=CapabilityTier.OWNER
    )
    title = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "organization"], name="uniq_org_membership")
        ]

    def __str__(self) -> str:
        return f"{self.user} @ org {self.organization}"


class CertificationType(TenantScoped):
    """A credential an organization tracks: food-handler card, alcohol service.

    ``validity_days`` sets how long a freshly-issued cert lasts (None = never
    expires). ``is_required`` marks it as mandatory, which drives gap reporting.
    """

    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    validity_days = models.PositiveIntegerField(null=True, blank=True)
    is_required = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uniq_certification_type_per_org"
            )
        ]

    def __str__(self) -> str:
        return self.name


class Certification(TenantScoped):
    """A credential a person holds. Person-level and org-scoped: a food-handler
    card is valid regardless of which site they work that night."""

    user = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="certifications")
    certification_type = models.ForeignKey(
        CertificationType, on_delete=models.CASCADE, related_name="certifications"
    )
    issued_at = models.DateField()
    expires_at = models.DateField(null=True, blank=True)
    reference = models.CharField(max_length=120, blank=True)
    file = models.FileField(upload_to="certs/%Y/%m/", null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="verified_certifications"
    )
    #: Set when an expiry warning has been sent; cleared on renewal so a renewed
    #: cert can warn again next time it approaches expiry.
    expiry_warned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-issued_at"]
        indexes = [
            models.Index(fields=["user", "certification_type"]),
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.user} · {self.certification_type}"

    def is_expired(self, on=None) -> bool:
        on = on or timezone.localdate()
        return self.expires_at is not None and self.expires_at < on

    def is_valid(self, on=None) -> bool:
        return self.revoked_at is None and not self.is_expired(on)

    def state(self, on=None, warn_days: int = 30) -> str:
        on = on or timezone.localdate()
        if self.revoked_at is not None:
            return CertificationState.REVOKED
        if self.is_expired(on):
            return CertificationState.EXPIRED
        if self.expires_at is not None and self.expires_at <= on + timedelta(days=warn_days):
            return CertificationState.EXPIRING
        return CertificationState.VALID


class ShiftTemplate(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="shift_templates")
    name = models.CharField(max_length=160)
    kind = models.CharField(max_length=20, choices=ShiftKind.choices, default=ShiftKind.SERVICE)
    version = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)
    starts_at_local = models.TimeField()
    ends_at_local = models.TimeField()
    ends_next_day = models.BooleanField(
        default=False,
        help_text="Shift runs past midnight; the end clock time falls on the following calendar day.",
    )
    materialization_horizon_days = models.PositiveIntegerField(default=14)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["location", "name", "version"], name="uniq_shift_template_version"
            )
        ]

    def __str__(self) -> str:
        return f"{self.name} v{self.version}"

    def clean(self) -> None:
        super().clean()
        if as_time(self.ends_at_local) <= as_time(self.starts_at_local) and not self.ends_next_day:
            raise ValidationError(
                {
                    "ends_next_day": (
                        "End time is not after start time, so this shift must be "
                        "marked as ending the next day."
                    )
                }
            )

    def window_for(self, business_date: date) -> tuple[datetime, datetime]:
        """Return the (start, end) UTC instants for this template on a date.

        Overnight shifts (20:00 -> 02:00) roll the end onto the following
        calendar day rather than producing a negative duration.
        """
        tz = ZoneInfo(self.location.timezone)
        start = datetime.combine(business_date, as_time(self.starts_at_local), tz)
        end_date = business_date + timedelta(days=1) if self.ends_next_day else business_date
        end = datetime.combine(end_date, as_time(self.ends_at_local), tz)
        return start.astimezone(ZoneInfo("UTC")), end.astimezone(ZoneInfo("UTC"))


class ChecklistTemplate(TenantScoped):
    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, related_name="checklist_templates"
    )
    shift_template = models.ForeignKey(
        ShiftTemplate,
        on_delete=models.CASCADE,
        related_name="checklists",
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=180)
    phase = models.CharField(max_length=20, choices=TaskPhase.choices)
    version = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)
    imported_from_library_version = models.CharField(max_length=120, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["location", "name", "version"], name="uniq_checklist_template_version"
            )
        ]

    def __str__(self) -> str:
        return f"{self.name} v{self.version}"


class TemplateItem(TenantScoped):
    checklist = models.ForeignKey(ChecklistTemplate, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=220)
    description = models.TextField(blank=True)
    external_key = models.CharField(
        max_length=120,
        blank=True,
        help_text="Stable id from the source library. Keying imports on title "
        "instead meant renaming an item locally re-created it on next import.",
    )
    imported_content_hash = models.CharField(
        max_length=64,
        blank=True,
        help_text="Hash of the library's version of this item at import time. If "
        "the live content no longer matches, the location has edited it.",
    )
    stations = models.ManyToManyField(Station, blank=True, related_name="template_items")
    due_offset_minutes = models.IntegerField(null=True, blank=True)
    evidence_kinds = models.JSONField(default=list, blank=True)
    requires_verification = models.BooleanField(default=False)
    blocks_phase_exit = models.BooleanField(default=False)
    priority = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    #: The fields a library import owns. Anything outside this set is local
    #: configuration and is never compared or overwritten.
    LIBRARY_OWNED_FIELDS = (
        "title",
        "description",
        "due_offset_minutes",
        "evidence_kinds",
        "requires_verification",
        "blocks_phase_exit",
        "priority",
        "sort_order",
    )

    class Meta:
        ordering = ["sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["checklist", "external_key"],
                condition=~models.Q(external_key=""),
                name="uniq_template_item_external_key",
            )
        ]

    def __str__(self) -> str:
        return self.title

    @classmethod
    def content_hash(cls, values: dict[str, Any]) -> str:
        """Stable hash over the library-owned fields, for divergence detection."""
        canonical = json.dumps(
            {field: values.get(field) for field in cls.LIBRARY_OWNED_FIELDS},
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def current_content_hash(self) -> str:
        return self.content_hash({field: getattr(self, field) for field in self.LIBRARY_OWNED_FIELDS})

    def has_local_edits(self) -> bool:
        """Whether the location owns this item's content rather than the library.

        Three cases, and the middle one is easy to get wrong:

        * no external_key -- not library-linked at all; imports never touch it.
        * external_key but no imported hash -- adopted from an item the operator
          had already written by hand. The library has never owned this content,
          so it must not be overwritten.
        * external_key and a hash -- library-managed; edited iff it has drifted.
        """
        if not self.external_key:
            return False
        if not self.imported_content_hash:
            return True
        return self.current_content_hash() != self.imported_content_hash


class TrainingResource(TenantScoped):
    """A how-to attached to checklist items: an SOP, a video, a link, a document.

    Organization-scoped so one SOP can serve every location; attached to the
    TemplateItems it explains, and surfaced on the task card so staff see how to
    do the work, not just that it is due.
    """

    title = models.CharField(max_length=180)
    kind = models.CharField(max_length=20, choices=TrainingResourceKind.choices)
    url = models.URLField(blank=True)
    file = models.FileField(upload_to="training/%Y/%m/", null=True, blank=True)
    body = models.TextField(blank=True)
    template_items = models.ManyToManyField(
        TemplateItem, blank=True, related_name="resources"
    )
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["title"]

    def __str__(self) -> str:
        return self.title

    def clean(self) -> None:
        super().clean()
        if self.kind in (TrainingResourceKind.VIDEO, TrainingResourceKind.LINK) and not self.url:
            raise ValidationError({"url": "A URL is required for a video or link."})
        if self.kind == TrainingResourceKind.TEXT and not self.body.strip():
            raise ValidationError({"body": "Written SOPs need body text."})
        # DOCUMENT may carry either an uploaded file or a URL to one.
        if self.kind == TrainingResourceKind.DOCUMENT and not (self.file or self.url):
            raise ValidationError({"file": "A document needs an uploaded file or a URL."})

    @property
    def href(self) -> str:
        if self.file:
            return self.file.url
        return self.url


class RecurringRule(TenantScoped):
    """Schedule that expands into concrete Shifts across the horizon."""

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="recurring_rules")
    shift_template = models.ForeignKey(
        ShiftTemplate, on_delete=models.CASCADE, related_name="recurring_rules"
    )
    name = models.CharField(max_length=160)
    days_of_week = models.JSONField(
        default=list, help_text="ISO weekdays, Monday=1 ... Sunday=7."
    )
    active_from = models.DateField()
    active_until = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["location", "is_active"])]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        super().clean()
        days = self.days_of_week or []
        if not isinstance(days, list) or any(d not in range(1, 8) for d in days):
            raise ValidationError(
                {"days_of_week": "Must be a list of ISO weekday numbers (Monday=1 ... Sunday=7)."}
            )
        if self.active_until and self.active_until < self.active_from:
            raise ValidationError({"active_until": "Must not be before active_from."})

    def covers(self, business_date: date) -> bool:
        if not self.is_active or business_date < self.active_from:
            return False
        if self.active_until and business_date > self.active_until:
            return False
        return business_date.isoweekday() in (self.days_of_week or [])


class Shift(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="shifts")
    template = models.ForeignKey(
        ShiftTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="shifts"
    )
    template_version = models.PositiveIntegerField(default=1)
    business_date = models.DateField()
    kind = models.CharField(max_length=20, choices=ShiftKind.choices, default=ShiftKind.SERVICE)
    utc_start = models.DateTimeField()
    utc_end = models.DateTimeField()
    state = models.CharField(max_length=24, choices=ShiftState.choices, default=ShiftState.SCHEDULED)
    manager = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="managed_shifts"
    )
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    handed_off_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-business_date", "utc_start"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "business_date", "kind"], name="uniq_shift_location_date_kind"
            ),
            models.CheckConstraint(
                condition=models.Q(utc_end__gt=models.F("utc_start")),
                name="shift_ends_after_it_starts",
            ),
        ]
        indexes = [
            models.Index(fields=["location", "state"]),
            models.Index(fields=["location", "business_date"]),
        ]

    def __str__(self) -> str:
        return f"{self.location} {self.business_date} {self.get_kind_display()}"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.location.timezone)

    @property
    def local_start(self) -> datetime:
        """Wall-clock start at the venue. Derived: the DB stores UTC only."""
        return self.utc_start.astimezone(self.tz)

    @property
    def local_end(self) -> datetime:
        return self.utc_end.astimezone(self.tz)

    def _require_state(self, *states: str) -> None:
        if self.state not in states:
            raise DomainError(f"Shift must be in {states}; got {self.state}.")

    def _unsatisfied_blocking_tasks(self, phase: str):
        """Blocking tasks that do not yet clear the phase gate.

        A skipped task is *resolved* but not *done*: allowing a skip to open the
        gate would make blocks_phase_exit unenforceable by anyone with a Skip
        button. A task that requires verification must actually be verified.
        """
        return self.tasks.filter(phase=phase, blocks_phase_exit=True).exclude(
            models.Q(state=TaskState.VERIFIED)
            | models.Q(state=TaskState.COMPLETED, requires_verification=False)
        )

    def required_open_tasks_done(self) -> bool:
        return not self._unsatisfied_blocking_tasks(TaskPhase.OPENING).exists()

    def required_close_tasks_done(self) -> bool:
        return not self._unsatisfied_blocking_tasks(TaskPhase.CLOSING).exists()

    def start_opening(self, actor=None) -> None:
        self._require_state(ShiftState.SCHEDULED)
        self.state = ShiftState.OPENING
        AuditEvent.record(self, AuditVerb.SHIFT_OPENING, actor=actor)
        DomainEvent.record(self, "ShiftOpeningStarted", actor=actor)

    def open_service(self, actor=None) -> None:
        self._require_state(ShiftState.OPENING)
        outstanding = list(
            self._unsatisfied_blocking_tasks(TaskPhase.OPENING).values_list("title", flat=True)
        )
        if outstanding:
            raise DomainError(
                "Blocking opening tasks are incomplete: " + ", ".join(outstanding)
            )
        self.state = ShiftState.OPEN
        self.opened_at = timezone.now()
        AuditEvent.record(self, AuditVerb.SHIFT_OPENED, actor=actor)
        DomainEvent.record(self, "ShiftOpened", actor=actor)

    def force_open(self, reason: str, actor=None) -> None:
        self._require_state(ShiftState.OPENING)
        reason = require_reason(reason)
        outstanding = list(
            self._unsatisfied_blocking_tasks(TaskPhase.OPENING).values_list("title", flat=True)
        )
        self.state = ShiftState.OPEN
        self.opened_at = timezone.now()
        ManagerLogEntry.objects.create(
            organization=self.organization,
            location=self.location,
            shift=self,
            author=actor,
            category=LogCategory.INCIDENT,
            severity=Priority.HIGH,
            visibility=Visibility.MANAGER,
            body=f"Force-opened with incomplete work: {reason}",
            carry_forward=True,
        )
        AuditEvent.record(
            self,
            AuditVerb.SHIFT_FORCE_OPENED,
            actor=actor,
            meta={"reason": reason, "outstanding": outstanding},
        )
        DomainEvent.record(
            self,
            "ShiftForceOpened",
            actor=actor,
            payload={"reason": reason, "outstanding": outstanding},
        )

    def start_closing(self, actor=None) -> None:
        self._require_state(ShiftState.OPEN)
        self.state = ShiftState.CLOSING
        AuditEvent.record(self, AuditVerb.SHIFT_CLOSING, actor=actor)
        DomainEvent.record(self, "ShiftClosingStarted", actor=actor)

    def close_out(self, actor=None) -> None:
        self._require_state(ShiftState.CLOSING)
        outstanding = list(
            self._unsatisfied_blocking_tasks(TaskPhase.CLOSING).values_list("title", flat=True)
        )
        if outstanding:
            raise DomainError(
                "Blocking closing tasks are incomplete: " + ", ".join(outstanding)
            )
        self.state = ShiftState.CLOSED
        self.closed_at = timezone.now()
        AuditEvent.record(self, AuditVerb.SHIFT_CLOSED, actor=actor)
        DomainEvent.record(self, "ShiftClosed", actor=actor)

    def force_close(self, reason: str, actor=None) -> None:
        self._require_state(ShiftState.CLOSING)
        reason = require_reason(reason)
        outstanding = list(
            self._unsatisfied_blocking_tasks(TaskPhase.CLOSING).values_list("title", flat=True)
        )
        self.state = ShiftState.CLOSED
        self.closed_at = timezone.now()
        ManagerLogEntry.objects.create(
            organization=self.organization,
            location=self.location,
            shift=self,
            author=actor,
            category=LogCategory.FOLLOW_UP,
            severity=Priority.HIGH,
            visibility=Visibility.MANAGER,
            body=f"Force-closed with incomplete work: {reason}",
            carry_forward=True,
        )
        AuditEvent.record(
            self,
            AuditVerb.SHIFT_FORCE_CLOSED,
            actor=actor,
            meta={"reason": reason, "outstanding": outstanding},
        )
        DomainEvent.record(
            self,
            "ShiftForceClosed",
            actor=actor,
            payload={"reason": reason, "outstanding": outstanding},
        )

    def hand_off(self, actor=None) -> None:
        """Retire a closed shift once its handoff packet is frozen.

        This is the transition that lets the dashboard stop showing yesterday.
        """
        self._require_state(ShiftState.CLOSED)
        if not hasattr(self, "handoff_packet"):
            raise DomainError("Freeze the handoff packet before handing off.")
        self.state = ShiftState.HANDED_OFF
        self.handed_off_at = timezone.now()
        AuditEvent.record(self, AuditVerb.SHIFT_HANDED_OFF, actor=actor)
        DomainEvent.record(self, "ShiftHandedOff", actor=actor)

    def cancel(self, reason: str, actor=None) -> None:
        self._require_state(ShiftState.SCHEDULED, ShiftState.OPENING)
        reason = require_reason(reason)
        self.state = ShiftState.CANCELLED
        AuditEvent.record(self, AuditVerb.SHIFT_CANCELLED, actor=actor, meta={"reason": reason})
        DomainEvent.record(self, "ShiftCancelled", actor=actor, payload={"reason": reason})

    def build_handoff_payload(self) -> dict[str, Any]:
        tasks = list(
            self.tasks.order_by("phase", "sort_order").values(
                "title", "phase", "state", "was_late", "priority"
            )
        )
        outstanding_blockers = list(
            self.tasks.filter(blocks_phase_exit=True)
            .exclude(
                models.Q(state=TaskState.VERIFIED)
                | models.Q(state=TaskState.COMPLETED, requires_verification=False)
            )
            .values("title", "phase", "state")
        )
        carry_forward = list(
            ManagerLogEntry.open_carry_forward(self.location).values(
                "id", "category", "severity", "body", "carry_count"
            )
        )
        active_86 = list(
            self.eighty_six_items.exclude(state=AvailabilityState.BACK_AVAILABLE).values(
                "item_name", "state", "station__name", "reason", "expected_return"
            )
        )
        incidents = list(
            self.incidents.exclude(state=ResolutionState.RESOLVED).values(
                "id", "category", "severity", "summary"
            )
        )
        return {
            "shift_id": self.id,
            "business_date": self.business_date.isoformat(),
            "frozen_at": timezone.now().isoformat(),
            "tasks": tasks,
            "outstanding_blockers": outstanding_blockers,
            "carry_forward": carry_forward,
            "active_86": active_86,
            "incidents": incidents,
        }


class TaskInstance(TenantScoped):
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="tasks")
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="tasks")
    template_item = models.ForeignKey(
        TemplateItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="tasks"
    )
    pinned_template_version = models.PositiveIntegerField(default=1)
    title = models.CharField(max_length=220)
    description = models.TextField(blank=True)
    phase = models.CharField(max_length=24, choices=TaskPhase.choices)
    stations = models.ManyToManyField(Station, blank=True, related_name="tasks")
    due_at = models.DateTimeField(null=True, blank=True)
    evidence_kinds = models.JSONField(default=list, blank=True)
    requires_verification = models.BooleanField(default=False)
    blocks_phase_exit = models.BooleanField(default=False)
    priority = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    sort_order = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=40, choices=TaskState.choices, default=TaskState.PENDING)
    assignee = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_tasks"
    )
    completed_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="completed_tasks"
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="verified_tasks"
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    was_late = models.BooleanField(default=False)
    late_seconds = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["phase", "sort_order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["shift", "template_item"], name="uniq_task_per_shift_template_item"
            )
        ]
        indexes = [
            models.Index(fields=["location", "state"]),
            models.Index(fields=["state", "due_at"]),
        ]

    def __str__(self) -> str:
        return self.title

    def _require_state(self, *states: str) -> None:
        if self.state not in states:
            raise DomainError(f"Task must be in {states}; got {self.state}.")

    def missing_evidence_kinds(self) -> set[str]:
        required = set(self.evidence_kinds or [])
        if not required:
            return set()
        existing = set(
            self.evidence.filter(status=EvidenceStatus.VALIDATED).values_list("kind", flat=True)
        )
        return required - existing

    def evidence_satisfied(self) -> bool:
        return not self.missing_evidence_kinds()

    def start(self, actor=None) -> None:
        self._require_state(TaskState.PENDING, TaskState.REOPENED, TaskState.OVERDUE)
        self.state = TaskState.IN_PROGRESS
        self.assignee = actor
        AuditEvent.record(self, AuditVerb.TASK_STARTED, actor=actor)

    def complete(self, actor=None) -> None:
        self._require_state(
            TaskState.PENDING,
            TaskState.IN_PROGRESS,
            TaskState.OVERDUE,
            TaskState.REOPENED,
            # Re-attempting completion after evidence was rejected or is still
            # outstanding must be possible, or the task is stranded forever.
            TaskState.COMPLETION_PENDING_EVIDENCE,
            TaskState.EVIDENCE_REJECTED,
        )
        now = timezone.now()
        self.was_late = self.state == TaskState.OVERDUE or bool(self.due_at and self.due_at < now)
        if self.due_at and self.due_at < now:
            self.late_seconds = int((now - self.due_at).total_seconds())
        self.completed_by = actor
        self.completed_at = now
        missing = self.missing_evidence_kinds()
        if not missing:
            self.state = TaskState.COMPLETED
            AuditEvent.record(self, AuditVerb.TASK_COMPLETED, actor=actor, meta={"late": self.was_late})
            DomainEvent.record(self, "TaskCompleted", actor=actor, payload={"late": self.was_late})
        else:
            self.state = TaskState.COMPLETION_PENDING_EVIDENCE
            AuditEvent.record(
                self,
                AuditVerb.TASK_PENDING_EVIDENCE,
                actor=actor,
                meta={"missing": sorted(missing)},
            )

    def mark_overdue(self) -> None:
        self._require_state(TaskState.PENDING, TaskState.IN_PROGRESS, TaskState.REOPENED)
        self.state = TaskState.OVERDUE
        AuditEvent.record(self, AuditVerb.TASK_OVERDUE, actor=None)
        DomainEvent.record(self, "TaskOverdue", actor=None)

    def maybe_promote_after_evidence(self, actor=None) -> None:
        if self.state not in (TaskState.COMPLETION_PENDING_EVIDENCE, TaskState.EVIDENCE_REJECTED):
            return
        if not self.evidence_satisfied():
            return
        self.state = TaskState.COMPLETED
        if self.completed_at is None:
            self.completed_at = timezone.now()
            self.completed_by = actor
        AuditEvent.record(
            self, AuditVerb.TASK_COMPLETED, actor=actor, meta={"from_pending_evidence": True}
        )
        DomainEvent.record(self, "TaskCompleted", actor=actor, payload={"late": self.was_late})

    def reject_evidence(self, reason: str, actor=None) -> None:
        """Send a contingent completion back to the floor with a reason."""
        self._require_state(TaskState.COMPLETION_PENDING_EVIDENCE, TaskState.COMPLETED)
        reason = require_reason(reason)
        self.state = TaskState.EVIDENCE_REJECTED
        self.completed_at = None
        self.completed_by = None
        AuditEvent.record(self, AuditVerb.EVIDENCE_REJECTED, actor=actor, meta={"reason": reason})
        DomainEvent.record(self, "TaskEvidenceRejected", actor=actor, payload={"reason": reason})

    def verify(self, actor=None) -> None:
        self._require_state(TaskState.COMPLETED)
        self.state = TaskState.VERIFIED
        self.verified_by = actor
        self.verified_at = timezone.now()
        AuditEvent.record(self, AuditVerb.TASK_VERIFIED, actor=actor)
        DomainEvent.record(self, "TaskVerified", actor=actor)

    def skip(self, reason: str, actor=None) -> None:
        self._require_state(
            TaskState.PENDING,
            TaskState.IN_PROGRESS,
            TaskState.OVERDUE,
            TaskState.REOPENED,
            TaskState.COMPLETION_PENDING_EVIDENCE,
            TaskState.EVIDENCE_REJECTED,
        )
        reason = require_reason(reason)
        self.state = TaskState.SKIPPED
        AuditEvent.record(self, AuditVerb.TASK_SKIPPED, actor=actor, meta={"reason": reason})
        DomainEvent.record(self, "TaskSkipped", actor=actor, payload={"reason": reason})

    def reopen(self, reason: str, actor=None) -> None:
        self._require_state(
            TaskState.COMPLETED,
            TaskState.VERIFIED,
            TaskState.SKIPPED,
            TaskState.COMPLETION_PENDING_EVIDENCE,
            TaskState.EVIDENCE_REJECTED,
        )
        reason = require_reason(reason)
        self.state = TaskState.REOPENED
        self.completed_at = None
        self.completed_by = None
        self.verified_at = None
        self.verified_by = None
        AuditEvent.record(self, AuditVerb.TASK_REOPENED, actor=actor, meta={"reason": reason})
        DomainEvent.record(self, "TaskReopened", actor=actor, payload={"reason": reason})


class EvidenceArtifact(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="evidence")
    task = models.ForeignKey(
        TaskInstance, on_delete=models.CASCADE, null=True, blank=True, related_name="evidence"
    )
    log_entry = models.ForeignKey(
        "ManagerLogEntry", on_delete=models.CASCADE, null=True, blank=True, related_name="evidence"
    )
    kind = models.CharField(max_length=20, choices=EvidenceKind.choices)
    status = models.CharField(
        max_length=30, choices=EvidenceStatus.choices, default=EvidenceStatus.VALIDATED
    )
    file = models.FileField(upload_to="evidence/%Y/%m/", null=True, blank=True)
    numeric_value = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    text_value = models.TextField(blank=True)
    content_type = models.CharField(max_length=120, blank=True)
    byte_size = models.PositiveIntegerField(default=0)
    captured_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(default=timezone.now)
    captured_offline = models.BooleanField(default=False)
    client_idempotency_key = models.CharField(max_length=120, blank=True)
    failure_reason = models.CharField(max_length=240, blank=True)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["location", "kind"]),
            models.Index(fields=["status", "received_at"]),
            models.Index(fields=["task", "status"]),
        ]
        constraints = [
            # clean() alone never ran: attach_evidence uses objects.create(),
            # which skips full_clean(). The invariant belongs in the database.
            models.CheckConstraint(
                condition=models.Q(task__isnull=False) | models.Q(log_entry__isnull=False),
                name="evidence_requires_a_parent",
            ),
            # attach_evidence checks for a prior key then inserts; two concurrent
            # uploads both pass that check. Only the constraint actually dedupes.
            models.UniqueConstraint(
                fields=["location", "client_idempotency_key"],
                condition=~models.Q(client_idempotency_key=""),
                name="uniq_evidence_client_key",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if not self.task_id and not self.log_entry_id:
            raise ValidationError("Evidence must attach to a task or log entry.")

    def __str__(self) -> str:
        return f"{self.kind} evidence"

    def reject(self, reason: str, actor=None) -> None:
        self.status = EvidenceStatus.FAILED
        self.failure_reason = reason[:240]
        AuditEvent.record(self, AuditVerb.EVIDENCE_REJECTED, actor=actor, meta={"reason": reason})


class ManagerLogEntry(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="log_entries")
    shift = models.ForeignKey(
        Shift, on_delete=models.SET_NULL, null=True, blank=True, related_name="log_entries"
    )
    author = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    category = models.CharField(max_length=24, choices=LogCategory.choices, default=LogCategory.NOTE)
    severity = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    visibility = models.CharField(max_length=20, choices=Visibility.choices, default=Visibility.STAFF)
    body = models.TextField()
    carry_forward = models.BooleanField(default=False)
    carry_count = models.PositiveIntegerField(default=0)
    state = models.CharField(
        max_length=20, choices=ResolutionState.choices, default=ResolutionState.OPEN
    )
    resolved_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="resolved_logs"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "state", "carry_forward"])]

    def __str__(self) -> str:
        return self.body[:80]

    @classmethod
    def open_carry_forward(cls, location: Location):
        return cls.objects.filter(
            location=location, carry_forward=True, state=ResolutionState.OPEN
        )

    def resolve(self, actor=None) -> None:
        if self.state != ResolutionState.OPEN:
            raise DomainError("Only open log entries can be resolved.")
        self.state = ResolutionState.RESOLVED
        self.resolved_by = actor
        self.resolved_at = timezone.now()
        AuditEvent.record(self, AuditVerb.LOG_RESOLVED, actor=actor)


class EightySixItem(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="eighty_six_items")
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="eighty_six_items")
    station = models.ForeignKey(
        Station, on_delete=models.SET_NULL, null=True, blank=True, related_name="eighty_six_items"
    )
    item_name = models.CharField(max_length=180)
    state = models.CharField(
        max_length=20, choices=AvailabilityState.choices, default=AvailabilityState.LOW
    )
    reason = models.CharField(max_length=240, blank=True)
    expected_return = models.DateTimeField(null=True, blank=True)
    visible_to_foh = models.BooleanField(default=True)
    visible_to_boh = models.BooleanField(default=True)
    restored_at = models.DateTimeField(null=True, blank=True)
    restored_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["item_name"]
        indexes = [models.Index(fields=["location", "state"])]
        constraints = [
            # Without this, concurrent get_or_create calls from two tablets
            # produce duplicate boards for the same item.
            models.UniqueConstraint(
                fields=["shift", "item_name"], name="uniq_86_item_per_shift"
            )
        ]

    def set_state(self, new_state: str, actor=None, reason: str = "") -> None:
        before = self.state
        self.state = new_state
        if new_state == AvailabilityState.BACK_AVAILABLE:
            self.restored_at = timezone.now()
            self.restored_by = actor
        if reason:
            self.reason = reason
        AvailabilityEvent.objects.create(
            organization=self.organization,
            location=self.location,
            shift=self.shift,
            item=self,
            actor=actor,
            before_state=before,
            after_state=new_state,
            reason=reason,
            station=self.station,
            expected_return=self.expected_return,
        )
        AuditEvent.record(self, AuditVerb.EIGHTY_SIX_UPDATED, actor=actor, meta={"from": before, "to": new_state})

    def __str__(self) -> str:
        return self.item_name


class AvailabilityEvent(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="availability_events")
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="availability_events")
    item = models.ForeignKey(EightySixItem, on_delete=models.CASCADE, related_name="events")
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    station = models.ForeignKey(Station, on_delete=models.SET_NULL, null=True, blank=True)
    before_state = models.CharField(max_length=20, choices=AvailabilityState.choices, blank=True)
    after_state = models.CharField(max_length=20, choices=AvailabilityState.choices)
    reason = models.CharField(max_length=240, blank=True)
    expected_return = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class Incident(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="incidents")
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="incidents")
    category = models.CharField(
        max_length=40, choices=IncidentCategory.choices, default=IncidentCategory.GENERAL
    )
    severity = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    summary = models.CharField(max_length=240)
    details = models.TextField(blank=True)
    owner = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    visibility = models.CharField(max_length=20, choices=Visibility.choices, default=Visibility.MANAGER)
    state = models.CharField(
        max_length=20, choices=ResolutionState.choices, default=ResolutionState.OPEN
    )
    handoff_visible = models.BooleanField(default=True)
    manager_log_entry = models.ForeignKey(
        ManagerLogEntry, on_delete=models.SET_NULL, null=True, blank=True, related_name="incidents"
    )
    resolved_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="resolved_incidents"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "state", "severity"])]

    def resolve(self, actor=None, notes: str = "") -> None:
        if self.state != ResolutionState.OPEN:
            raise DomainError("Only open incidents can be resolved.")
        self.state = ResolutionState.RESOLVED
        self.resolved_by = actor
        self.resolved_at = timezone.now()
        self.resolution_notes = notes
        # The mirrored manager-log entry must not stay open behind the incident,
        # or it carries forward to the next shift as a phantom follow-up.
        if self.manager_log_entry_id and self.manager_log_entry.state == ResolutionState.OPEN:
            self.manager_log_entry.resolve(actor=actor)
            self.manager_log_entry.save()
        AuditEvent.record(self, AuditVerb.INCIDENT_RESOLVED, actor=actor, meta={"notes": notes})
        DomainEvent.record(self, "IncidentResolved", actor=actor)

    def __str__(self) -> str:
        return self.summary


class GuestRecoveryAction(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="recovery_actions")
    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, related_name="recovery_actions")
    action_type = models.CharField(max_length=40, choices=RecoveryActionKind.choices)
    notes = models.TextField(blank=True)
    comp_or_void_reference = models.CharField(max_length=120, blank=True)
    follow_up_owner = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class CorrectiveAction(TenantScoped):
    """A tracked fix for something that went wrong: an incident, a missed
    standard, an out-of-range reading, or a manager's own observation.

    Incidents and standard misses were terminal records -- something was logged
    and nothing came of it. A corrective action closes that loop: it is owned,
    due, resolved with a root cause, and independently verified, and it surfaces
    on the audit trail so a compliance review can show not just what went wrong
    but that it was put right.

    The source is a soft reference (type + id) in the same style as AuditEvent,
    so any record can raise one without a forest of nullable foreign keys.
    """

    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, related_name="corrective_actions"
    )
    shift = models.ForeignKey(
        Shift, on_delete=models.SET_NULL, null=True, blank=True, related_name="corrective_actions"
    )
    source = models.CharField(
        max_length=20, choices=CorrectiveActionSource.choices, default=CorrectiveActionSource.MANUAL
    )
    source_type = models.CharField(max_length=80, blank=True)
    source_id = models.CharField(max_length=80, blank=True)
    kind = models.CharField(
        max_length=20, choices=CorrectiveActionKind.choices, default=CorrectiveActionKind.GENERAL
    )
    severity = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    title = models.CharField(max_length=240)
    description = models.TextField(blank=True)
    state = models.CharField(
        max_length=20, choices=CorrectiveActionState.choices, default=CorrectiveActionState.OPEN
    )
    assigned_to = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_corrective_actions"
    )
    due_at = models.DateTimeField(null=True, blank=True)
    raised_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="raised_corrective_actions"
    )
    root_cause = models.TextField(blank=True)
    resolution_notes = models.TextField(blank=True)
    resolved_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="resolved_corrective_actions"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="verified_corrective_actions"
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    cancelled_reason = models.CharField(max_length=240, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["location", "state"]),
            models.Index(fields=["location", "state", "due_at"]),
            models.Index(fields=["source_type", "source_id"]),
        ]
        constraints = [
            # One open corrective action per source record: a standard miss that
            # escalates repeatedly must not spawn a pile of duplicates.
            models.UniqueConstraint(
                fields=["source_type", "source_id"],
                condition=models.Q(state__in=["open", "in_progress", "resolved"])
                & ~models.Q(source_type=""),
                name="uniq_open_capa_per_source",
            )
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def is_open(self) -> bool:
        return self.state in (
            CorrectiveActionState.OPEN,
            CorrectiveActionState.IN_PROGRESS,
            CorrectiveActionState.RESOLVED,
        )

    @property
    def is_overdue(self) -> bool:
        return bool(self.due_at and self.is_open and self.due_at < timezone.now())

    def _require_state(self, *states: str) -> None:
        if self.state not in states:
            raise DomainError(
                f"Corrective action must be in {states}; got {self.state}."
            )

    def link_source(self, obj, source: str) -> None:
        self.source = source
        self.source_type = obj.__class__.__name__
        self.source_id = str(obj.pk)

    def assign(self, assignee, actor=None) -> None:
        self._require_state(CorrectiveActionState.OPEN, CorrectiveActionState.IN_PROGRESS)
        self.assigned_to = assignee
        AuditEvent.record(
            self, AuditVerb.CAPA_ASSIGNED, actor=actor,
            meta={"assignee": getattr(assignee, "pk", None)},
        )

    def start(self, actor=None) -> None:
        self._require_state(CorrectiveActionState.OPEN)
        self.state = CorrectiveActionState.IN_PROGRESS
        if actor is not None and self.assigned_to_id is None:
            self.assigned_to = actor
        AuditEvent.record(self, AuditVerb.CAPA_STARTED, actor=actor)

    def resolve(self, root_cause: str, notes: str = "", actor=None) -> None:
        self._require_state(CorrectiveActionState.OPEN, CorrectiveActionState.IN_PROGRESS)
        root_cause = require_reason(root_cause)
        self.state = CorrectiveActionState.RESOLVED
        self.root_cause = root_cause
        self.resolution_notes = notes
        self.resolved_by = actor
        self.resolved_at = timezone.now()
        AuditEvent.record(self, AuditVerb.CAPA_RESOLVED, actor=actor, meta={"root_cause": root_cause})
        DomainEvent.record(self, "CorrectiveActionResolved", actor=actor)

    def verify(self, actor=None) -> None:
        self._require_state(CorrectiveActionState.RESOLVED)
        if actor is not None and self.resolved_by_id == getattr(actor, "pk", None):
            raise DomainError("A corrective action must be verified by someone other than its resolver.")
        self.state = CorrectiveActionState.VERIFIED
        self.verified_by = actor
        self.verified_at = timezone.now()
        AuditEvent.record(self, AuditVerb.CAPA_VERIFIED, actor=actor)
        DomainEvent.record(self, "CorrectiveActionVerified", actor=actor)

    def cancel(self, reason: str, actor=None) -> None:
        self._require_state(
            CorrectiveActionState.OPEN,
            CorrectiveActionState.IN_PROGRESS,
            CorrectiveActionState.RESOLVED,
        )
        self.cancelled_reason = require_reason(reason)
        self.state = CorrectiveActionState.CANCELLED
        AuditEvent.record(self, AuditVerb.CAPA_CANCELLED, actor=actor, meta={"reason": self.cancelled_reason})


class ServiceStandard(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="service_standards")
    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    threshold_seconds = models.PositiveIntegerField(null=True, blank=True)
    cadence_minutes = models.PositiveIntegerField(null=True, blank=True)
    station = models.ForeignKey(Station, on_delete=models.SET_NULL, null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "name", "version"], name="uniq_service_standard_version"
            )
        ]

    def __str__(self) -> str:
        return self.name


class TimingCheck(TenantScoped):
    """One observation of a service standard on the floor."""

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="timing_checks")
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="timing_checks")
    standard = models.ForeignKey(ServiceStandard, on_delete=models.CASCADE, related_name="timing_checks")
    station = models.ForeignKey(Station, on_delete=models.SET_NULL, null=True, blank=True)
    observed_seconds = models.PositiveIntegerField(null=True, blank=True)
    expected_seconds = models.PositiveIntegerField(null=True, blank=True)
    note = models.CharField(max_length=240, blank=True)
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    missed = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["shift", "missed"])]

    def __str__(self) -> str:
        return f"{self.standard}: {self.observed_seconds}s"

    def evaluate(self) -> bool:
        """Set `missed` from the pinned expectation. Returns True if missed."""
        if self.expected_seconds is None:
            self.expected_seconds = self.standard.threshold_seconds
        self.missed = bool(
            self.expected_seconds is not None
            and self.observed_seconds is not None
            and self.observed_seconds > self.expected_seconds
        )
        return self.missed


class StandardMiss(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="standard_misses")
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="standard_misses")
    standard = models.ForeignKey(ServiceStandard, on_delete=models.CASCADE, related_name="misses")
    timing_check = models.ForeignKey(TimingCheck, on_delete=models.SET_NULL, null=True, blank=True)
    station = models.ForeignKey(Station, on_delete=models.SET_NULL, null=True, blank=True)
    over_by_seconds = models.PositiveIntegerField(default=0)
    reason = models.CharField(max_length=240, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "standard", "-created_at"])]


class HandoffPacket(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="handoff_packets")
    shift = models.OneToOneField(Shift, on_delete=models.CASCADE, related_name="handoff_packet")
    snapshot = models.JSONField()
    frozen_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    # A natural-language briefing generated on demand from the snapshot above.
    ai_summary = models.TextField(blank=True)
    ai_summary_generated_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Handoff for {self.shift}"


class HandoffDispatch(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="handoff_dispatches")
    packet = models.ForeignKey(HandoffPacket, on_delete=models.CASCADE, related_name="dispatches")
    idempotency_key = models.CharField(max_length=120)
    channel = models.CharField(max_length=40, choices=DispatchChannel.choices, default=DispatchChannel.EMAIL)
    recipient = models.CharField(max_length=200)
    status = models.CharField(max_length=40, choices=RunState.choices, default=RunState.PENDING)
    provider_response = models.JSONField(default=dict, blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    max_retries = models.PositiveIntegerField(default=5)
    last_error = models.TextField(blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["packet", "idempotency_key"], name="uniq_handoff_dispatch_idempotency"
            )
        ]
        indexes = [models.Index(fields=["status", "created_at"])]

    def __str__(self) -> str:
        return f"{self.channel} -> {self.recipient} ({self.status})"

    def mark_sent(self, response: dict[str, Any], actor=None) -> None:
        self.status = RunState.SUCCEEDED
        self.dispatched_at = timezone.now()
        self.provider_response = response
        self.last_error = ""
        AuditEvent.record(
            self, AuditVerb.HANDOFF_DISPATCHED, actor=actor, meta={"recipient": self.recipient}
        )

    def mark_failed(self, error: str) -> None:
        self.retry_count += 1
        self.last_error = error[:2000]
        self.status = RunState.FAILED if self.retry_count >= self.max_retries else RunState.PENDING


class Notification(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="notifications")
    recipient = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    actor = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    verb = models.CharField(max_length=40, choices=NotificationVerb.choices)
    object_type = models.CharField(max_length=80)
    object_id = models.CharField(max_length=80)
    message = models.CharField(max_length=240)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["recipient", "read_at"])]

    @property
    def is_read(self) -> bool:
        return self.read_at is not None


class NotificationPreference(TimeStamped):
    """How a user wants notifications delivered.

    User-level, not tenant-scoped: a person keeps one inbox across every venue
    they work. The defaults are deliberately asymmetric — a *daily digest* is on
    by default (so a new operator gets a morning briefing without configuring
    anything), while *immediate* per-event email is off by default. That default
    matters: hundreds of existing tenants have no preference row, so treating a
    missing row as "immediate email off" keeps every prior notification path
    silent-by-default and prevents a flood of mail the moment this ships.
    """

    user = models.OneToOneField(
        USER_MODEL, on_delete=models.CASCADE, related_name="notification_preference"
    )
    email_immediate = models.BooleanField(default=False)
    daily_digest = models.BooleanField(default=True)
    sms_immediate = models.BooleanField(default=False)
    push_immediate = models.BooleanField(default=True)
    phone_number = models.CharField(max_length=32, blank=True)

    def __str__(self) -> str:
        return f"prefs<{self.user}>"


class NotificationPolicy(TenantScoped):
    """DEPRECATED — not evaluated at runtime.

    Notifications are driven by ``notify_managers`` / ``NotificationPreference``
    and ``EscalationRule``. Kept for existing rows only; do not add new policies
    expecting them to fire.
    """

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="notification_policies")
    name = models.CharField(max_length=160)
    rules = models.JSONField(default=dict, blank=True)
    version = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class EscalationRule(TenantScoped):
    """Fires a notification when something stays unattended past a threshold."""

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="escalation_rules")
    name = models.CharField(max_length=160)
    target = models.CharField(max_length=80, choices=EscalationTarget.choices)
    minimum_severity = models.PositiveSmallIntegerField(
        choices=Priority.choices, default=Priority.MEDIUM
    )
    threshold_minutes = models.PositiveIntegerField(default=15)
    recipient_tier = models.PositiveSmallIntegerField(
        choices=CapabilityTier.choices, default=CapabilityTier.MANAGER
    )
    recipients = models.JSONField(
        default=list, blank=True, help_text="Extra email addresses beyond the recipient tier."
    )
    quiet_hours = models.JSONField(
        default=dict, blank=True, help_text='e.g. {"start": "23:00", "end": "07:00"}'
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["location", "is_active", "target"])]

    def __str__(self) -> str:
        return f"{self.name} (+{self.threshold_minutes}m)"

    def in_quiet_hours(self, moment: datetime) -> bool:
        """Quiet hours are expressed in the venue's local wall clock."""
        start_raw = (self.quiet_hours or {}).get("start")
        end_raw = (self.quiet_hours or {}).get("end")
        if not start_raw or not end_raw:
            return False
        local = moment.astimezone(ZoneInfo(self.location.timezone)).time()
        start = time.fromisoformat(start_raw)
        end = time.fromisoformat(end_raw)
        if start <= end:
            return start <= local < end
        # Window wraps midnight (23:00 -> 07:00).
        return local >= start or local < end


class EscalationOccurrence(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="escalation_occurrences")
    rule = models.ForeignKey(EscalationRule, on_delete=models.CASCADE, related_name="occurrences")
    target_type = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    threshold_minutes = models.PositiveIntegerField()
    notified_count = models.PositiveIntegerField(default=0)
    fired_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-fired_at"]
        constraints = [
            # One row per (rule, target, threshold) is what makes the sweep
            # idempotent: re-running it cannot re-notify for the same crossing.
            models.UniqueConstraint(
                fields=["rule", "target_type", "target_id", "threshold_minutes"],
                name="uniq_escalation_threshold_crossing",
            )
        ]


def default_token_prefix() -> str:
    """Unique-per-row default so the column can be added without a backfill."""
    return secrets.token_hex(ApiToken.PREFIX_LENGTH // 2)


class ApiToken(TenantScoped):
    """Bearer credential for machine access, scoped to one location.

    The plaintext secret is returned exactly once, at issue time; only its
    SHA-256 digest is stored. A public prefix is kept in the clear so lookup is
    an indexed hit rather than a scan-and-compare over every token.
    """

    PREFIX_LENGTH = 8

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="api_tokens")
    owner = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="api_tokens")
    name = models.CharField(max_length=120)
    prefix = models.CharField(max_length=16, default=default_token_prefix)
    secret_hash = models.CharField(max_length=128)
    scopes = models.JSONField(default=list)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["prefix"], name="uniq_api_token_prefix"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.prefix}…)"

    @staticmethod
    def _digest(secret: str) -> str:
        return hashlib.sha256(secret.encode()).hexdigest()

    @classmethod
    def issue(cls, *, location, owner, name: str, scopes: list[str], expires_at=None, actor=None):
        for scope in scopes:
            if scope not in ApiScope.values:
                raise ValidationError({"scopes": f"Unknown scope: {scope}"})
        prefix = secrets.token_hex(cls.PREFIX_LENGTH // 2)
        secret = secrets.token_urlsafe(32)
        token = cls.objects.create(
            organization=location.organization,
            location=location,
            owner=owner,
            name=name,
            scopes=scopes,
            prefix=prefix,
            expires_at=expires_at,
            secret_hash=cls._digest(secret),
        )
        AuditEvent.record(token, AuditVerb.TOKEN_ISSUED, actor=actor or owner, meta={"scopes": scopes})
        return token, f"{prefix}.{secret}"

    @property
    def is_active(self) -> bool:
        if self.revoked_at is not None:
            return False
        return not (self.expires_at and self.expires_at <= timezone.now())

    def matches(self, secret: str) -> bool:
        """Constant-time secret comparison. Does NOT imply the token is usable."""
        return secrets.compare_digest(self.secret_hash, self._digest(secret))

    def has_scope(self, scope: str) -> bool:
        return scope in (self.scopes or [])

    def revoke(self, actor=None) -> None:
        self.revoked_at = timezone.now()
        AuditEvent.record(self, AuditVerb.TOKEN_REVOKED, actor=actor)

    #: last_used_at is for forensics, not accounting. Stamping it on every call
    #: put a row UPDATE on the hot path of every authenticated API request.
    USE_STAMP_INTERVAL = timedelta(minutes=5)

    def mark_used(self, ip: str | None = None) -> None:
        now = timezone.now()
        if (
            self.last_used_at is not None
            and self.last_used_ip == ip
            and now - self.last_used_at < self.USE_STAMP_INTERVAL
        ):
            return
        self.last_used_at = now
        self.last_used_ip = ip
        self.save(update_fields=["last_used_at", "last_used_ip", "updated_at"])


class IntegrationConnection(TenantScoped):
    """Credentials for an outbound provider.

    ``encrypted_secrets`` is Fernet-sealed at rest (see ``shifts.crypto``).
    Use :meth:`secrets` to read the plaintext dict.
    """

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="integrations")
    provider = models.CharField(max_length=80)
    status = models.CharField(
        max_length=40, choices=IntegrationStatus.choices, default=IntegrationStatus.CONFIGURED
    )
    config = models.JSONField(default=dict, blank=True)
    encrypted_secrets = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["provider"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "provider"], name="uniq_integration_per_location"
            )
        ]

    def __str__(self) -> str:
        return f"{self.provider} ({self.status})"

    def secrets(self) -> dict:
        from .crypto import open_secrets

        return open_secrets(self.encrypted_secrets)

    def set_secrets(self, data: dict) -> None:
        from .crypto import seal_secrets

        self.encrypted_secrets = seal_secrets(data or {})

    def save(self, *args, **kwargs):
        from .crypto import SecretDecryptionError, open_secrets, seal_secrets

        # Re-seal plaintext or already-sealed blobs so legacy rows upgrade on write.
        # Fail closed if ciphertext cannot be opened — never overwrite with {}.
        try:
            self.encrypted_secrets = seal_secrets(open_secrets(self.encrypted_secrets))
        except SecretDecryptionError:
            raise
        super().save(*args, **kwargs)

    def clean(self) -> None:
        super().clean()
        # Fail fast at config time so an operator sees the error in the form,
        # not as a silently failing dispatch. Delivery re-validates regardless,
        # because objects.create() skips clean() and DNS can change.
        if self.provider == "webhook" and (self.config or {}).get("url"):
            from .webhooks import validate_webhook_url

            try:
                validate_webhook_url(self.config["url"])
            except DomainError as exc:
                # full_clean() only collects ValidationError; a DomainError would
                # escape as a 500 in the admin instead of a field error.
                raise ValidationError({"config": str(exc)}) from exc


class ImportRun(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="import_runs")
    source = models.CharField(max_length=80, choices=ImportSource.choices)
    status = models.CharField(max_length=40, choices=RunState.choices, default=RunState.PENDING)
    idempotency_key = models.CharField(max_length=120)
    raw_snapshot = models.JSONField(default=dict, blank=True)
    rows_read = models.PositiveIntegerField(default=0)
    rows_applied = models.PositiveIntegerField(default=0)
    errors = models.JSONField(default=list, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # Replaying the same upstream payload must not double-apply it.
            models.UniqueConstraint(
                fields=["location", "source", "idempotency_key"],
                name="uniq_import_run_idempotency",
            )
        ]

    def __str__(self) -> str:
        return f"{self.source} import ({self.status})"


class ExportRun(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="export_runs")
    kind = models.CharField(max_length=80, choices=ExportKind.choices)
    status = models.CharField(max_length=40, choices=RunState.choices, default=RunState.PENDING)
    params = models.JSONField(default=dict, blank=True)
    artifact = models.FileField(upload_to="exports/%Y/%m/", null=True, blank=True)
    row_count = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "kind", "-created_at"])]

    def __str__(self) -> str:
        return f"{self.kind} export ({self.status})"


class ChecklistLibrary(TenantScoped):
    """A reusable, versioned set of checklists an org can import into a location."""

    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="uniq_library_name_per_org")
        ]

    def __str__(self) -> str:
        return self.name


class LibraryTemplateVersion(TenantScoped):
    library = models.ForeignKey(ChecklistLibrary, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    payload = models.JSONField(default=dict)
    notes = models.TextField(blank=True)
    published_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["library", "version"], name="uniq_library_version")
        ]

    def __str__(self) -> str:
        return f"{self.library} v{self.version}"


class TemplateImport(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="template_imports")
    source_version = models.ForeignKey(
        LibraryTemplateVersion, on_delete=models.PROTECT, related_name="imports"
    )
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_templates = models.JSONField(default=list)
    diverged = models.BooleanField(
        default=False,
        help_text="Set once the location edits an imported template, so later library "
        "versions do not silently overwrite local changes.",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.source_version} -> {self.location}"


class TemplateRollout(TenantScoped):
    """One library version pushed across many locations, with per-site tracking.

    ``import_library_template`` applies a version to a single location; a rollout
    is that fanned across a whole region or organization, so an above-store
    leader can publish v3 to 40 sites and see which adopted it and which have
    diverged (local edits the import preserved rather than overwrote).
    """

    source_version = models.ForeignKey(
        LibraryTemplateVersion, on_delete=models.PROTECT, related_name="rollouts"
    )
    scope = models.CharField(max_length=20, choices=RolloutScope.choices)
    region = models.ForeignKey(
        Region, on_delete=models.SET_NULL, null=True, blank=True, related_name="rollouts"
    )
    state = models.CharField(
        max_length=20, choices=RolloutState.choices, default=RolloutState.PENDING
    )
    initiated_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    total = models.PositiveIntegerField(default=0)
    applied = models.PositiveIntegerField(default=0)
    diverged = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["organization", "state", "-created_at"])]

    def __str__(self) -> str:
        return f"Rollout of {self.source_version} ({self.get_scope_display()})"

    def recount(self) -> None:
        """Recompute counts and the terminal state from the target rows."""
        targets = self.targets.all()
        self.total = targets.count()
        self.applied = targets.filter(state=RolloutTargetState.APPLIED).count()
        self.diverged = targets.filter(state=RolloutTargetState.DIVERGED).count()
        self.failed = targets.filter(state=RolloutTargetState.FAILED).count()
        done = self.applied + self.diverged
        if self.failed and not done:
            self.state = RolloutState.FAILED
        elif self.failed:
            self.state = RolloutState.PARTIAL
        else:
            self.state = RolloutState.COMPLETED


class TemplateRolloutTarget(TenantScoped):
    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, related_name="rollout_targets"
    )
    rollout = models.ForeignKey(TemplateRollout, on_delete=models.CASCADE, related_name="targets")
    state = models.CharField(
        max_length=20, choices=RolloutTargetState.choices, default=RolloutTargetState.PENDING
    )
    template_import = models.ForeignKey(
        TemplateImport, on_delete=models.SET_NULL, null=True, blank=True
    )
    diverged_items = models.JSONField(default=list, blank=True)
    detail = models.TextField(blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["location__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["rollout", "location"], name="uniq_rollout_target_location"
            )
        ]

    def __str__(self) -> str:
        return f"{self.location} · {self.get_state_display()}"


class SupportAction(TenantScoped):
    """Break-glass record: what a support operator did inside a tenant, and why."""

    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, null=True, blank=True, related_name="support_actions"
    )
    action = models.CharField(max_length=120)
    reason = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "-created_at"])]

    def __str__(self) -> str:
        return f"{self.action} by {self.actor}"


class DataRetentionPolicy(TenantScoped):
    MIN_EVIDENCE_DAYS = 30
    MIN_MANAGER_LOG_DAYS = 90
    MIN_AUDIT_DAYS = 365
    MIN_EXPORTS_DAYS = 7
    MIN_TEMPERATURE_LOG_DAYS = 30

    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, null=True, blank=True, related_name="retention_policies"
    )
    evidence_days = models.PositiveIntegerField(default=365)
    manager_log_days = models.PositiveIntegerField(default=1095)
    audit_days = models.PositiveIntegerField(default=2555)
    exports_days = models.PositiveIntegerField(default=90)
    temperature_log_days = models.PositiveIntegerField(default=1095)
    last_applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "data retention policies"
        constraints = [
            models.UniqueConstraint(
                fields=["location"], name="uniq_retention_policy_per_location"
            )
        ]

    def __str__(self) -> str:
        return f"Retention for {self.location or self.organization}"

    def clean(self):
        from django.core.exceptions import ValidationError

        floors = {
            "evidence_days": self.MIN_EVIDENCE_DAYS,
            "manager_log_days": self.MIN_MANAGER_LOG_DAYS,
            "audit_days": self.MIN_AUDIT_DAYS,
            "exports_days": self.MIN_EXPORTS_DAYS,
            "temperature_log_days": self.MIN_TEMPERATURE_LOG_DAYS,
        }
        errors = {}
        for field, minimum in floors.items():
            value = getattr(self, field)
            if value is not None and value < minimum:
                errors[field] = f"Must be at least {minimum} days."
        if errors:
            raise ValidationError(errors)


class AppliedMutation(TenantScoped):
    """One offline mutation, applied exactly once.

    Replaces a single ``idempotency_key`` column on TaskInstance, which could
    only remember the most recent replay: queueing start(K1) then complete(K2)
    left the task holding K2, so a re-delivered K1 was no longer recognised as a
    duplicate and surfaced as a phantom conflict. A blank key also matched every
    task that had never been replayed, silently discarding real work.

    The unique constraint -- not a read-then-write check -- is what makes replay
    idempotent under concurrent delivery from the same tablet.
    """

    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, related_name="applied_mutations"
    )
    task = models.ForeignKey(
        TaskInstance, on_delete=models.CASCADE, null=True, blank=True, related_name="applied_mutations"
    )
    idempotency_key = models.CharField(max_length=120)
    action = models.CharField(max_length=40)
    result_state = models.CharField(max_length=40, blank=True)
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "idempotency_key"], name="uniq_applied_mutation_key"
            ),
            models.CheckConstraint(
                condition=~models.Q(idempotency_key=""),
                name="applied_mutation_key_not_blank",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action} ({self.idempotency_key})"


class OfflineReplayConflict(TenantScoped):
    """A queued offline mutation that could not be applied on replay."""

    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="offline_conflicts")
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    idempotency_key = models.CharField(max_length=120)
    kind = models.CharField(max_length=40, choices=ConflictKind.choices)
    target_type = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    request_payload = models.JSONField(default=dict)
    preserved_evidence_ids = models.JSONField(default=list)
    detail = models.TextField(blank=True)
    resolved_by = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="resolved_conflicts"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "resolved_at"])]

    def __str__(self) -> str:
        return f"{self.kind} on {self.target_type}#{self.target_id}"


class AppendOnlyViolation(Exception):
    """Raised on any attempt to mutate or remove an append-only record."""


class AppendOnlyQuerySet(models.QuerySet):
    """Blocks the bulk paths that a delete() override on the model misses.

    Model.delete() is never consulted by QuerySet.delete() or by cascades, so
    the override alone left `AuditEvent.objects.all().delete()` working.
    """

    def delete(self):
        raise AppendOnlyViolation(f"{self.model.__name__} is append-only.")

    def update(self, **kwargs):
        raise AppendOnlyViolation(f"{self.model.__name__} is append-only.")

    def purge_for_retention(self, before):
        """The one sanctioned removal path, used by the retention job.

        Calls straight through to the base delete: self.filter() returns another
        AppendOnlyQuerySet, whose delete() would refuse.
        """
        return models.QuerySet.delete(self.filter(created_at__lt=before))

    def purge_for_organization(self, organization):
        """Sanctioned removal of one organization's audit trail, for GDPR/CCPA
        offboarding. Same escape hatch as retention: the append-only guard is a
        safety net against accidental deletion, not a barrier to a deliberate,
        auditable erasure request.

        Matches on either the org column or the location's org, so an event tied
        only to a location (org left null) is still cleared -- otherwise the
        location's own delete would trip its PROTECT edge."""
        return models.QuerySet.delete(
            self.filter(
                models.Q(organization=organization)
                | models.Q(location__organization=organization)
            )
        )


class AuditEvent(TimeStamped):
    """Immutable record of who did what.

    Retention is enforced by a scheduled job using the raw SQL escape hatch in
    shifts.tasks, not by application code paths that could be reached from a
    request. Deployments should additionally withhold DELETE on this table from
    the application's database role -- application-level guards are a safety
    net, not a security boundary.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.PROTECT, related_name="audit_events", null=True, blank=True
    )
    location = models.ForeignKey(
        Location, on_delete=models.PROTECT, related_name="audit_events", null=True, blank=True
    )
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    verb = models.CharField(max_length=60, choices=AuditVerb.choices)
    target_type = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    meta = models.JSONField(default=dict, blank=True)

    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["location", "-created_at"]),
            models.Index(fields=["target_type", "target_id"]),
            models.Index(fields=["verb", "-created_at"]),
        ]

    @classmethod
    def record(cls, obj, verb: str, actor=None, meta: dict[str, Any] | None = None):
        return cls.objects.create(
            organization=getattr(obj, "organization", None),
            location=getattr(obj, "location", None),
            actor=actor if getattr(actor, "is_authenticated", False) else None,
            verb=verb,
            target_type=obj.__class__.__name__,
            target_id=str(obj.pk),
            meta=meta or {},
        )

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation("AuditEvent is append-only.")

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation("AuditEvent is append-only; it cannot be edited.")
        return super().save(*args, **kwargs)


class DomainEvent(TimeStamped):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="domain_events", null=True, blank=True
    )
    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, related_name="domain_events", null=True, blank=True
    )
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    event_type = models.CharField(max_length=100)
    target_type = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    payload = models.JSONField(default=dict, blank=True)

    @classmethod
    def record(
        cls,
        obj,
        event_type: str,
        actor=None,
        payload: dict[str, Any] | None = None,
    ):
        event = cls.objects.create(
            organization=getattr(obj, "organization", None),
            location=getattr(obj, "location", None),
            actor=actor,
            event_type=event_type,
            target_type=obj.__class__.__name__,
            target_id=str(obj.pk),
            payload=payload or {},
        )
        OutboxEvent.objects.create(
            organization=event.organization,
            event_type=event_type,
            payload={
                "domain_event_id": event.id,
                "target_type": event.target_type,
                "target_id": event.target_id,
                **event.payload,
            },
        )
        return event


class OutboxEvent(TimeStamped):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="outbox_events", null=True, blank=True
    )
    event_type = models.CharField(max_length=100)
    payload = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=20, choices=OutboxState.choices, default=OutboxState.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=8)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    locked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        ordering = ["next_attempt_at"]
        indexes = [models.Index(fields=["state", "next_attempt_at"])]

    #: A worker that dies mid-publish leaves its row in PROCESSING. Without a
    #: lease, drain_outbox never looks at it again and the event is lost.
    LEASE = timedelta(minutes=5)

    def backoff_seconds(self) -> int:
        return min(2 ** self.attempts, 3600)


class RosterAssignment(TenantScoped):
    """A read-only work block synced from an external labor scheduler.

    Shift OS does not own employee scheduling — these rows power the dashboard
    "who's on tonight" strip and labor API for 7shifts / HotSchedules / Sling /
    When I Work (and CSV roster imports).
    """

    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, related_name="roster_assignments"
    )
    provider = models.CharField(max_length=40)
    external_id = models.CharField(max_length=120)
    employee_name = models.CharField(max_length=160)
    employee_email = models.EmailField(blank=True)
    role = models.CharField(max_length=120, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    raw = models.JSONField(default=dict, blank=True)
    synced_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["starts_at", "employee_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "provider", "external_id"],
                name="uniq_roster_external_per_location",
            )
        ]
        indexes = [
            models.Index(fields=["location", "starts_at", "ends_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.employee_name} ({self.provider})"


class PushSubscription(TimeStamped):
    """A browser Web Push subscription for one user."""

    user = models.ForeignKey(
        USER_MODEL, on_delete=models.CASCADE, related_name="push_subscriptions"
    )
    endpoint = models.URLField(max_length=500, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user_agent = models.CharField(max_length=240, blank=True)

    def as_subscription_info(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": self.p256dh, "auth": self.auth},
        }

    def __str__(self) -> str:
        return f"push<{self.user_id}>"
