"""Domain model layer for Shift OS (Phase 0).

This is the heart of the system. Two state machines (Shift, TaskInstance) carry
guards and side effects; every transition writes an immutable AuditEvent, which
makes the activity feed a byproduct rather than a feature you maintain.

Conventions
-----------
* Multi-tenant from day one: TenantScoped attaches `organization` to every row.
* State is `protected=True` on FSM fields — you cannot assign it directly; the
  only way through a machine is its decorated transition methods, so guards and
  audit writes can never be bypassed.
* Call transitions inside `transaction.atomic()` so the state change, the audit
  row, and any spawned records commit (or roll back) together. See permissions
  / tasks for the call sites.

Dependencies: Django, django-fsm, Pillow (for the verification ImageField).
"""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone
from django_fsm import FSMField, transition, ConcurrentTransitionMixin

from .enums import (
    AuditVerb,
    CapabilityTier,
    LogCategory,
    LogStatus,
    OperationalRole,
    Priority,
    ShiftState,
    ShiftType,
    TaskStatus,
    TERMINAL_OR_DONE,
    VerificationKind,
)

USER = settings.AUTH_USER_MODEL


# --------------------------------------------------------------------------- #
# Abstract bases
# --------------------------------------------------------------------------- #
class TimeStamped(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Organization(TimeStamped):
    """Tenant root. One row today; the FK below makes 1,000 rows cheap later."""
    name = models.CharField(max_length=200)

    def __str__(self) -> str:
        return self.name


class TenantScoped(TimeStamped):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="%(class)ss"
    )

    class Meta:
        abstract = True


# --------------------------------------------------------------------------- #
# Org structure
# --------------------------------------------------------------------------- #
class Location(TenantScoped):
    """The restaurant. Single-location product, but a first-class entity."""
    name = models.CharField(max_length=200)
    # Restaurant-local timezone — the scheduler computes due times in this tz,
    # never server UTC. "5pm pre-shift" means 5pm where the bar is.
    timezone = models.CharField(max_length=64, default="America/Los_Angeles")

    def __str__(self) -> str:
        return self.name


class Area(TenantScoped):
    """A zone within a location: back bar, front bar, patio. Scopes tasks."""
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="areas")
    name = models.CharField(max_length=120)

    def __str__(self) -> str:
        return f"{self.location} · {self.name}"


class Membership(TenantScoped):
    """The contextual-authorization join, on TWO independent axes.

    operational_role -> which checklist tasks the user sees
    capability_tier  -> what the user is allowed to do

    A user may hold several operational roles at one location (e.g. bartender
    who can cover host), hence the unique constraint is per role, not per user.
    Effective tier for (user, location) is the max across their rows — resolved
    in permissions.py.
    """
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="memberships")
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="memberships")
    operational_role = models.CharField(max_length=20, choices=OperationalRole.choices)
    capability_tier = models.PositiveSmallIntegerField(
        choices=CapabilityTier.choices, default=CapabilityTier.STAFF
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "location", "operational_role"],
                name="uniq_membership_user_location_role",
            )
        ]

    def __str__(self) -> str:
        return f"{self.user} @ {self.location} ({self.operational_role}/{self.get_capability_tier_display()})"


# --------------------------------------------------------------------------- #
# Checklist catalog (the reusable, seeded definitions)
# --------------------------------------------------------------------------- #
class ChecklistTemplate(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="checklist_templates")
    name = models.CharField(max_length=200)
    shift_type = models.CharField(max_length=20, choices=ShiftType.choices)
    # Which lifecycle phase this checklist belongs to (OPENING or CLOSING, etc).
    phase = models.CharField(max_length=20, choices=ShiftState.choices)
    # null operational_role = applies to everyone on shift.
    operational_role = models.CharField(
        max_length=20, choices=OperationalRole.choices, null=True, blank=True
    )
    area = models.ForeignKey(
        Area, on_delete=models.SET_NULL, null=True, blank=True, related_name="checklist_templates"
    )

    def __str__(self) -> str:
        return f"{self.name} [{self.shift_type}/{self.phase}]"


