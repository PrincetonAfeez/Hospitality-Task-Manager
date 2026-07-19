"""Transactional write workflows for Shift OS.

Every function here owns its transaction and re-reads its target under a row
lock before mutating it. See `locked()` for the caveat about SQLite.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import tempfile
import urllib.error
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterable

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Prefetch, Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.text import slugify

from .business_time import business_date_for
from .enums import (
    ACTIVE_SHIFT_STATES,
    OPEN_CAPA_STATES,
    AuditVerb,
    AvailabilityState,
    CapabilityTier,
    ConflictKind,
    CorrectiveActionKind,
    CorrectiveActionSource,
    EscalationTarget,
    EvidenceKind,
    EvidenceStatus,
    ExportKind,
    ImportSource,
    IncidentCategory,
    IntegrationStatus,
    LogCategory,
    NotificationVerb,
    OutboxState,
    Priority,
    ResolutionState,
    RolloutScope,
    RolloutState,
    RolloutTargetState,
    RunState,
    SHIFT_TRANSITIONS,
    ShiftState,
    TaskState,
)
from . import webhooks
from .evidence import validate_evidence
from django.db import models

from .models import (
    ApiToken,
    AppliedMutation,
    AuditEvent,
    AvailabilityEvent,
    ChecklistTemplate,
    CorrectiveAction,
    DomainError,
    DomainEvent,
    EightySixItem,
    EscalationOccurrence,
    EscalationRule,
    EvidenceArtifact,
    ExportRun,
    GuestRecoveryAction,
    HandoffDispatch,
    HandoffPacket,
    ImportRun,
    Incident,
    IntegrationConnection,
    LibraryTemplateVersion,
    Location,
    ManagerLogEntry,
    Notification,
    OfflineReplayConflict,
    OutboxEvent,
    RecurringRule,
    ServiceStandard,
    Shift,
    StandardMiss,
    SupportAction,
    TaskInstance,
    TemplateImport,
    TemplateItem,
    TemplateRollout,
    TemplateRolloutTarget,
    TimingCheck,
)
from .policies import can_see_task, require_member, require_tier

logger = logging.getLogger(__name__)


class WebhookDeliveryError(Exception):
    """A subscriber did not accept an outbox event; drain_outbox will retry."""


def enqueue_on_commit(task, *args, **kwargs) -> None:
    """Schedule a Celery task after commit without coupling the request to the
    broker.

    ``apply_async(retry=False)`` fails fast if the broker is unreachable rather
    than blocking the web worker through a long reconnect loop, and the failure
    is logged and swallowed -- the source row stays in its PENDING state for
    ``reconcile_pending_jobs`` to pick up later. In eager mode (tests) the task
    runs inline. This is what keeps a broker outage from stalling or 500-ing an
    export/rollout/handoff request.
    """

    def _fire():
        try:
            task.apply_async(args=args, kwargs=kwargs, retry=False)
        except Exception:  # noqa: BLE001 - a broker outage must not fail the request
            logger.warning(
                "Deferred enqueue of %s failed; left for reconcile sweep.",
                getattr(task, "name", task),
                exc_info=True,
            )

    transaction.on_commit(_fire)


def locked(queryset):
    """Apply row locking where the database actually supports it.

    SQLite has no row-level locks, so select_for_update() there is a silent
    no-op rather than an error. Calling it unconditionally created the illusion
    of serialised writes in the default local setup. Concurrency is only truly
    guaranteed on PostgreSQL.

    `of=("self",)` locks only the base table's rows. Without it, PostgreSQL
    refuses the whole statement when the queryset select_relates a nullable FK
    ("FOR UPDATE cannot be applied to the nullable side of an outer join") --
    and it is not this function's business to lock joined rows anyway.
    """
    if not settings.DB_SUPPORTS_ROW_LOCKING:
        return queryset
    if connection.features.has_select_for_update_of:
        return queryset.select_for_update(of=("self",))
    return queryset.select_for_update()


# --- Materialisation --------------------------------------------------------


def materialize_shift_tasks(shift: Shift) -> int:
    """Create task instances from the shift's pinned template version."""
    if not shift.template_id:
        return 0
    created = 0
    checklists = shift.template.checklists.filter(is_active=True).prefetch_related(
        # Filtering checklist.items inside the loop discarded a plain
        # prefetch_related("items__stations") and re-queried per checklist.
        Prefetch(
            "items",
            queryset=TemplateItem.objects.filter(is_active=True).prefetch_related("stations"),
            to_attr="active_items",
        )
    )
    with transaction.atomic():
        for checklist in checklists:
            for item in checklist.active_items:
                due_at = None
                if item.due_offset_minutes is not None:
                    due_at = shift.utc_start + timedelta(minutes=item.due_offset_minutes)
                task, was_created = TaskInstance.objects.get_or_create(
                    organization=shift.organization,
                    location=shift.location,
                    shift=shift,
                    template_item=item,
                    defaults={
                        "pinned_template_version": checklist.version,
                        "title": item.title,
                        "description": item.description,
                        "phase": checklist.phase,
                        "due_at": due_at,
                        "evidence_kinds": item.evidence_kinds,
                        "requires_verification": item.requires_verification,
                        "blocks_phase_exit": item.blocks_phase_exit,
                        "priority": item.priority,
                        "sort_order": item.sort_order,
                    },
                )
                if was_created:
                    task.stations.set(item.stations.all())
                    AuditEvent.record(task, AuditVerb.TASK_GENERATED, actor=None)
                    created += 1
    return created


def expand_recurring_rules(location=None, horizon_days: int | None = None, now=None) -> int:
    """Turn RecurringRules into concrete Shifts across the horizon.

    Nothing previously created Shift rows from a rule, so `materialize_upcoming`
    only ever filled shifts somebody had made by hand.
    """
    now = now or timezone.now()
    rules = RecurringRule.objects.filter(is_active=True).select_related(
        "shift_template", "location", "organization"
    )
    if location is not None:
        rules = rules.filter(location=location)

    created = 0
    for rule in rules:
        template = rule.shift_template
        if not template.is_active:
            continue
        horizon = horizon_days or template.materialization_horizon_days
        today = business_date_for(now, rule.location)
        for offset in range(horizon + 1):
            business_date = today + timedelta(days=offset)
            if not rule.covers(business_date):
                continue
            start, end = template.window_for(business_date)
            with transaction.atomic():
                shift, was_created = Shift.objects.get_or_create(
                    location=rule.location,
                    business_date=business_date,
                    kind=template.kind,
                    defaults={
                        "organization": rule.organization,
                        "template": template,
                        "template_version": template.version,
                        "utc_start": start,
                        "utc_end": end,
                    },
                )
                if was_created:
                    AuditEvent.record(
                        shift, AuditVerb.SHIFT_SCHEDULED, actor=None, meta={"rule": rule.name}
                    )
                    created += 1
            if was_created:
                materialize_shift_tasks(shift)
    return created


# --- Shift transitions ------------------------------------------------------


def transition_shift(shift: Shift, action: str, actor=None, reason: str = "") -> Shift:
    """Dispatch a shift transition by name.

    Only names in SHIFT_TRANSITIONS are callable. The previous getattr(shift,
    action) allowed any public method -- including delete() and save() -- to be
    driven straight from a URL segment.
    """
    if action not in SHIFT_TRANSITIONS:
        raise DomainError(f"Unknown shift action: {action!r}.")
    needs_reason = SHIFT_TRANSITIONS[action]
    with transaction.atomic():
        shift = locked(Shift.objects.filter(pk=shift.pk)).select_related("location").get()
        method = getattr(shift, action)
        if needs_reason:
            method(reason=reason, actor=actor)
        else:
            method(actor=actor)
        shift.save()
    return shift


# --- Task workflows ---------------------------------------------------------


def _load_task_for_write(task: TaskInstance, actor) -> TaskInstance:
    task = (
        locked(TaskInstance.objects.filter(pk=task.pk))
        .select_related("location", "organization", "shift")
        .get()
    )
    # Station scoping was previously enforced on complete() alone, so a staff
    # member could start, skip or verify work belonging to another station.
    if actor is not None and not can_see_task(actor, task):
        raise DomainError("You cannot act on this task.")
    return task


