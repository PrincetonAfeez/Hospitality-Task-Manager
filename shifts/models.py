"""Domain models for Shift OS.

The application keeps business rules close to the data, while write orchestration
lives in services. Transition methods validate source state, mutate the record,
and write audit/domain events; callers wrap them in transactions.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime
from datetime import time
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from .enums import (
    AuditVerb,
    AvailabilityState,
    CapabilityTier,
    ConflictKind,
    DONE_TASK_STATES,
    EvidenceKind,
    EvidenceStatus,
    IncidentCategory,
    LogCategory,
    NotificationVerb,
    OutboxState,
    Priority,
    RecoveryActionKind,
    ResolutionState,
    ShiftKind,
    ShiftState,
    TaskState,
    Visibility,
)

USER_MODEL = settings.AUTH_USER_MODEL


class DomainError(Exception):
    """Raised when a guarded domain transition is not legal."""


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


class TenantScoped(TimeStamped):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="%(class)ss"
    )

    class Meta:
        abstract = True


class Location(TenantScoped):
    name = models.CharField(max_length=200)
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


class ShiftTemplate(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="shift_templates")
    name = models.CharField(max_length=160)
    kind = models.CharField(max_length=20, choices=ShiftKind.choices, default=ShiftKind.SERVICE)
    version = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)
    starts_at_local = models.TimeField()
    ends_at_local = models.TimeField()
    materialization_horizon_days = models.PositiveIntegerField(default=14)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["location", "name", "version"], name="uniq_shift_template_version"
            )
        ]

    def __str__(self) -> str:
        return f"{self.name} v{self.version}"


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
    phase = models.CharField(max_length=20, choices=ShiftState.choices)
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
    stations = models.ManyToManyField(Station, blank=True, related_name="template_items")
    due_offset_minutes = models.IntegerField(null=True, blank=True)
    evidence_kinds = models.JSONField(default=list, blank=True)
    requires_verification = models.BooleanField(default=False)
    blocks_phase_exit = models.BooleanField(default=False)
    priority = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self) -> str:
        return self.title


class RecurringRule(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="recurring_rules")
    shift_template = models.ForeignKey(
        ShiftTemplate, on_delete=models.CASCADE, related_name="recurring_rules"
    )
    name = models.CharField(max_length=160)
    days_of_week = models.JSONField(default=list)
    active_from = models.DateField()
    active_until = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self) -> str:
        return self.name


class Shift(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="shifts")
    template = models.ForeignKey(
        ShiftTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="shifts"
    )
    template_version = models.PositiveIntegerField(default=1)
    business_date = models.DateField()
    kind = models.CharField(max_length=20, choices=ShiftKind.choices, default=ShiftKind.SERVICE)
    local_start = models.DateTimeField()
    local_end = models.DateTimeField()
    utc_start = models.DateTimeField()
    utc_end = models.DateTimeField()
    state = models.CharField(max_length=24, choices=ShiftState.choices, default=ShiftState.SCHEDULED)
    manager = models.ForeignKey(
        USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="managed_shifts"
    )
    opened_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-business_date", "local_start"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "business_date", "kind"], name="uniq_shift_location_date_kind"
            )
        ]
        indexes = [
            models.Index(fields=["location", "state"]),
            models.Index(fields=["location", "business_date"]),
        ]

    def __str__(self) -> str:
        return f"{self.location} {self.business_date} {self.get_kind_display()}"

    def _require_state(self, *states: str) -> None:
        if self.state not in states:
            raise DomainError(f"Shift must be in {states}; got {self.state}.")

    def required_open_tasks_done(self) -> bool:
        return not self.tasks.filter(
            phase=ShiftState.OPENING, blocks_phase_exit=True
        ).exclude(state__in=DONE_TASK_STATES).exists()

    def required_close_tasks_done(self) -> bool:
        return not self.tasks.filter(
            phase=ShiftState.CLOSING, blocks_phase_exit=True
        ).exclude(state__in=DONE_TASK_STATES).exists()

    def start_opening(self, actor=None) -> None:
        self._require_state(ShiftState.SCHEDULED)
        self.state = ShiftState.OPENING
        AuditEvent.record(self, AuditVerb.SHIFT_OPENING, actor=actor)
        DomainEvent.record(self, "ShiftOpened", actor=actor)

    def open_service(self, actor=None) -> None:
        self._require_state(ShiftState.OPENING)
        if not self.required_open_tasks_done():
            raise DomainError("Blocking opening tasks are incomplete.")
        self.state = ShiftState.OPEN
        self.opened_at = timezone.now()
        AuditEvent.record(self, AuditVerb.SHIFT_OPENED, actor=actor)
        DomainEvent.record(self, "ShiftOpened", actor=actor)

    def force_open(self, reason: str, actor=None) -> None:
        self._require_state(ShiftState.OPENING)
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
        AuditEvent.record(self, AuditVerb.SHIFT_FORCE_OPENED, actor=actor, meta={"reason": reason})
        DomainEvent.record(self, "ShiftForceOpened", actor=actor, payload={"reason": reason})

    def start_closing(self, actor=None) -> None:
        self._require_state(ShiftState.OPEN)
        self.state = ShiftState.CLOSING
        AuditEvent.record(self, AuditVerb.SHIFT_CLOSING, actor=actor)

    def close_out(self, actor=None) -> None:
        self._require_state(ShiftState.CLOSING)
        if not self.required_close_tasks_done():
            raise DomainError("Blocking closing tasks are incomplete.")
        self.state = ShiftState.CLOSED
        self.closed_at = timezone.now()
        AuditEvent.record(self, AuditVerb.SHIFT_CLOSED, actor=actor)
        DomainEvent.record(self, "ShiftClosed", actor=actor)

    def force_close(self, reason: str, actor=None) -> None:
        self._require_state(ShiftState.CLOSING)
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
        AuditEvent.record(self, AuditVerb.SHIFT_FORCE_CLOSED, actor=actor, meta={"reason": reason})

    def cancel(self, reason: str, actor=None) -> None:
        self._require_state(ShiftState.SCHEDULED, ShiftState.OPENING)
        self.state = ShiftState.CANCELLED
        AuditEvent.record(self, AuditVerb.SHIFT_CANCELLED, actor=actor, meta={"reason": reason})

    def build_handoff_payload(self) -> dict[str, Any]:
        tasks = list(
            self.tasks.order_by("phase", "sort_order").values(
                "title", "phase", "state", "was_late", "priority"
            )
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
    phase = models.CharField(max_length=24, choices=ShiftState.choices)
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
    idempotency_key = models.CharField(max_length=120, blank=True)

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

    def evidence_satisfied(self) -> bool:
        required = set(self.evidence_kinds or [])
        if not required:
            return True
        existing = set(
            self.evidence.filter(status=EvidenceStatus.VALIDATED).values_list("kind", flat=True)
        )
        return required.issubset(existing)

    def start(self, actor=None) -> None:
        self._require_state(TaskState.PENDING, TaskState.REOPENED)
        self.state = TaskState.IN_PROGRESS
        self.assignee = actor
        AuditEvent.record(self, AuditVerb.TASK_STARTED, actor=actor)

    def complete(self, actor=None) -> None:
        self._require_state(TaskState.PENDING, TaskState.IN_PROGRESS, TaskState.OVERDUE, TaskState.REOPENED)
        now = timezone.now()
        self.was_late = self.state == TaskState.OVERDUE or bool(self.due_at and self.due_at < now)
        if self.due_at and self.due_at < now:
            self.late_seconds = int((now - self.due_at).total_seconds())
        self.completed_by = actor
        self.completed_at = now
        if self.evidence_satisfied():
            self.state = TaskState.COMPLETED
            AuditEvent.record(self, AuditVerb.TASK_COMPLETED, actor=actor, meta={"late": self.was_late})
            DomainEvent.record(self, "TaskCompleted", actor=actor, payload={"late": self.was_late})
        else:
            self.state = TaskState.COMPLETION_PENDING_EVIDENCE
            AuditEvent.record(self, AuditVerb.TASK_PENDING_EVIDENCE, actor=actor)

    def mark_overdue(self) -> None:
        self._require_state(TaskState.PENDING, TaskState.IN_PROGRESS)
        self.state = TaskState.OVERDUE
        AuditEvent.record(self, AuditVerb.TASK_OVERDUE, actor=None)
        DomainEvent.record(self, "TaskOverdue", actor=None)

    def maybe_promote_after_evidence(self, actor=None) -> None:
        if self.state == TaskState.COMPLETION_PENDING_EVIDENCE and self.evidence_satisfied():
            self.state = TaskState.COMPLETED
            AuditEvent.record(self, AuditVerb.TASK_COMPLETED, actor=actor, meta={"from_pending_evidence": True})
            DomainEvent.record(self, "TaskCompleted", actor=actor)

    def verify(self, actor=None) -> None:
        self._require_state(TaskState.COMPLETED)
        self.state = TaskState.VERIFIED
        self.verified_by = actor
        self.verified_at = timezone.now()
        AuditEvent.record(self, AuditVerb.TASK_VERIFIED, actor=actor)

    def skip(self, reason: str, actor=None) -> None:
        self._require_state(TaskState.PENDING, TaskState.IN_PROGRESS, TaskState.OVERDUE, TaskState.REOPENED)
        self.state = TaskState.SKIPPED
        AuditEvent.record(self, AuditVerb.TASK_SKIPPED, actor=actor, meta={"reason": reason})

    def reopen(self, reason: str, actor=None) -> None:
        self._require_state(TaskState.COMPLETED, TaskState.VERIFIED, TaskState.SKIPPED)
        self.state = TaskState.REOPENED
        AuditEvent.record(self, AuditVerb.TASK_REOPENED, actor=actor, meta={"reason": reason})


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
        ]

    def clean(self) -> None:
        if not self.task and not self.log_entry:
            raise ValidationError("Evidence must attach to a task or log entry.")

    def __str__(self) -> str:
        return f"{self.kind} evidence"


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
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "state", "severity"])]

    def resolve(self, actor=None) -> None:
        if self.state != ResolutionState.OPEN:
            raise DomainError("Only open incidents can be resolved.")
        self.state = ResolutionState.RESOLVED
        self.resolved_at = timezone.now()
        AuditEvent.record(self, AuditVerb.LOG_RESOLVED, actor=actor)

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


class ServiceStandard(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="service_standards")
    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)
    threshold_seconds = models.PositiveIntegerField(null=True, blank=True)
    cadence_minutes = models.PositiveIntegerField(null=True, blank=True)
    station = models.ForeignKey(Station, on_delete=models.SET_NULL, null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    def __str__(self) -> str:
        return self.name


class TimingCheck(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="timing_checks")
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="timing_checks")
    standard = models.ForeignKey(ServiceStandard, on_delete=models.CASCADE, related_name="timing_checks")
    observed_seconds = models.PositiveIntegerField(null=True, blank=True)
    expected_seconds = models.PositiveIntegerField(null=True, blank=True)
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    missed = models.BooleanField(default=False)


class StandardMiss(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="standard_misses")
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="standard_misses")
    standard = models.ForeignKey(ServiceStandard, on_delete=models.CASCADE, related_name="misses")
    timing_check = models.ForeignKey(TimingCheck, on_delete=models.SET_NULL, null=True, blank=True)
    station = models.ForeignKey(Station, on_delete=models.SET_NULL, null=True, blank=True)
    reason = models.CharField(max_length=240, blank=True)


class HandoffPacket(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="handoff_packets")
    shift = models.OneToOneField(Shift, on_delete=models.CASCADE, related_name="handoff_packet")
    snapshot = models.JSONField()
    frozen_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    def __str__(self) -> str:
        return f"Handoff for {self.shift}"


class HandoffDispatch(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="handoff_dispatches")
    packet = models.ForeignKey(HandoffPacket, on_delete=models.CASCADE, related_name="dispatches")
    idempotency_key = models.CharField(max_length=120)
    channel = models.CharField(max_length=40, default="email")
    recipient = models.CharField(max_length=200)
    status = models.CharField(max_length=40, default="pending")
    provider_response = models.JSONField(default=dict, blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    dispatched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["packet", "idempotency_key"], name="uniq_handoff_dispatch_idempotency"
            )
        ]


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


class NotificationPolicy(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="notification_policies")
    name = models.CharField(max_length=160)
    rules = models.JSONField(default=dict, blank=True)
    version = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)


class EscalationRule(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="escalation_rules")
    name = models.CharField(max_length=160)
    target = models.CharField(max_length=80)
    threshold_minutes = models.PositiveIntegerField(default=15)
    recipients = models.JSONField(default=list)
    quiet_hours = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)


class EscalationOccurrence(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="escalation_occurrences")
    rule = models.ForeignKey(EscalationRule, on_delete=models.CASCADE, related_name="occurrences")
    target_type = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    threshold_minutes = models.PositiveIntegerField()
    fired_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["rule", "target_type", "target_id", "threshold_minutes"],
                name="uniq_escalation_threshold_crossing",
            )
        ]


class ApiToken(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="api_tokens")
    owner = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="api_tokens")
    name = models.CharField(max_length=120)
    secret_hash = models.CharField(max_length=128)
    scopes = models.JSONField(default=list)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.GenericIPAddressField(null=True, blank=True)

    @classmethod
    def issue(cls, *, organization, location, owner, name: str, scopes: list[str]):
        secret = secrets.token_urlsafe(32)
        token = cls.objects.create(
            organization=organization,
            location=location,
            owner=owner,
            name=name,
            scopes=scopes,
            secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        )
        return token, secret

    def matches(self, secret: str) -> bool:
        return secrets.compare_digest(
            self.secret_hash, hashlib.sha256(secret.encode()).hexdigest()
        )

    def revoke(self, actor=None) -> None:
        self.revoked_at = timezone.now()
        AuditEvent.record(self, AuditVerb.TOKEN_REVOKED, actor=actor)


class IntegrationConnection(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="integrations")
    provider = models.CharField(max_length=80)
    status = models.CharField(max_length=40, default="configured")
    encrypted_secrets = models.JSONField(default=dict, blank=True)


class ImportRun(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="import_runs")
    source = models.CharField(max_length=80)
    status = models.CharField(max_length=40, default="pending")
    idempotency_key = models.CharField(max_length=120)
    raw_snapshot = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)


class ExportRun(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="export_runs")
    kind = models.CharField(max_length=80)
    status = models.CharField(max_length=40, default="pending")
    artifact = models.FileField(upload_to="exports/%Y/%m/", null=True, blank=True)
    created_by = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)


class ChecklistLibrary(TenantScoped):
    name = models.CharField(max_length=180)
    description = models.TextField(blank=True)


class LibraryTemplateVersion(TenantScoped):
    library = models.ForeignKey(ChecklistLibrary, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    payload = models.JSONField(default=dict)
    published_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["library", "version"], name="uniq_library_version")
        ]


class TemplateImport(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="template_imports")
    source_version = models.ForeignKey(LibraryTemplateVersion, on_delete=models.PROTECT)
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_templates = models.JSONField(default=list)
    diverged = models.BooleanField(default=False)


class SupportAction(TenantScoped):
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, null=True, blank=True, related_name="support_actions"
    )
    action = models.CharField(max_length=120)
    reason = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)


class DataRetentionPolicy(TenantScoped):
    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, null=True, blank=True, related_name="retention_policies"
    )
    evidence_days = models.PositiveIntegerField(default=365)
    manager_log_days = models.PositiveIntegerField(default=1095)
    audit_days = models.PositiveIntegerField(default=2555)
    exports_days = models.PositiveIntegerField(default=90)
    temperature_log_days = models.PositiveIntegerField(default=1095)


class OfflineReplayConflict(TenantScoped):
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name="offline_conflicts")
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    idempotency_key = models.CharField(max_length=120)
    kind = models.CharField(max_length=40, choices=ConflictKind.choices)
    target_type = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    request_payload = models.JSONField(default=dict)
    preserved_evidence_ids = models.JSONField(default=list)
    resolved_at = models.DateTimeField(null=True, blank=True)


class AuditEvent(TimeStamped):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="audit_events", null=True, blank=True
    )
    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, related_name="audit_events", null=True, blank=True
    )
    actor = models.ForeignKey(USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    verb = models.CharField(max_length=60, choices=AuditVerb.choices)
    target_type = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    meta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["location", "-created_at"])]

    @classmethod
    def record(cls, obj, verb: str, actor=None, meta: dict[str, Any] | None = None):
        return cls.objects.create(
            organization=getattr(obj, "organization", None),
            location=getattr(obj, "location", None),
            actor=actor,
            verb=verb,
            target_type=obj.__class__.__name__,
            target_id=str(obj.pk),
            meta=meta or {},
        )

    def delete(self, *args, **kwargs):
        raise NotImplementedError("AuditEvent is append-only.")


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
    next_attempt_at = models.DateTimeField(default=timezone.now)
    locked_at = models.DateTimeField(null=True, blank=True)


def aware_datetime(value: datetime) -> datetime:
    if timezone.is_aware(value):
        return value
    return timezone.make_aware(value)