class ChecklistItemTemplate(TenantScoped):
    template = models.ForeignKey(ChecklistTemplate, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=300)
    description = models.TextField(blank=True)
    priority = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    position = models.PositiveIntegerField(default=0)

    requires_photo = models.BooleanField(default=False)
    requires_temp = models.BooleanField(default=False)
    # If True, the task ends at COMPLETED only after manager sign-off (VERIFIED).
    requires_verification = models.BooleanField(default=False)
    # If True, an incomplete instance blocks the shift from leaving its phase.
    blocks_phase_exit = models.BooleanField(default=False)
    # Minutes after the shift's expected start before the task becomes OVERDUE.
    window_minutes = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["position"]

    def __str__(self) -> str:
        return self.title


# --------------------------------------------------------------------------- #
# Shift — state machine over the four verbs
# --------------------------------------------------------------------------- #
class Shift(ConcurrentTransitionMixin, TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="shifts")
    shift_type = models.CharField(max_length=20, choices=ShiftType.choices)
    business_date = models.DateField()
    expected_start = models.DateTimeField(null=True, blank=True)  # anchors task due times
    manager = models.ForeignKey(
        USER, on_delete=models.SET_NULL, null=True, related_name="managed_shifts"
    )

    state = FSMField(default=ShiftState.SCHEDULED, protected=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["location", "business_date", "shift_type"],
                name="uniq_shift_per_location_date_type",
            )
        ]

    def __str__(self) -> str:
        return f"{self.location} {self.shift_type} {self.business_date} [{self.state}]"

    # --- guards (defined before the transitions that reference them) -------- #
    def required_open_tasks_done(self) -> bool:
        return not self.tasks.filter(
            phase=ShiftState.OPENING, blocks_phase_exit=True
        ).exclude(status__in=TERMINAL_OR_DONE).exists()

    def required_close_tasks_done(self) -> bool:
        return not self.tasks.filter(
            phase=ShiftState.CLOSING, blocks_phase_exit=True
        ).exclude(status__in=TERMINAL_OR_DONE).exists()

    # --- transitions -------------------------------------------------------- #
    @transition(field=state, source=ShiftState.SCHEDULED, target=ShiftState.OPENING)
    def start_opening(self, by):
        AuditEvent.record(self, AuditVerb.SHIFT_OPENING, actor=by)

    @transition(
        field=state, source=ShiftState.OPENING, target=ShiftState.OPEN,
        conditions=[required_open_tasks_done],
    )
    def open_service(self, by):
        self.opened_at = timezone.now()
        AuditEvent.record(self, AuditVerb.SHIFT_OPENED, actor=by)

    @transition(field=state, source=ShiftState.OPENING, target=ShiftState.OPEN)
    def force_open(self, by, reason: str):
        """Open despite incomplete required tasks — the doors open at 11 anyway.
        Captures the override as a flagged manager-log entry, never silent."""
        self.opened_at = timezone.now()
        ManagerLogEntry.objects.create(
            organization=self.organization, location=self.location, shift=self,
            author=by, category=LogCategory.INCIDENT,
            body=f"Force-opened with required tasks incomplete: {reason}",
            carry_forward=True,
        )
        AuditEvent.record(self, AuditVerb.SHIFT_FORCE_OPENED, actor=by, meta={"reason": reason})

    @transition(field=state, source=ShiftState.OPEN, target=ShiftState.CLOSING)
    def start_closing(self, by):
        AuditEvent.record(self, AuditVerb.SHIFT_CLOSING, actor=by)

    @transition(
        field=state, source=ShiftState.CLOSING, target=ShiftState.CLOSED,
        conditions=[required_close_tasks_done],
    )
    def close_out(self, by):
        self.closed_at = timezone.now()
        AuditEvent.record(self, AuditVerb.SHIFT_CLOSED, actor=by)

    @transition(field=state, source=ShiftState.CLOSED, target=ShiftState.HANDED_OFF)
    def hand_off(self, by):
        """Projection-then-snapshot: the live dashboard is a projection, but the
        handoff freezes its content at dispatch so it can't change afterward."""
        Handoff.objects.create(
            organization=self.organization, shift=self,
            content=self.build_handoff_payload(),
            delivered_to=self.next_manager(),
        )
        AuditEvent.record(self, AuditVerb.SHIFT_HANDED_OFF, actor=by)

    @transition(field=state, source=ShiftState.SCHEDULED, target=ShiftState.CANCELLED)
    def cancel(self, by, reason: str):
        AuditEvent.record(self, AuditVerb.SHIFT_CANCELLED, actor=by, meta={"reason": reason})

    # --- helpers ------------------------------------------------------------ #
    def build_handoff_payload(self) -> dict:
        completed = list(
            self.tasks.filter(status__in=[TaskStatus.COMPLETED, TaskStatus.VERIFIED])
            .values("title", "was_late")
        )
        open_items = list(
            ManagerLogEntry.open_carryforward(self.location).values("category", "body")
        )
        return {
            "completed": completed,
            "open_items": open_items,
            "frozen_at": timezone.now().isoformat(),
        }

    def next_manager(self):
        """The next scheduled manager at this location. Stub: wire to the
        schedule integration in Phase 4; for now returns None safely."""
        return None