def start_task(task: TaskInstance, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = _load_task_for_write(task, actor)
        task.start(actor=actor)
        task.save()
    return task


def complete_task(task: TaskInstance, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = _load_task_for_write(task, actor)
        task.complete(actor=actor)
        task.save()
        if task.requires_verification and task.state == TaskState.COMPLETED:
            notify_managers(
                task.location,
                NotificationVerb.VERIFICATION_REQUESTED,
                actor,
                task,
                f"Verification requested: {task.title}",
            )
    return task


def verify_task(task: TaskInstance, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = _load_task_for_write(task, actor)
        require_tier(actor, task.location, CapabilityTier.MANAGER)
        task.verify(actor=actor)
        task.save()
    return task


def skip_task(task: TaskInstance, reason: str, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = _load_task_for_write(task, actor)
        # Skipping a blocking task is a manager decision: it removes work that
        # the phase gate exists to guarantee.
        if task.blocks_phase_exit:
            require_tier(actor, task.location, CapabilityTier.MANAGER)
        task.skip(reason=reason, actor=actor)
        task.save()
        notify_managers(
            task.location,
            NotificationVerb.TASK_SKIPPED,
            actor,
            task,
            f"Task skipped: {task.title}",
        )
    return task


def reopen_task(task: TaskInstance, reason: str, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = _load_task_for_write(task, actor)
        require_tier(actor, task.location, CapabilityTier.MANAGER)
        task.reopen(reason=reason, actor=actor)
        task.save()
    return task


def reject_task_evidence(task: TaskInstance, reason: str, actor=None) -> TaskInstance:
    """Bounce a contingent completion back to the floor.

    Without this, a task whose evidence never validated sat in
    completion_pending_evidence forever: complete/reopen/skip/start were all
    illegal from that state.
    """
    with transaction.atomic():
        task = _load_task_for_write(task, actor)
        require_tier(actor, task.location, CapabilityTier.MANAGER)
        for artifact in task.evidence.filter(status=EvidenceStatus.VALIDATED):
            artifact.reject(reason, actor=actor)
            artifact.save()
        task.reject_evidence(reason=reason, actor=actor)
        task.save()
    return task


# --- Evidence ---------------------------------------------------------------


def _coerce_numeric(value):
    """Empty means absent; zero does not.

    `numeric_value or None` silently discarded a reading of 0 -- a legitimate
    temperature or count.
    """
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise DomainError(f"{value!r} is not a valid numeric reading.") from exc


def attach_evidence(
    *,
    location,
    organization=None,
    actor,
    task: TaskInstance | None = None,
    log_entry: ManagerLogEntry | None = None,
    kind: str,
    text_value: str = "",
    numeric_value=None,
    file=None,
    captured_at=None,
    captured_offline: bool = False,
    client_idempotency_key: str = "",
) -> EvidenceArtifact:
    if task is None and log_entry is None:
        raise DomainError("Evidence must attach to a task or a log entry.")
    if kind not in EvidenceKind.values:
        raise DomainError(f"Unknown evidence kind: {kind!r}.")
    if kind == EvidenceKind.SIGN_OFF:
        require_tier(actor, location, CapabilityTier.MANAGER)

    numeric_value = _coerce_numeric(numeric_value)
    check = validate_evidence(
        kind=kind, file=file, numeric_value=numeric_value, text_value=text_value
    )

    with transaction.atomic():
        if client_idempotency_key:
            existing = EvidenceArtifact.objects.filter(
                location=location, client_idempotency_key=client_idempotency_key
            ).first()
            if existing is not None:
                return existing

        evidence = EvidenceArtifact.objects.create(
            organization=organization or location.organization,
            location=location,
            task=task,
            log_entry=log_entry,
            kind=kind,
            status=check.status,
            failure_reason=check.failure_reason,
            file=file,
            text_value=text_value,
            numeric_value=numeric_value,
            # captured_at is client-supplied and therefore untrusted; received_at
            # is the server's own clock and is what provenance relies on.
            captured_at=captured_at,
            captured_offline=captured_offline,
            client_idempotency_key=client_idempotency_key,
            created_by=actor,
            byte_size=getattr(file, "size", 0) or 0,
            content_type=check.content_type,
        )
        AuditEvent.record(
            evidence,
            AuditVerb.EVIDENCE_UPLOADED,
            actor=actor,
            meta={"kind": kind, "status": check.status, "reason": check.failure_reason},
        )
        if task is not None and check.ok:
            task = locked(TaskInstance.objects.filter(pk=task.pk)).get()
            task.maybe_promote_after_evidence(actor=actor)
            task.save()
    return evidence


# --- Manager log, 86 board, incidents ---------------------------------------


def create_log_entry(
    *, shift, actor, category, body, severity=Priority.MEDIUM, carry_forward=False, visibility=None
):
    with transaction.atomic():
        entry = ManagerLogEntry.objects.create(
            organization=shift.organization,
            location=shift.location,
            shift=shift,
            author=actor,
            category=category,
            severity=severity,
            body=body,
            carry_forward=carry_forward,
            **({"visibility": visibility} if visibility else {}),
        )
        AuditEvent.record(entry, AuditVerb.LOG_CREATED, actor=actor)
    return entry


def resolve_log_entry(entry: ManagerLogEntry, actor=None) -> ManagerLogEntry:
    with transaction.atomic():
        entry = locked(ManagerLogEntry.objects.filter(pk=entry.pk)).select_related("location").get()
        require_tier(actor, entry.location, CapabilityTier.MANAGER)
        entry.resolve(actor=actor)
        entry.save()
    return entry


def create_or_update_86(
    *, shift, actor, item_name: str, state: str, station=None, reason: str = "", expected_return=None
):
    if state not in AvailabilityState.values:
        raise DomainError(f"Unknown availability state: {state!r}.")
    if station is not None and station.location_id != shift.location_id:
        raise DomainError("Station belongs to a different location.")
    with transaction.atomic():
        item, _ = EightySixItem.objects.get_or_create(
            location=shift.location,
            shift=shift,
            item_name=item_name,
            defaults={
                "organization": shift.organization,
                "station": station,
                "reason": reason,
                "expected_return": expected_return,
            },
        )
        item = locked(EightySixItem.objects.filter(pk=item.pk)).get()
        item.station = station or item.station
        item.expected_return = expected_return or item.expected_return
        item.set_state(state, actor=actor, reason=reason)
        item.save()
    return item


def log_incident(
    *,
    shift,
    actor,
    category: str = IncidentCategory.GENERAL,
    summary: str,
    details: str = "",
    severity=Priority.MEDIUM,
):
    with transaction.atomic():
        log_entry = ManagerLogEntry.objects.create(
            organization=shift.organization,
            location=shift.location,
            shift=shift,
            author=actor,
            category=LogCategory.INCIDENT,
            severity=severity,
            body=summary,
            carry_forward=severity >= Priority.HIGH,
        )
        incident = Incident.objects.create(
            organization=shift.organization,
            location=shift.location,
            shift=shift,
            category=category,
            severity=severity,
            summary=summary,
            details=details,
            owner=actor,
            manager_log_entry=log_entry,
        )
        AuditEvent.record(incident, AuditVerb.INCIDENT_LOGGED, actor=actor)
        DomainEvent.record(
            incident,
            "IncidentLogged",
            actor=actor,
            payload={"severity": incident.severity, "category": incident.category},
        )
        # A serious incident is not closed by logging it: raise a tracked fix.
        if severity >= Priority.HIGH:
            raise_corrective_action(
                location=shift.location,
                actor=actor,
                title=f"Incident follow-up: {summary}"[:240],
                kind=_capa_kind_for_incident(category),
                severity=severity,
                description=details,
                shift=shift,
                source=CorrectiveActionSource.INCIDENT,
                source_obj=incident,
            )
    return incident


def _capa_kind_for_incident(category: str) -> str:
    mapping = {
        IncidentCategory.SAFETY: CorrectiveActionKind.SAFETY,
        IncidentCategory.EQUIPMENT: CorrectiveActionKind.EQUIPMENT,
        IncidentCategory.FOOD_QUALITY: CorrectiveActionKind.FOOD_SAFETY,
        IncidentCategory.COMP_VOID: CorrectiveActionKind.SECURITY,
    }
    return mapping.get(category, CorrectiveActionKind.GENERAL)


def resolve_incident(incident: Incident, actor=None, notes: str = "") -> Incident:
    with transaction.atomic():
        incident = (
            locked(Incident.objects.filter(pk=incident.pk))
            .select_related("location", "manager_log_entry")
            .get()
        )
        require_tier(actor, incident.location, CapabilityTier.MANAGER)
        incident.resolve(actor=actor, notes=notes)
        incident.save()
    return incident


def record_recovery_action(
    *, incident: Incident, actor, action_type: str, notes: str = "", reference: str = "", follow_up_owner=None
) -> GuestRecoveryAction:
    with transaction.atomic():
        require_member(actor, incident.location)
        action = GuestRecoveryAction.objects.create(
            organization=incident.organization,
            location=incident.location,
            incident=incident,
            action_type=action_type,
            notes=notes,
            comp_or_void_reference=reference,
            follow_up_owner=follow_up_owner,
            actor=actor,
        )
        AuditEvent.record(
            action, AuditVerb.RECOVERY_RECORDED, actor=actor, meta={"type": action_type}
        )
    return action


# --- Corrective actions (CAPA) ----------------------------------------------

#: How long by default an operator has to close a corrective action, by
#: severity. A critical food-safety issue is not a "get to it next week" item.
CAPA_DUE_HOURS = {
    Priority.CRITICAL: 4,
    Priority.HIGH: 24,
    Priority.MEDIUM: 72,
    Priority.LOW: 168,
}


def _capa_due_at(severity: int, now=None) -> "timezone.datetime":
    now = now or timezone.now()
    return now + timedelta(hours=CAPA_DUE_HOURS.get(severity, 72))


def raise_corrective_action(
    *,
    location,
    actor,
    title: str,
    kind: str = CorrectiveActionKind.GENERAL,
    severity: int = Priority.MEDIUM,
    description: str = "",
    shift=None,
    source: str = CorrectiveActionSource.MANUAL,
    source_obj=None,
    assigned_to=None,
    due_at=None,
) -> CorrectiveAction:
    """Open a corrective action.

    When raised from a source record, at most one open action exists per source
    (a repeatedly-escalating miss must not spawn duplicates); the existing open
    one is returned instead. Managers are notified so it does not sit unseen.
    """
    if source_obj is not None and source not in (CorrectiveActionSource.MANUAL,):
        existing = (
            CorrectiveAction.objects.filter(
                location=location,
                source_type=source_obj.__class__.__name__,
                source_id=str(source_obj.pk),
                state__in=OPEN_CAPA_STATES,
            )
            .order_by("created_at")
            .first()
        )
        if existing is not None:
            return existing

    with transaction.atomic():
        capa = CorrectiveAction(
            organization=location.organization,
            location=location,
            shift=shift,
            kind=kind,
            severity=severity,
            title=title[:240],
            description=description,
            assigned_to=assigned_to,
            raised_by=actor if getattr(actor, "is_authenticated", False) else None,
            due_at=due_at or _capa_due_at(severity),
        )
        if source_obj is not None:
            capa.link_source(source_obj, source)
        else:
            capa.source = source
        try:
            capa.save()
        except IntegrityError:
            # Lost a race to create the one-open-per-source row; return the winner.
            return CorrectiveAction.objects.get(
                location=location,
                source_type=getattr(source_obj, "__class__", type(None)).__name__,
                source_id=str(getattr(source_obj, "pk", "")),
                state__in=OPEN_CAPA_STATES,
            )
        AuditEvent.record(
            capa, AuditVerb.CAPA_RAISED, actor=actor,
            meta={"kind": kind, "severity": severity, "source": source},
        )
        DomainEvent.record(capa, "CorrectiveActionRaised", actor=actor, payload={"severity": severity})
        notify_managers(
            location, NotificationVerb.ESCALATED, actor, capa,
            f"Corrective action: {capa.title}",
        )
    return capa


def _load_capa_for_write(capa: CorrectiveAction) -> CorrectiveAction:
    return locked(CorrectiveAction.objects.filter(pk=capa.pk)).select_related("location").get()


def assign_corrective_action(capa: CorrectiveAction, assignee, actor=None) -> CorrectiveAction:
    with transaction.atomic():
        capa = _load_capa_for_write(capa)
        require_tier(actor, capa.location, CapabilityTier.MANAGER)
        require_member(assignee, capa.location)
        capa.assign(assignee, actor=actor)
        capa.save()
        notify_user(
            capa.location, assignee, NotificationVerb.ASSIGNED, actor, capa,
            f"Assigned to you: {capa.title}",
        )
    return capa


def start_corrective_action(capa: CorrectiveAction, actor=None) -> CorrectiveAction:
    with transaction.atomic():
        capa = _load_capa_for_write(capa)
        require_member(actor, capa.location)
        capa.start(actor=actor)
        capa.save()
    return capa


def resolve_corrective_action(
    capa: CorrectiveAction, *, root_cause: str, notes: str = "", actor=None
) -> CorrectiveAction:
    with transaction.atomic():
        capa = _load_capa_for_write(capa)
        require_member(actor, capa.location)
        capa.resolve(root_cause=root_cause, notes=notes, actor=actor)
        capa.save()
        notify_managers(
            capa.location, NotificationVerb.ESCALATED, actor, capa,
            f"Corrective action resolved, needs verification: {capa.title}",
        )
    return capa


def verify_corrective_action(capa: CorrectiveAction, actor=None) -> CorrectiveAction:
    with transaction.atomic():
        capa = _load_capa_for_write(capa)
        require_tier(actor, capa.location, CapabilityTier.MANAGER)
        capa.verify(actor=actor)
        capa.save()
    return capa


def cancel_corrective_action(capa: CorrectiveAction, *, reason: str, actor=None) -> CorrectiveAction:
    with transaction.atomic():
        capa = _load_capa_for_write(capa)
        require_tier(actor, capa.location, CapabilityTier.MANAGER)
        capa.cancel(reason=reason, actor=actor)
        capa.save()
    return capa


# --- Service standards ------------------------------------------------------


def record_timing_check(
    *, shift, actor, standard: ServiceStandard, observed_seconds: int, station=None, note: str = ""
) -> TimingCheck:
    """Record an observation and raise a StandardMiss when it breaches."""
    with transaction.atomic():
        require_member(actor, shift.location)
        check = TimingCheck(
            organization=shift.organization,
            location=shift.location,
            shift=shift,
            standard=standard,
            station=station or standard.station,
            observed_seconds=observed_seconds,
            expected_seconds=standard.threshold_seconds,
            note=note,
            actor=actor,
        )
        check.evaluate()
        check.save()
        AuditEvent.record(check, AuditVerb.TIMING_RECORDED, actor=actor)
        if check.missed:
            miss = StandardMiss.objects.create(
                organization=shift.organization,
                location=shift.location,
                shift=shift,
                standard=standard,
                timing_check=check,
                station=check.station,
                over_by_seconds=observed_seconds - (check.expected_seconds or 0),
                reason=note,
            )
            AuditEvent.record(miss, AuditVerb.STANDARD_MISSED, actor=actor)
            notify_managers(
                shift.location,
                NotificationVerb.ESCALATED,
                actor,
                miss,
                f"Standard missed: {standard.name} ({observed_seconds}s)",
            )
            raise_corrective_action(
                location=shift.location,
                actor=actor,
                title=f"Standard missed: {standard.name}"[:240],
                kind=CorrectiveActionKind.SERVICE,
                severity=Priority.HIGH,
                description=f"Observed {observed_seconds}s vs expected {check.expected_seconds}s. {note}".strip(),
                shift=shift,
                source=CorrectiveActionSource.STANDARD_MISS,
                source_obj=miss,
            )
    return check


# --- Handoff ----------------------------------------------------------------


def freeze_handoff_packet(shift: Shift, actor=None) -> HandoffPacket:
    with transaction.atomic():
        shift = locked(Shift.objects.filter(pk=shift.pk)).select_related("location").get()
        if shift.state == ShiftState.HANDED_OFF:
            # update_or_create had no state guard, so a "frozen" packet could be
            # rewritten after the shift was already handed off and signed for.
            raise DomainError("This shift is handed off; its packet is final.")
        packet, _ = HandoffPacket.objects.update_or_create(
            location=shift.location,
            shift=shift,
            defaults={
                "organization": shift.organization,
                "snapshot": shift.build_handoff_payload(),
                "created_by": actor,
                "frozen_at": timezone.now(),
            },
        )
        AuditEvent.record(packet, AuditVerb.HANDOFF_SNAPSHOT, actor=actor)
        notify_managers(
            shift.location,
            NotificationVerb.HANDOFF_READY,
            actor,
            packet,
            f"Handoff ready for {shift.business_date}",
        )
    return packet


def dispatch_idempotency_key(packet: HandoffPacket, channel: str, recipient: str) -> str:
    """A fixed-width key for (packet, channel, recipient, freeze time).

    The composite is hashed rather than concatenated: `recipient` alone is 200
    chars, so the plain string overflowed the 120-char column. SQLite accepted
    the oversized value silently, PostgreSQL raised DataError -- so the bug was
    invisible until the suite ran on the database we actually deploy on.
    """
    material = f"{packet.pk}:{channel}:{recipient}:{packet.frozen_at.isoformat()}"
    return hashlib.sha256(material.encode()).hexdigest()


def queue_handoff_dispatch(
    *, packet: HandoffPacket, recipient: str, channel: str, actor=None
) -> HandoffDispatch:
    """Queue a delivery. The idempotency key makes re-queuing a no-op."""
    key = dispatch_idempotency_key(packet, channel, recipient)
    with transaction.atomic():
        dispatch, created = HandoffDispatch.objects.get_or_create(
            packet=packet,
            idempotency_key=key,
            defaults={
                "organization": packet.organization,
                "location": packet.location,
                "channel": channel,
                "recipient": recipient,
            },
        )
    if created:
        from .tasks import dispatch_handoff

        enqueue_on_commit(dispatch_handoff, dispatch.pk)
    return dispatch


# --- Notifications ----------------------------------------------------------


def notify_managers(location, verb: str, actor, obj, message: str) -> int:
    recipients = location.memberships.filter(
        is_active=True, capability_tier__gte=CapabilityTier.MANAGER
    ).select_related("user")
    notifications = [
        Notification(
            organization=location.organization,
            location=location,
            recipient=membership.user,
            actor=actor if getattr(actor, "is_authenticated", False) else None,
            verb=verb,
            object_type=obj.__class__.__name__,
            object_id=str(obj.pk),
            message=message[:240],
        )
        for membership in recipients
    ]
    Notification.objects.bulk_create(notifications)
    return len(notifications)


def notify_user(location, user, verb: str, actor, obj, message: str) -> int:
    """Notify a single user, if they are an active member of the location."""
    if user is None or not location.memberships.filter(user=user, is_active=True).exists():
        return 0
    Notification.objects.create(
        organization=location.organization,
        location=location,
        recipient=user,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        verb=verb,
        object_type=obj.__class__.__name__,
        object_id=str(obj.pk),
        message=message[:240],
    )
    return 1


def mark_notifications_read(user, ids: Iterable[int] | None = None, location=None) -> int:
    """Mark a user's notifications read. Nothing could clear them before."""
    qs = Notification.objects.filter(recipient=user, read_at__isnull=True)
    if location is not None:
        qs = qs.filter(location=location)
    if ids is not None:
        qs = qs.filter(id__in=list(ids))
    return qs.update(read_at=timezone.now())


# --- Sweeps -----------------------------------------------------------------


def sweep_overdue_tasks(now=None, batch_size: int = 500) -> int:
    """Mark due tasks overdue, ignoring shifts that are no longer running."""
    now = now or timezone.now()
    swept = 0
    while True:
        ids = list(
            TaskInstance.objects.filter(
                state__in=[TaskState.PENDING, TaskState.IN_PROGRESS, TaskState.REOPENED],
                due_at__lt=now,
                # Tasks on cancelled or closed shifts are not actionable; marking
                # them overdue only manufactured permanent noise.
                shift__state__in=ACTIVE_SHIFT_STATES,
            ).values_list("id", flat=True)[:batch_size]
        )
        if not ids:
            break
        for task_id in ids:
            with transaction.atomic():
                task = locked(TaskInstance.objects.filter(pk=task_id)).get()
                if task.state not in (TaskState.PENDING, TaskState.IN_PROGRESS, TaskState.REOPENED):
                    continue
                task.mark_overdue()
                task.save()
                swept += 1
        if len(ids) < batch_size:
            break
    return swept


def sweep_escalations(now=None) -> int:
    """Fire escalations for anything past its rule's threshold.

    EscalationRule/EscalationOccurrence existed but nothing ever evaluated them.
    The unique constraint on (rule, target, threshold) is what keeps this
    idempotent across runs.
    """
    now = now or timezone.now()
    fired = 0
    rules = EscalationRule.objects.filter(is_active=True).select_related("location", "organization")
    for rule in rules:
        if rule.in_quiet_hours(now):
            continue
        cutoff = now - timedelta(minutes=rule.threshold_minutes)
        targets = _escalation_targets(rule, cutoff)
        for target in targets:
            with transaction.atomic():
                _, created = EscalationOccurrence.objects.get_or_create(
                    rule=rule,
                    target_type=target.__class__.__name__,
                    target_id=str(target.pk),
                    threshold_minutes=rule.threshold_minutes,
                    defaults={
                        "organization": rule.organization,
                        "location": rule.location,
                    },
                )
                if not created:
                    continue
                count = notify_managers(
                    rule.location,
                    NotificationVerb.ESCALATED,
                    None,
                    target,
                    f"{rule.name}: {target}",
                )
                EscalationOccurrence.objects.filter(
                    rule=rule,
                    target_type=target.__class__.__name__,
                    target_id=str(target.pk),
                    threshold_minutes=rule.threshold_minutes,
                ).update(notified_count=count)
                AuditEvent.record(
                    target, AuditVerb.ESCALATION_FIRED, actor=None, meta={"rule": rule.name}
                )
                fired += 1
    return fired


def _escalation_targets(rule: EscalationRule, cutoff):
    if rule.target == EscalationTarget.OVERDUE_TASK:
        return TaskInstance.objects.filter(
            location=rule.location,
            state=TaskState.OVERDUE,
            due_at__lt=cutoff,
            priority__gte=rule.minimum_severity,
            shift__state__in=ACTIVE_SHIFT_STATES,
        )
    if rule.target == EscalationTarget.UNVERIFIED_TASK:
        return TaskInstance.objects.filter(
            location=rule.location,
            state=TaskState.COMPLETED,
            requires_verification=True,
            completed_at__lt=cutoff,
            shift__state__in=ACTIVE_SHIFT_STATES,
        )
    if rule.target == EscalationTarget.OPEN_INCIDENT:
        return Incident.objects.filter(
            location=rule.location,
            state=ResolutionState.OPEN,
            severity__gte=rule.minimum_severity,
            created_at__lt=cutoff,
        )
    if rule.target == EscalationTarget.EIGHTY_SIX_ITEM:
        # Measure from when the item was actually 86'd, not when its row was
        # created: an item opened at 4pm and 86'd at 9pm was instantly "overdue"
        # because created_at was five hours old.
        eighty_sixed_at = (
            AvailabilityEvent.objects.filter(
                item=models.OuterRef("pk"), after_state=AvailabilityState.EIGHTY_SIXED
            )
            .order_by("-created_at")
            .values("created_at")[:1]
        )
        return (
            EightySixItem.objects.filter(
                location=rule.location, state=AvailabilityState.EIGHTY_SIXED
            )
            .annotate(eighty_sixed_at=models.Subquery(eighty_sixed_at))
            .filter(eighty_sixed_at__lt=cutoff)
        )
    if rule.target == EscalationTarget.OVERDUE_CORRECTIVE_ACTION:
        # Escalate once due_at passed at least threshold_minutes ago -- the same
        # shape as OVERDUE_TASK. A CAPA with a week to run is not overdue when
        # raised; the threshold then delays the escalation past the due date.
        return CorrectiveAction.objects.filter(
            location=rule.location,
            state__in=OPEN_CAPA_STATES,
            severity__gte=rule.minimum_severity,
            due_at__lt=cutoff,
        )
    return TaskInstance.objects.none()


def reclaim_stalled_outbox_events(now=None) -> int:
    """Return events abandoned by a dead worker to PENDING.

    drain_outbox marks a row PROCESSING and stamps locked_at, but nothing ever
    read locked_at back, so a single worker crash stranded the event forever.
    """
    now = now or timezone.now()
    return OutboxEvent.objects.filter(
        state=OutboxState.PROCESSING, locked_at__lt=now - OutboxEvent.LEASE
    ).update(state=OutboxState.PENDING, locked_at=None, next_attempt_at=now)


def drain_outbox(limit: int = 100, now=None) -> dict[str, int]:
    """Publish pending outbox events.

    DomainEvent.record() wrote to this table from day one and nothing ever read
    it, so the outbox grew without bound and no event ever left the system.
    """
    now = now or timezone.now()
    reclaimed = reclaim_stalled_outbox_events(now)
    sent = failed = undelivered = 0
    ids = list(
        OutboxEvent.objects.filter(
            state=OutboxState.PENDING, next_attempt_at__lte=now
        ).values_list("id", flat=True)[:limit]
    )
    for event_id in ids:
        with transaction.atomic():
            event = locked(OutboxEvent.objects.filter(pk=event_id)).first()
            if event is None or event.state != OutboxState.PENDING:
                continue
            event.state = OutboxState.PROCESSING
            event.locked_at = timezone.now()
            event.save(update_fields=["state", "locked_at", "updated_at"])
        try:
            delivered = publish_outbox_event(event)
        except Exception as exc:  # noqa: BLE001 - the outbox must survive any handler
            logger.exception("Outbox publish failed for event %s", event_id)
            event.attempts += 1
            event.last_error = str(exc)[:2000]
            event.next_attempt_at = timezone.now() + timedelta(seconds=event.backoff_seconds())
            event.state = (
                OutboxState.FAILED if event.attempts >= event.max_attempts else OutboxState.PENDING
            )
            event.locked_at = None
            event.save(
                update_fields=[
                    "attempts", "last_error", "next_attempt_at", "state", "locked_at", "updated_at"
                ]
            )
            failed += 1
        else:
            # SENT must mean "a subscriber received this". With no integration
            # configured the event was still marked SENT, which read as delivery
            # while the event went nowhere.
            event.state = OutboxState.SENT if delivered else OutboxState.NO_SUBSCRIBER
            event.locked_at = None
            event.last_error = ""
            event.save(update_fields=["state", "locked_at", "last_error", "updated_at"])
            if delivered:
                sent += 1
            else:
                undelivered += 1
    return {
        "sent": sent,
        "failed": failed,
        "reclaimed": reclaimed,
        "no_subscriber": undelivered,
    }


def _sign_webhook(secret: str, timestamp: str, body: bytes) -> str:
    """HMAC over timestamp+body so a receiver can authenticate and de-replay."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


def publish_outbox_event(event: OutboxEvent, timeout: float | None = None) -> int:
    """POST one event to every connected webhook integration.

    Returns the number of subscribers that accepted it. Raises if any delivery
    fails, so drain_outbox applies its backoff and the event is retried rather
    than being marked delivered on the strength of a log line -- which is what
    this used to do.
    """
    integrations = list(
        IntegrationConnection.objects.filter(
            organization=event.organization,
            status=IntegrationStatus.CONNECTED,
            provider="webhook",
        )
    )
    if not integrations:
        return 0

    body = json.dumps(
        {
            "id": event.pk,
            "type": event.event_type,
            "created_at": event.created_at.isoformat(),
            "payload": event.payload,
        },
        sort_keys=True,
    ).encode()
    timestamp = str(int(timezone.now().timestamp()))
    timeout = timeout or settings.WEBHOOK_TIMEOUT_SECONDS

    delivered = 0
    failures: list[str] = []
    for integration in integrations:
        url = (integration.config or {}).get("url")
        if not url:
            failures.append(f"{integration.pk}: no url configured")
            continue
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "ShiftOS-Webhook/1",
            "X-ShiftOS-Event": event.event_type,
            "X-ShiftOS-Delivery": str(event.pk),
        }
        secret = (integration.encrypted_secrets or {}).get("signing_secret")
        if secret:
            headers["X-ShiftOS-Signature"] = _sign_webhook(secret, timestamp, body)

        try:
            # webhooks.deliver validates the URL against SSRF (scheme, private
            # ranges, redirects) before it ever touches the network.
            status = webhooks.deliver(url, body, headers, timeout)
        except DomainError as exc:
            # An internal/invalid target: never going to succeed, but recorded
            # as a failure so the operator sees it rather than a silent drop.
            failures.append(f"{url}: rejected ({exc})")
            continue
        except urllib.error.HTTPError as exc:
            failures.append(f"{url}: HTTP {exc.code}")
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            failures.append(f"{url}: {exc}")
            continue

        if 200 <= status < 300:
            delivered += 1
        else:
            failures.append(f"{url}: HTTP {status}")

    if failures:
        raise WebhookDeliveryError("; ".join(failures))
    return delivered


# --- Offline replay ---------------------------------------------------------


def preserve_offline_conflict(
    *, location, organization=None, actor, target, idempotency_key: str, payload: dict, evidence_ids: list[int], kind: str = ConflictKind.STALE_AND_ILLEGAL, detail: str = ""
):
    """Record work that could not be replayed, and tell a manager about it.

    The row alone was not enough: nothing notified anyone and nothing displayed
    it, while the client told the operator their work had been "saved for a
    manager to review". A conflict nobody is told about is a silent drop with
    extra steps.
    """
    conflict = OfflineReplayConflict.objects.create(
        organization=organization or location.organization,
        location=location,
        actor=actor,
        idempotency_key=idempotency_key,
        kind=kind,
        target_type=target.__class__.__name__,
        target_id=str(target.pk),
        request_payload=payload,
        preserved_evidence_ids=evidence_ids,
        detail=detail,
    )
    notify_managers(
        location,
        NotificationVerb.ESCALATED,
        actor,
        conflict,
        f"Offline work could not be applied: {target} ({detail})",
    )
    AuditEvent.record(
        conflict, AuditVerb.OFFLINE_CONFLICT, actor=actor, meta={"detail": detail, "kind": kind}
    )
    return conflict


def resolve_offline_conflict(conflict: OfflineReplayConflict, actor=None, note: str = "") -> OfflineReplayConflict:
    """Close out a conflict a manager has adjudicated.

    resolved_by/resolved_at existed from the start and were never written by
    anything.
    """
    with transaction.atomic():
        conflict = locked(OfflineReplayConflict.objects.filter(pk=conflict.pk)).get()
        require_tier(actor, conflict.location, CapabilityTier.MANAGER)
        if conflict.resolved_at is not None:
            raise DomainError("This conflict is already resolved.")
        conflict.resolved_by = actor
        conflict.resolved_at = timezone.now()
        if note:
            conflict.detail = f"{conflict.detail}\nResolved: {note}"[:2000]
        conflict.save()
        AuditEvent.record(
            conflict, AuditVerb.OFFLINE_CONFLICT_RESOLVED, actor=actor, meta={"note": note}
        )
    return conflict


OFFLINE_ACTIONS = {"start", "complete", "skip"}


def _apply_offline_action(action: str, task: TaskInstance, actor, payload: dict) -> TaskInstance:
    if action == "start":
        return start_task(task, actor=actor)
    if action == "skip":
        return skip_task(task, payload.get("reason", ""), actor=actor)
    if action == "complete":
        evidence = payload.get("evidence")
        if evidence:
            # Offline evidence arrives as values, never as a file: photo capture
            # requires a live multipart upload and is refused client-side.
            attach_evidence(
                location=task.location,
                actor=actor,
                task=task,
                kind=evidence["kind"],
                text_value=evidence.get("text_value", ""),
                numeric_value=evidence.get("numeric_value"),
                captured_at=payload.get("captured_at"),
                captured_offline=True,
                client_idempotency_key=payload.get("evidence_key", ""),
            )
        return complete_task(task, actor=actor)
    raise DomainError(f"Unsupported offline action: {action!r}.")


def replay_offline_mutation(*, actor, location, idempotency_key: str, action: str, task_id: int, payload: dict):
    """Apply one queued offline mutation, preserving anything that cannot land.

    Idempotency is enforced by a unique constraint on AppliedMutation, claimed
    in the same transaction as the write. A read-then-write check would let two
    concurrent deliveries of the same key both pass.
    """
    key = (idempotency_key or "").strip()
    if not key:
        # A blank key used to match every task whose (defaulted) key was also
        # blank, so the caller was told "duplicate" and dropped real work.
        raise DomainError("An idempotency key is required for offline replay.")
    if action not in OFFLINE_ACTIONS:
        raise DomainError(f"Unsupported offline action: {action!r}.")

    claimed = AppliedMutation.objects.filter(location=location, idempotency_key=key).first()
    if claimed is not None:
        return {"status": "duplicate", "task_id": claimed.task_id, "state": claimed.result_state}

    task = TaskInstance.objects.filter(pk=task_id, location=location).first()
    if task is None:
        raise DomainError("Unknown task for replay.")

    try:
        with transaction.atomic():
            record = AppliedMutation.objects.create(
                location=location,
                task=task,
                idempotency_key=key,
                action=action,
                actor=actor,
            )
            result = _apply_offline_action(action, task, actor, payload)
            record.result_state = result.state
            record.save(update_fields=["result_state", "updated_at"])
    except IntegrityError:
        # Another delivery of the same key won the race.
        return {"status": "duplicate", "task_id": task_id}
    except DomainError as exc:
        # The claim rolled back with the failed write, so re-record it alongside
        # the conflict: the work is now a manager's decision, not a retry.
        with transaction.atomic():
            conflict = preserve_offline_conflict(
                location=location,
                actor=actor,
                target=task,
                idempotency_key=key,
                payload=payload,
                evidence_ids=list(task.evidence.values_list("id", flat=True)),
                kind=ConflictKind.STALE_AND_ILLEGAL,
                detail=str(exc),
            )
            AppliedMutation.objects.get_or_create(
                location=location,
                idempotency_key=key,
                defaults={"task": task, "action": action, "actor": actor, "result_state": "conflict"},
            )
        return {"status": "conflict", "conflict_id": conflict.pk, "detail": str(exc)}

    return {"status": "applied", "task_id": result.pk, "state": result.state}


# --- Tokens, imports, exports, library --------------------------------------


def issue_api_token(*, location, owner, name: str, scopes: list[str], expires_at=None, actor=None):
    require_tier(actor or owner, location, CapabilityTier.OWNER)
    return ApiToken.issue(
        location=location, owner=owner, name=name, scopes=scopes, expires_at=expires_at, actor=actor
    )


def revoke_api_token(token: ApiToken, actor=None) -> ApiToken:
    with transaction.atomic():
        require_tier(actor, token.location, CapabilityTier.OWNER)
        token.revoke(actor=actor)
        token.save()
    return token


def run_import(*, location, actor, source: str, payload: dict, idempotency_key: str) -> ImportRun:
    """Record and apply an upstream payload exactly once."""
    require_tier(actor, location, CapabilityTier.MANAGER)
    if source not in ImportSource.values:
        raise DomainError(f"Unknown import source: {source!r}.")

    existing = ImportRun.objects.filter(
        location=location, source=source, idempotency_key=idempotency_key
    ).first()
    if existing is not None:
        return existing

    run = ImportRun.objects.create(
        organization=location.organization,
        location=location,
        source=source,
        idempotency_key=idempotency_key,
        raw_snapshot=payload,
        status=RunState.RUNNING,
        created_by=actor,
    )
    try:
        applied, errors = _apply_import(run, payload)
    except Exception as exc:  # noqa: BLE001
        run.status = RunState.FAILED
        run.errors = [str(exc)]
        run.finished_at = timezone.now()
        run.save()
        raise
    run.rows_read = len(payload.get("rows", []))
    run.rows_applied = applied
    run.errors = errors
    run.status = RunState.SUCCEEDED if not errors else RunState.FAILED
    run.finished_at = timezone.now()
    run.save()
    AuditEvent.record(run, AuditVerb.IMPORT_RUN, actor=actor, meta={"applied": applied})
    return run


def _apply_import(run: ImportRun, payload: dict) -> tuple[int, list[str]]:
    rows = payload.get("rows", [])
    errors: list[str] = []
    applied = 0
    if run.source == ImportSource.STAFF_ROSTER:
        from django.contrib.auth import get_user_model

        from .models import Membership

        User = get_user_model()
        for index, row in enumerate(rows):
            try:
                user, _ = User.objects.get_or_create(
                    username=row["username"], defaults={"email": row.get("email", "")}
                )
                Membership.objects.update_or_create(
                    user=user,
                    location=run.location,
                    defaults={
                        "organization": run.location.organization,
                        "capability_tier": row.get("tier", CapabilityTier.STAFF),
                        "title": row.get("title", ""),
                        "is_active": True,
                    },
                )
                applied += 1
            except (KeyError, ValidationError) as exc:
                errors.append(f"row {index}: {exc}")
    elif run.source == ImportSource.CHECKLIST_CSV:
        applied, errors = _import_checklist_rows(run, rows)
    else:
        # POS sales and reservations are recorded verbatim for reporting; there
        # is no domain object to project them onto yet.
        applied = len(rows)
    return applied, errors


def _import_checklist_rows(run: ImportRun, rows) -> tuple[int, list[str]]:
    from .models import TemplateItem

    applied = 0
    errors: list[str] = []
    for index, row in enumerate(rows):
        try:
            checklist, _ = ChecklistTemplate.objects.get_or_create(
                location=run.location,
                name=row["checklist"],
                version=int(row.get("version", 1)),
                defaults={"organization": run.location.organization, "phase": row["phase"]},
            )
            TemplateItem.objects.update_or_create(
                checklist=checklist,
                title=row["title"],
                defaults={
                    "organization": run.location.organization,
                    "due_offset_minutes": row.get("due_offset_minutes"),
                    "blocks_phase_exit": bool(row.get("blocks_phase_exit", False)),
                    "requires_verification": bool(row.get("requires_verification", False)),
                    "evidence_kinds": row.get("evidence_kinds", []),
                    "priority": row.get("priority", Priority.MEDIUM),
                    "sort_order": int(row.get("sort_order", 0)),
                },
            )
            applied += 1
        except (KeyError, ValueError, ValidationError) as exc:
            errors.append(f"row {index}: {exc}")
    return applied, errors


EXPORT_COLUMNS = {
    ExportKind.AUDIT_TRAIL: ["created_at", "verb", "actor", "target_type", "target_id", "meta"],
    ExportKind.TEMPERATURE_LOG: ["received_at", "task", "numeric_value", "status", "created_by"],
    ExportKind.SHIFT_SUMMARY: ["business_date", "kind", "state", "opened_at", "closed_at"],
    ExportKind.INCIDENT_REPORT: ["created_at", "category", "severity", "summary", "state"],
}


def _normalize_export_params(params: dict | None) -> dict:
    """Validate params at request time, not inside the worker.

    An unparseable `since` used to reach the ORM and raise ValidationError deep
    in generate_export -- so through the API a manager got a run that failed
    asynchronously with a cryptic error, and build_export burned its retries on
    input that would never parse. Reject it synchronously instead.
    """
    params = dict(params or {})
    since = params.get("since")
    if since not in (None, ""):
        if not (parse_datetime(str(since)) or parse_date(str(since))):
            raise DomainError(
                f"Invalid 'since' value: {since!r}. Use ISO 8601 "
                "(YYYY-MM-DD or a full timestamp)."
            )
    return params


def request_export(*, location, actor, kind: str, params: dict | None = None) -> ExportRun:
    """Queue an export and return immediately.

    Generation is not a request-time job: a year of audit trail is millions of
    rows, and rendering it inline blocked a worker until the proxy timed the
    caller out. The row lands PENDING and a Celery task fills it in.
    """
    require_tier(actor, location, CapabilityTier.MANAGER)
    if kind not in ExportKind.values:
        raise DomainError(f"Unknown export kind: {kind!r}.")
    params = _normalize_export_params(params)
    run = ExportRun.objects.create(
        organization=location.organization,
        location=location,
        kind=kind,
        params=params,
        status=RunState.PENDING,
        created_by=actor,
    )
    from .tasks import build_export

    enqueue_on_commit(build_export, run.pk)
    return run


def run_export(*, location, actor, kind: str, params: dict | None = None) -> ExportRun:
    """Generate an export artifact synchronously and record the run.

    Kept for the management/worker path. Request handlers should call
    request_export instead.
    """
    require_tier(actor, location, CapabilityTier.MANAGER)
    if kind not in ExportKind.values:
        raise DomainError(f"Unknown export kind: {kind!r}.")
    params = _normalize_export_params(params)
    run = ExportRun.objects.create(
        organization=location.organization,
        location=location,
        kind=kind,
        params=params,
        status=RunState.PENDING,
        created_by=actor,
    )
    return generate_export(run)


def generate_export(run: ExportRun) -> ExportRun:
    """Render an already-recorded export run to its artifact.

    Most kinds are streamed CSV; the compliance report is a formatted PDF. Both
    land in the same ExportRun artifact/download/retention pipeline.
    """
    run.status = RunState.RUNNING
    run.save(update_fields=["status", "updated_at"])
    try:
        if run.kind == ExportKind.COMPLIANCE_REPORT:
            handle, row_count, extension = _render_compliance_report(run)
        else:
            handle, row_count = _render_export(run.location, run.kind, run.params or {})
            extension = "csv"
    except Exception as exc:  # noqa: BLE001
        run.status = RunState.FAILED
        run.error = str(exc)[:2000]
        run.finished_at = timezone.now()
        run.save()
        raise

    from django.core.files import File

    filename = f"{run.kind}_{run.location_id}_{timezone.now():%Y%m%d%H%M%S}.{extension}"
    try:
        run.artifact.save(filename, File(handle), save=False)
    finally:
        handle.close()
    run.row_count = row_count
    run.status = RunState.SUCCEEDED
    run.finished_at = timezone.now()
    policy = run.location.retention_policies.first()
    run.expires_at = timezone.now() + timedelta(days=policy.exports_days if policy else 90)
    run.save()
    AuditEvent.record(
        run, AuditVerb.EXPORT_RUN, actor=run.created_by, meta={"kind": run.kind, "rows": row_count}
    )
    return run


def compliance_window(params: dict, now=None):
    """Resolve the reporting window for a compliance report from export params.

    Accepts `days` (default 30) or an explicit `since`/`until`.
    """
    from .analytics import Window

    now = now or timezone.now()
    params = params or {}
    since = params.get("since")
    until = params.get("until")
    if since or until:
        start = parse_datetime(str(since)) if since else None
        end = parse_datetime(str(until)) if until else now
        if (since and start is None) or (until and end is None):
            raise DomainError("since/until must be ISO 8601 timestamps.")
        if start is None:
            start = end - timedelta(days=30)
        return Window(start=start, end=end)
    try:
        days = max(1, min(int(params.get("days", 30)), 366))
    except (TypeError, ValueError) as exc:
        raise DomainError("days must be an integer.") from exc
    return Window.trailing(days=days, now=now)


def _render_compliance_report(run: ExportRun):
    """Build the compliance PDF for a run. Returns (file, row_count, extension)."""
    from .reports import build_compliance_pdf, compliance_report_count

    window = compliance_window(run.params or {})
    pdf_bytes = build_compliance_pdf(run.location, window=window)
    return io.BytesIO(pdf_bytes), compliance_report_count(run.location, window), "pdf"


def _render_export(location, kind: str, params: dict):
    """Stream rows to a spooled temp file rather than building one giant string.

    The previous version accumulated the whole CSV in a StringIO and then
    encoded it, holding the export in memory twice over.
    """
    handle = tempfile.SpooledTemporaryFile(max_size=_EXPORT_SPOOL_BYTES, mode="w+b")
    text = io.TextIOWrapper(handle, encoding="utf-8", newline="", write_through=True)
    writer = csv.writer(text)
    writer.writerow(EXPORT_COLUMNS[kind])
    count = 0
    for row in _export_rows(location, kind, params):
        writer.writerow(row)
        count += 1
    text.flush()
    handle.seek(0)
    # Detach so closing the wrapper does not close the file we hand back.
    text.detach()
    return handle, count


#: Exports below this stay in RAM; larger ones spill to disk automatically.
_EXPORT_SPOOL_BYTES = 8 * 1024 * 1024


def _export_rows(location, kind: str, params: dict):
    since = params.get("since")
    if kind == ExportKind.AUDIT_TRAIL:
        qs = AuditEvent.objects.filter(location=location)
        if since:
            qs = qs.filter(created_at__gte=since)
        for event in qs.select_related("actor").iterator():
            yield [
                event.created_at.isoformat(),
                event.verb,
                getattr(event.actor, "username", ""),
                event.target_type,
                event.target_id,
                event.meta,
            ]
    elif kind == ExportKind.TEMPERATURE_LOG:
        qs = EvidenceArtifact.objects.filter(location=location, kind=EvidenceKind.TEMPERATURE)
        if since:
            qs = qs.filter(received_at__gte=since)
        for artifact in qs.select_related("task", "created_by").iterator():
            yield [
                artifact.received_at.isoformat(),
                getattr(artifact.task, "title", ""),
                artifact.numeric_value,
                artifact.status,
                getattr(artifact.created_by, "username", ""),
            ]
    elif kind == ExportKind.SHIFT_SUMMARY:
        qs = Shift.objects.filter(location=location)
        if since:
            qs = qs.filter(business_date__gte=since)
        for shift in qs.iterator():
            yield [
                shift.business_date.isoformat(),
                shift.kind,
                shift.state,
                shift.opened_at.isoformat() if shift.opened_at else "",
                shift.closed_at.isoformat() if shift.closed_at else "",
            ]
    elif kind == ExportKind.INCIDENT_REPORT:
        qs = Incident.objects.filter(location=location)
        if since:
            qs = qs.filter(created_at__gte=since)
        for incident in qs.iterator():
            yield [
                incident.created_at.isoformat(),
                incident.category,
                incident.severity,
                incident.summary,
                incident.state,
            ]


def import_library_template(*, location, actor, source_version: LibraryTemplateVersion) -> TemplateImport:
    """Copy a library version's checklists into a location.

    Re-importing a newer library version will not clobber a location that has
    edited its copy; that import is marked diverged instead.
    """
    require_tier(actor, location, CapabilityTier.MANAGER)
    from .models import TemplateItem

    marker = f"{source_version.library_id}:{source_version.version}"
    with transaction.atomic():
        created: list[int] = []
        diverged_items: list[str] = []
        adopted_items: list[str] = []
        for checklist_payload in source_version.payload.get("checklists", []):
            checklist, was_created = ChecklistTemplate.objects.update_or_create(
                location=location,
                name=checklist_payload["name"],
                version=checklist_payload.get("version", 1),
                defaults={
                    "organization": location.organization,
                    "phase": checklist_payload["phase"],
                    "imported_from_library_version": marker,
                },
            )
            if was_created:
                created.append(checklist.pk)

            seen_keys: set[str] = set()
            for item_payload in checklist_payload.get("items", []):
                # Key on a stable external id, not the title: keying on title
                # meant a locally renamed item was not recognised on re-import,
                # so the library's copy was silently added back alongside it.
                external_key = str(
                    item_payload.get("key") or slugify(item_payload["title"])
                )[:120]
                if not external_key:
                    raise DomainError(
                        f"Library item {item_payload['title']!r} has no usable key."
                    )
                if external_key in seen_keys:
                    # Two payload items collapsing to one key used to mean the
                    # second silently overwrote the first: two items in, one out,
                    # no error. Refuse the import instead of losing an item.
                    raise DomainError(
                        f"Library version {source_version} has two items with key "
                        f"{external_key!r} in checklist {checklist_payload['name']!r}. "
                        "Give them explicit distinct 'key' values."
                    )
                seen_keys.add(external_key)
                values = {
                    "title": item_payload["title"],
                    "description": item_payload.get("description", ""),
                    "due_offset_minutes": item_payload.get("due_offset_minutes"),
                    "evidence_kinds": item_payload.get("evidence_kinds", []),
                    "requires_verification": item_payload.get("requires_verification", False),
                    "blocks_phase_exit": item_payload.get("blocks_phase_exit", False),
                    "priority": item_payload.get("priority", Priority.MEDIUM),
                    "sort_order": item_payload.get("sort_order", 0),
                }
                incoming_hash = TemplateItem.content_hash(values)
                existing = TemplateItem.objects.filter(
                    checklist=checklist, external_key=external_key
                ).first()

                if existing is None:
                    # A hand-made item carries no external_key, so keying purely
                    # on it created a second copy alongside the operator's. Adopt
                    # a same-titled unkeyed item on first import instead.
                    existing = TemplateItem.objects.filter(
                        checklist=checklist, external_key="", title=values["title"]
                    ).first()
                    if existing is not None:
                        existing.external_key = external_key
                        # If the operator's copy already matches the library
                        # exactly, the library can keep managing it. If it does
                        # not, leave the hash empty: that marks the content as
                        # theirs, so no later version overwrites it.
                        if existing.current_content_hash() == incoming_hash:
                            existing.imported_content_hash = incoming_hash
                        else:
                            existing.imported_content_hash = ""
                        existing.save(
                            update_fields=["external_key", "imported_content_hash", "updated_at"]
                        )
                        adopted_items.append(existing.title)
                        continue

                if existing is None:
                    TemplateItem.objects.create(
                        organization=location.organization,
                        checklist=checklist,
                        external_key=external_key,
                        imported_content_hash=incoming_hash,
                        **values,
                    )
                    continue

                if existing.has_local_edits():
                    # The location owns its copy now. Overwriting it here is what
                    # `diverged` was supposed to prevent and never did.
                    diverged_items.append(existing.title)
                    continue

                for field, value in values.items():
                    setattr(existing, field, value)
                existing.imported_content_hash = incoming_hash
                existing.save()

        record = TemplateImport.objects.create(
            organization=location.organization,
            location=location,
            source_version=source_version,
            actor=actor,
            created_templates=created,
            diverged=bool(diverged_items),
        )
        AuditEvent.record(
            record,
            AuditVerb.TEMPLATE_IMPORTED,
            actor=actor,
            meta={
                "diverged": bool(diverged_items),
                "skipped": diverged_items,
                "adopted": adopted_items,
            },
        )
    # Transient (not a DB column): lets a caller such as a rollout report which
    # items were left alone without re-reading the audit meta.
    record._diverged_items = diverged_items
    return record


# --- Template rollout governance --------------------------------------------


def _rollout_target_locations(source_version, scope: str, region=None):
    org = source_version.library.organization
    qs = Location.objects.filter(organization=org, is_active=True)
    if scope == RolloutScope.REGION:
        if region is None:
            raise DomainError("A region is required for a region-scoped rollout.")
        if region.organization_id != org.id:
            raise DomainError("Region belongs to a different organization.")
        qs = qs.filter(region=region)
    return qs.order_by("name")


def request_template_rollout(*, actor, source_version, scope: str, region=None) -> "TemplateRollout":
    """Queue a rollout of one library version across a region or organization.

    Authorisation is by target: the actor must hold MANAGER or above at *every*
    location the rollout would touch. That naturally scopes it -- an org owner
    clears the whole org, an area manager clears only their region, and a store
    manager cannot roll anything out beyond their one site.
    """
    if scope not in RolloutScope.values:
        raise DomainError(f"Unknown rollout scope: {scope!r}.")
    targets = list(_rollout_target_locations(source_version, scope, region))
    if not targets:
        raise DomainError("No active locations match this rollout scope.")
    for location in targets:
        require_tier(actor, location, CapabilityTier.MANAGER)

    org = source_version.library.organization
    with transaction.atomic():
        rollout = TemplateRollout.objects.create(
            organization=org,
            source_version=source_version,
            scope=scope,
            region=region if scope == RolloutScope.REGION else None,
            initiated_by=actor,
            state=RolloutState.PENDING,
            total=len(targets),
        )
        TemplateRolloutTarget.objects.bulk_create(
            [
                TemplateRolloutTarget(organization=org, location=loc, rollout=rollout)
                for loc in targets
            ]
        )
        AuditEvent.record(
            rollout, AuditVerb.ROLLOUT_STARTED, actor=actor,
            meta={"scope": scope, "locations": len(targets)},
        )
    from .tasks import run_template_rollout

    enqueue_on_commit(run_template_rollout, rollout.pk)
    return rollout


def execute_rollout(rollout: "TemplateRollout") -> "TemplateRollout":
    """Apply the rollout's version to each target location, recording per-site
    outcome. Safe to re-run: a target already applied is left alone."""
    rollout.state = RolloutState.RUNNING
    rollout.started_at = rollout.started_at or timezone.now()
    rollout.save(update_fields=["state", "started_at", "updated_at"])

    pending = rollout.targets.filter(
        state__in=[RolloutTargetState.PENDING, RolloutTargetState.FAILED]
    ).select_related("location")
    for target in pending:
        _apply_rollout_target(rollout, target)

    with transaction.atomic():
        rollout.recount()
        rollout.finished_at = timezone.now()
        rollout.save(update_fields=["total", "applied", "diverged", "failed", "state", "finished_at", "updated_at"])
        AuditEvent.record(
            rollout, AuditVerb.ROLLOUT_FINISHED, actor=rollout.initiated_by,
            meta={"applied": rollout.applied, "diverged": rollout.diverged, "failed": rollout.failed},
        )
    return rollout


def _apply_rollout_target(rollout: "TemplateRollout", target: "TemplateRolloutTarget") -> None:
    try:
        with transaction.atomic():
            record = import_library_template(
                location=target.location,
                actor=rollout.initiated_by,
                source_version=rollout.source_version,
            )
            target.template_import = record
            target.diverged_items = getattr(record, "_diverged_items", [])
            target.state = (
                RolloutTargetState.DIVERGED if record.diverged else RolloutTargetState.APPLIED
            )
            target.detail = ""
            target.applied_at = timezone.now()
            target.save()
    except Exception as exc:  # noqa: BLE001 - one bad site must not stop the rollout
        logger.exception("Rollout %s failed at location %s", rollout.pk, target.location_id)
        target.state = RolloutTargetState.FAILED
        target.detail = str(exc)[:2000]
        target.save(update_fields=["state", "detail", "updated_at"])


def record_support_action(*, actor, location, action: str, reason: str, metadata: dict | None = None) -> SupportAction:
    """Break-glass logging for support access. A reason is mandatory."""
    if not (reason or "").strip():
        raise DomainError("Support actions require a reason.")
    record = SupportAction.objects.create(
        organization=location.organization if location else None,
        location=location,
        actor=actor,
        action=action,
        reason=reason,
        metadata=metadata or {},
    )
    AuditEvent.record(record, AuditVerb.SUPPORT_ACTION, actor=actor, meta={"action": action})
    return record


def _purge_files(queryset, field_name: str, chunk_size: int = 500) -> int:
    """Delete stored files before their rows.

    Django never removes the underlying file when a model with a FileField is
    deleted, so retention was reporting rows purged while every "deleted"
    evidence photo stayed on disk indefinitely.

    Streamed in chunks and projected to just (pk, path): a year of evidence is
    hundreds of thousands of rows, and hydrating full model instances to reach
    one field would pull the whole table into memory.
    """
    removed = 0
    storage = queryset.model._meta.get_field(field_name).storage
    rows = (
        queryset.exclude(**{field_name: ""})
        .exclude(**{f"{field_name}__isnull": True})
        .values_list("pk", field_name)
        .iterator(chunk_size=chunk_size)
    )
    for pk, name in rows:
        if not name:
            continue
        try:
            storage.delete(name)
            removed += 1
        except (OSError, ValueError, NotImplementedError):
            # A missing or unreachable blob must not stop the row purge; the
            # point of retention is that the row goes away.
            logger.exception("Retention could not delete %s for %s", field_name, pk)
    return removed


def apply_retention_policy(policy, now=None) -> dict[str, int]:
    """Purge data past its retention window for one policy."""
    now = now or timezone.now()
    results: dict[str, int] = {}

    evidence_cutoff = now - timedelta(days=policy.evidence_days)
    evidence_qs = EvidenceArtifact.objects.filter(received_at__lt=evidence_cutoff)
    temp_cutoff = now - timedelta(days=policy.temperature_log_days)
    evidence_qs = evidence_qs.filter(
        Q(kind=EvidenceKind.TEMPERATURE, received_at__lt=temp_cutoff) | ~Q(kind=EvidenceKind.TEMPERATURE)
    )
    if policy.location_id:
        evidence_qs = evidence_qs.filter(location_id=policy.location_id)
    else:
        evidence_qs = evidence_qs.filter(organization_id=policy.organization_id)
    results["evidence_files"] = _purge_files(evidence_qs, "file")
    results["evidence"] = evidence_qs.delete()[0]

    log_cutoff = now - timedelta(days=policy.manager_log_days)
    log_qs = ManagerLogEntry.objects.filter(created_at__lt=log_cutoff, state=ResolutionState.RESOLVED)
    log_qs = (
        log_qs.filter(location_id=policy.location_id)
        if policy.location_id
        else log_qs.filter(organization_id=policy.organization_id)
    )
    # Evidence attached to these entries cascades away; its files would not.
    results["log_evidence_files"] = _purge_files(
        EvidenceArtifact.objects.filter(log_entry__in=log_qs), "file"
    )
    results["manager_log"] = log_qs.delete()[0]

    export_cutoff = now - timedelta(days=policy.exports_days)
    export_qs = ExportRun.objects.filter(created_at__lt=export_cutoff)
    export_qs = (
        export_qs.filter(location_id=policy.location_id)
        if policy.location_id
        else export_qs.filter(organization_id=policy.organization_id)
    )
    results["export_files"] = _purge_files(export_qs, "artifact")
    results["exports"] = export_qs.delete()[0]

    audit_cutoff = now - timedelta(days=policy.audit_days)
    audit_qs = AuditEvent.objects.filter(location_id=policy.location_id) if policy.location_id else AuditEvent.objects.filter(organization_id=policy.organization_id)
    # purge_for_retention is the only sanctioned path past the append-only guard.
    results["audit"] = audit_qs.purge_for_retention(audit_cutoff)[0]

    policy.last_applied_at = now
    policy.save(update_fields=["last_applied_at", "updated_at"])
    AuditEvent.record(policy, AuditVerb.RETENTION_APPLIED, actor=None, meta=results)
    return results