# --------------------------------------------------------------------------- #
# TaskInstance — state machine with the automatic OVERDUE transition
# --------------------------------------------------------------------------- #
class TaskInstance(ConcurrentTransitionMixin, TenantScoped):
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="tasks")
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="tasks")
    template_item = models.ForeignKey(
        ChecklistItemTemplate, on_delete=models.SET_NULL, null=True, related_name="instances"
    )

    # Denormalized at materialization for fast, scoped floor queries.
    title = models.CharField(max_length=300)
    phase = models.CharField(max_length=20, choices=ShiftState.choices)
    operational_role = models.CharField(
        max_length=20, choices=OperationalRole.choices, null=True, blank=True
    )
    area = models.ForeignKey(Area, on_delete=models.SET_NULL, null=True, blank=True)
    priority = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)

    requires_photo = models.BooleanField(default=False)
    requires_temp = models.BooleanField(default=False)
    requires_verification = models.BooleanField(default=False)
    blocks_phase_exit = models.BooleanField(default=False)
    due_at = models.DateTimeField(null=True, blank=True)

    status = FSMField(default=TaskStatus.PENDING, protected=True)
    was_late = models.BooleanField(default=False)

    claimed_by = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    completed_by = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    completed_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        constraints = [
            # Idempotent materialization: re-running the scheduler can't duplicate.
            models.UniqueConstraint(
                fields=["shift", "template_item"], name="uniq_task_per_shift_item"
            )
        ]
        indexes = [models.Index(fields=["status", "due_at"])]  # the sweep's query

    def __str__(self) -> str:
        return f"{self.title} [{self.status}]"

    # --- guard -------------------------------------------------------------- #
    def evidence_satisfied(self) -> bool:
        if self.requires_photo and not self.verifications.filter(kind=VerificationKind.PHOTO).exists():
            return False
        if self.requires_temp and not self.verifications.filter(kind=VerificationKind.TEMPERATURE).exists():
            return False
        return True

    # --- transitions -------------------------------------------------------- #
    @transition(field=status, source=TaskStatus.PENDING, target=TaskStatus.IN_PROGRESS)
    def claim(self, by):
        self.claimed_by = by
        AuditEvent.record(self, AuditVerb.TASK_CLAIMED, actor=by)

    @transition(
        field=status,
        source=[TaskStatus.PENDING, TaskStatus.IN_PROGRESS, TaskStatus.OVERDUE],
        target=TaskStatus.COMPLETED,
        conditions=[evidence_satisfied],
    )
    def complete(self, by):
        # status is still the SOURCE here; django-fsm sets the target after this
        # method returns, so this correctly captures whether we were overdue.
        self.was_late = self.status == TaskStatus.OVERDUE
        self.completed_by = by
        self.completed_at = timezone.now()
        AuditEvent.record(self, AuditVerb.TASK_COMPLETED, actor=by, meta={"late": self.was_late})

    @transition(
        field=status,
        source=[TaskStatus.PENDING, TaskStatus.IN_PROGRESS],
        target=TaskStatus.OVERDUE,
    )
    def mark_overdue(self):
        # actor=None => the system (Beat sweep) did this, not a person.
        AuditEvent.record(self, AuditVerb.TASK_OVERDUE, actor=None)

    @transition(field=status, source=TaskStatus.COMPLETED, target=TaskStatus.VERIFIED)
    def verify(self, by):
        # Manager-tier check lives in the view/serializer (it's about WHO calls,
        # not about the data's state) — keeping authz out of the machine.
        self.verified_by = by
        AuditEvent.record(self, AuditVerb.TASK_VERIFIED, actor=by)

    @transition(
        field=status,
        source=[TaskStatus.PENDING, TaskStatus.IN_PROGRESS, TaskStatus.OVERDUE],
        target=TaskStatus.SKIPPED,
    )
    def skip(self, by, reason: str):
        AuditEvent.record(self, AuditVerb.TASK_SKIPPED, actor=by, meta={"reason": reason})


class Verification(TenantScoped):
    """Evidence attached to a task completion: photo, temperature, or signature."""
    task = models.ForeignKey(TaskInstance, on_delete=models.CASCADE, related_name="verifications")
    kind = models.CharField(max_length=20, choices=VerificationKind.choices)
    photo = models.ImageField(upload_to="verifications/", null=True, blank=True)
    temperature_c = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    note = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, related_name="+")

    def __str__(self) -> str:
        return f"{self.get_kind_display()} for {self.task_id}"


# --------------------------------------------------------------------------- #
# Manager log (the killer feature) + handoff
# --------------------------------------------------------------------------- #
class ManagerLogEntry(ConcurrentTransitionMixin, TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="log_entries")
    shift = models.ForeignKey(Shift, on_delete=models.SET_NULL, null=True, blank=True, related_name="log_entries")
    author = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, related_name="+")
    category = models.CharField(max_length=20, choices=LogCategory.choices, default=LogCategory.NOTE)
    body = models.TextField()
    carry_forward = models.BooleanField(default=True)
    status = FSMField(default=LogStatus.OPEN, protected=True)
    resolved_by = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["location", "status"])]

    def __str__(self) -> str:
        return f"[{self.get_category_display()}] {self.body[:40]}"

    @classmethod
    def open_carryforward(cls, location):
        """Carry-forward is a QUERY, not a copy: unresolved entries simply keep
        surfacing on later shifts until someone resolves them."""
        return cls.objects.filter(location=location, status=LogStatus.OPEN, carry_forward=True)

    @transition(field=status, source=LogStatus.OPEN, target=LogStatus.RESOLVED)
    def resolve(self, by):
        self.resolved_by = by
        self.resolved_at = timezone.now()
        AuditEvent.record(self, AuditVerb.LOG_RESOLVED, actor=by)


class Handoff(TenantScoped):
    shift = models.OneToOneField(Shift, on_delete=models.CASCADE, related_name="handoff")
    content = models.JSONField()  # frozen snapshot — see Shift.hand_off
    delivered_to = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, related_name="+")
    dispatched_at = models.DateTimeField(null=True, blank=True)  # set when actually sent

    def __str__(self) -> str:
        return f"Handoff for {self.shift_id}"


# --------------------------------------------------------------------------- #
# Append-only audit / event substrate (the activity feed rides on this)
# --------------------------------------------------------------------------- #
class AuditEvent(TimeStamped):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="audit_events", null=True)
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="audit_events", null=True, blank=True)
    actor = models.ForeignKey(USER, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")  # null = system
    verb = models.CharField(max_length=40, choices=AuditVerb.choices)
    target_type = models.CharField(max_length=60)
    target_id = models.CharField(max_length=64)
    meta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "-created_at"])]

    def __str__(self) -> str:
        return f"{self.verb} {self.target_type}:{self.target_id}"

    @classmethod
    def record(cls, obj, verb, actor=None, meta=None):
        """Called inside every transition. Wrap the transition + save in
        transaction.atomic() at the call site so the event and the state change
        commit together."""
        return cls.objects.create(
            organization=getattr(obj, "organization", None),
            location=getattr(obj, "location", None),
            actor=actor,
            verb=verb,
            target_type=obj.__class__.__name__,
            target_id=str(obj.pk),
            meta=meta or {},
        )

    def delete(self, *args, **kwargs):  # append-only: never deleted
        raise NotImplementedError("AuditEvent is append-only and cannot be deleted.")
