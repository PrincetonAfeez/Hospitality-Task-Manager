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
import secrets
import tempfile
import urllib.error
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterable

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.db import IntegrityError, connection, transaction
from django.db.models import Prefetch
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
    InvoiceStatus,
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
    ShiftKind,
    ShiftState,
    SubscriptionStatus,
    TaskPhase,
    TaskState,
)
from . import webhooks
from .billing import BillingError, get_gateway, parse_card
from .evidence import validate_evidence
from django.db import models

from .models import (
    ApiToken,
    AppliedMutation,
    AuditEvent,
    AvailabilityEvent,
    BillingEvent,
    Certification,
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
    Invitation,
    Invoice,
    LibraryTemplateVersion,
    Location,
    Membership,
    ManagerLogEntry,
    Notification,
    NotificationPreference,
    OfflineReplayConflict,
    Organization,
    OrganizationMembership,
    OutboxEvent,
    RegionMembership,
    Payment,
    Plan,
    RecurringRule,
    ServiceStandard,
    Shift,
    StandardMiss,
    Subscription,
    SupportAction,
    TaskInstance,
    TemplateImport,
    TemplateItem,
    TemplateRollout,
    TemplateRolloutTarget,
    TimingCheck,
    TrainingResource,
)
from .policies import (
    InsufficientTier,
    can_see_task,
    effective_tier,
    require_member,
    require_org_tier,
    require_tier,
)

logger = logging.getLogger(__name__)


def _send_email(message) -> bool:
    """Best-effort transactional send that *records* failures instead of
    swallowing them silently. Notification email is never fatal to the caller,
    but an operator has to be able to see when a mail server is dropping it."""
    try:
        message.send(fail_silently=False)
        return True
    except Exception:  # noqa: BLE001 - delivery is best-effort, visibility is not
        logger.exception("Email send failed: %r", getattr(message, "subject", ""))
        return False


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
                elif (
                    shift.state == ShiftState.SCHEDULED
                    and (
                        shift.template_id != template.pk
                        or shift.template_version != template.version
                        or shift.utc_start != start
                        or shift.utc_end != end
                    )
                ):
                    # Rule/template edits must retarget future SCHEDULED rows;
                    # get_or_create alone left them pinned to the old template.
                    shift.template = template
                    shift.template_version = template.version
                    shift.utc_start = start
                    shift.utc_end = end
                    shift.save(
                        update_fields=[
                            "template",
                            "template_version",
                            "utc_start",
                            "utc_end",
                            "updated_at",
                        ]
                    )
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

        try:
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
        except IntegrityError:
            if not client_idempotency_key:
                raise
            # Concurrent replay with the same key: return the winner's row.
            return EvidenceArtifact.objects.get(
                location=location, client_idempotency_key=client_idempotency_key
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
            if task.requires_verification and task.state == TaskState.COMPLETED:
                notify_managers(
                    task.location,
                    NotificationVerb.VERIFICATION_REQUESTED,
                    actor,
                    task,
                    f"Verification requested: {task.title}",
                )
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
        if shift.state not in (ShiftState.CLOSING, ShiftState.CLOSED):
            raise DomainError(
                "Handoff packets can only be frozen while the shift is closing or closed."
            )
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


def generate_handoff_summary(packet: HandoffPacket, *, actor=None, force: bool = False) -> str:
    """Produce (and cache) a natural-language briefing for a frozen handoff.

    Returns the stored summary unless ``force`` is set, so the LLM is called at
    most once per packet by default. The model is fed the structured snapshot the
    packet already holds -- no re-querying, and the summary can never drift from
    what was frozen."""
    from .ai import get_llm

    if packet.ai_summary and not force:
        return packet.ai_summary
    snapshot = packet.snapshot or {}
    context = {
        "location": packet.location.name,
        "business_date": snapshot.get("business_date"),
        "tasks": snapshot.get("tasks", []),
        "outstanding_blockers": snapshot.get("outstanding_blockers", []),
        "carry_forward": snapshot.get("carry_forward", []),
        "active_86": snapshot.get("active_86", []),
        "incidents": snapshot.get("incidents", []),
    }
    summary = get_llm().summarize_shift(context)
    packet.ai_summary = summary
    packet.ai_summary_generated_at = timezone.now()
    packet.save(update_fields=["ai_summary", "ai_summary_generated_at", "updated_at"])
    AuditEvent.record(packet, AuditVerb.AI_SUMMARY_GENERATED, actor=actor)
    return summary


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


# Verbs urgent enough to leave the system the moment they happen, for users who
# opt in. Everything else waits for the daily digest. Keep this set small: it is
# the line between "signal" and "an inbox nobody reads".
IMMEDIATE_EMAIL_VERBS = frozenset(
    {
        NotificationVerb.ESCALATED,
        NotificationVerb.CERT_EXPIRING,
    }
)
# Verbs that may also fan out to SMS / web push when the user opted in.
# Handoff-ready is push/SMS-only (not immediate email) so digests stay calm.
IMMEDIATE_PUSH_SMS_VERBS = frozenset(
    {
        NotificationVerb.ESCALATED,
        NotificationVerb.CERT_EXPIRING,
        NotificationVerb.HANDOFF_READY,
    }
)


def notify_managers(location, verb: str, actor, obj, message: str, *, minimum_tier: int | None = None) -> int:
    """Notify every user with effective manager+ access at the location.

    Includes direct Membership, RegionMembership, and OrganizationMembership
    holders (deduped). ``minimum_tier`` defaults to MANAGER; escalation rules
    may raise it via ``recipient_tier``.
    """
    from django.contrib.auth import get_user_model

    from .policies import effective_tier

    floor = minimum_tier if minimum_tier is not None else CapabilityTier.MANAGER
    User = get_user_model()
    candidate_ids = set(
        location.memberships.filter(is_active=True).values_list("user_id", flat=True)
    )
    if location.region_id:
        candidate_ids.update(
            RegionMembership.objects.filter(
                region_id=location.region_id, is_active=True
            ).values_list("user_id", flat=True)
        )
    candidate_ids.update(
        OrganizationMembership.objects.filter(
            organization_id=location.organization_id, is_active=True
        ).values_list("user_id", flat=True)
    )
    users = list(User.objects.filter(pk__in=candidate_ids, is_active=True))
    recipients = [
        user for user in users
        if (tier := effective_tier(user, location)) is not None and tier >= floor
    ]
    notifications = [
        Notification(
            organization=location.organization,
            location=location,
            recipient=user,
            actor=actor if getattr(actor, "is_authenticated", False) else None,
            verb=verb,
            object_type=obj.__class__.__name__,
            object_id=str(obj.pk),
            message=message[:240],
        )
        for user in recipients
    ]
    Notification.objects.bulk_create(notifications)
    _deliver_immediate(recipients, location, verb, message)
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
    _deliver_immediate([user], location, verb, message)
    return 1


def _deliver_immediate(users, location, verb: str, message: str) -> None:
    """Fan urgent notifications to email / SMS / web push for opted-in users.

    Email immediate remains opt-in (no preference row => no mail). Push defaults
    on when a subscription exists; SMS requires an explicit phone + flag.
    Sends run on ``transaction.on_commit`` and are best-effort.
    """
    if not users:
        return
    prefs = list(
        NotificationPreference.objects.filter(user__in=users).select_related("user")
    )
    prefs_by_user = {p.user_id: p for p in prefs}
    try:
        label = NotificationVerb(verb).label
    except ValueError:
        label = verb
    subject = f"[{location.name}] {label}"

    email_targets = []
    if verb in IMMEDIATE_EMAIL_VERBS:
        email_targets = [
            p.user.email
            for p in prefs
            if p.email_immediate and p.user.email
        ]

    def _send():
        from .notify_channels import send_sms, send_web_push
        from .models import PushSubscription

        for address in email_targets:
            _send_email(
                EmailMessage(
                    subject=subject,
                    body=message,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[address],
                )
            )
        if verb not in IMMEDIATE_PUSH_SMS_VERBS:
            return
        for user in users:
            pref = prefs_by_user.get(user.pk)
            if pref is not None and pref.sms_immediate and pref.phone_number:
                try:
                    send_sms(to=pref.phone_number, body=f"{subject}: {message}")
                except Exception:  # noqa: BLE001
                    logger.exception("SMS notify failed for user %s", user.pk)
            if pref is None or pref.push_immediate:
                for sub in PushSubscription.objects.filter(user=user):
                    try:
                        send_web_push(
                            subscription=sub.as_subscription_info(),
                            title=subject,
                            body=message,
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("Web push failed for user %s", user.pk)

    transaction.on_commit(_send)


def mark_notifications_read(user, ids: Iterable[int] | None = None, location=None) -> int:
    """Mark a user's notifications read. Nothing could clear them before."""
    qs = Notification.objects.filter(recipient=user, read_at__isnull=True)
    if location is not None:
        qs = qs.filter(location=location)
    if ids is not None:
        qs = qs.filter(id__in=list(ids))
    return qs.update(read_at=timezone.now())


# --- Notification delivery (digest) -----------------------------------------


def notification_preference_for(user) -> NotificationPreference:
    """The user's delivery preferences, creating defaults on first access."""
    pref, _ = NotificationPreference.objects.get_or_create(user=user)
    return pref


def build_user_digest(user, now=None) -> dict:
    """Assemble one user's daily briefing across every location they can reach.

    Read-only. Rolls up the operational backlog a manager actually needs to see
    first thing: unread notifications, overdue corrective actions, open
    incidents, and (for managers) certification gaps. Cert gaps are gated on
    ``can_manage`` so a line cook's digest never leaks who is missing a
    credential.
    """
    from .entitlement import entitled_locations
    from .policies import can_manage
    from .selectors import certification_gaps, open_corrective_actions

    now = now or timezone.now()
    unread = list(
        Notification.objects.filter(recipient=user, read_at__isnull=True).order_by("-created_at")[:20]
    )
    sections = []
    for location in entitled_locations(user).select_related("organization"):
        overdue = [ca for ca in open_corrective_actions(location) if ca.is_overdue]
        incidents = list(
            Incident.objects.filter(location=location, state=ResolutionState.OPEN)
            .order_by("-severity", "-created_at")[:10]
        )
        gaps = certification_gaps(location) if can_manage(user, location) else []
        if overdue or incidents or gaps:
            sections.append(
                {
                    "location": location,
                    "overdue_capas": overdue,
                    "open_incidents": incidents,
                    "cert_gaps": gaps,
                }
            )
    backlog = sum(
        len(s["overdue_capas"]) + len(s["open_incidents"]) + len(s["cert_gaps"]) for s in sections
    )
    return {
        "user": user,
        "generated_at": now,
        "unread": unread,
        "sections": sections,
        "item_count": len(unread) + backlog,
    }


def render_digest_email(digest: dict) -> tuple[str, str]:
    """Plain-text daily digest. Kept text-only on purpose: it has to render in
    every mail client and is the same content a future HTML template would wrap."""
    lines = ["Your Shift OS daily briefing", ""]
    if digest["unread"]:
        lines.append(f"Unread notifications ({len(digest['unread'])}):")
        lines += [f"  - {n.message}" for n in digest["unread"][:10]]
        lines.append("")
    for section in digest["sections"]:
        lines.append(f"== {section['location'].name} ==")
        if section["overdue_capas"]:
            lines.append(f"  Overdue corrective actions ({len(section['overdue_capas'])}):")
            for ca in section["overdue_capas"][:10]:
                due = ca.due_at.date().isoformat() if ca.due_at else "no due date"
                lines.append(f"    - {ca.title} (due {due})")
        if section["open_incidents"]:
            lines.append(f"  Open incidents ({len(section['open_incidents'])}):")
            lines += [f"    - {inc.summary}" for inc in section["open_incidents"][:10]]
        if section["cert_gaps"]:
            lines.append(f"  Certification gaps ({len(section['cert_gaps'])}):")
            for gap in section["cert_gaps"][:10]:
                lines.append(f"    - {gap['user']} needs {gap['certification_type']}")
        lines.append("")
    subject = f"Shift OS briefing — {digest['item_count']} item(s) need attention"
    return subject, "\n".join(lines).rstrip() + "\n"


def send_daily_digest(user, now=None) -> bool:
    """Email one user their digest. No-op (returns False) when there is nothing
    to say or the user has no email address, so an empty inbox never generates a
    'you have 0 things to do' email."""
    if not getattr(user, "email", ""):
        return False
    digest = build_user_digest(user, now=now)
    if digest["item_count"] == 0:
        return False
    subject, body = render_digest_email(digest)
    return _send_email(
        EmailMessage(
            subject=subject, body=body, from_email=settings.DEFAULT_FROM_EMAIL, to=[user.email]
        )
    )


def send_all_daily_digests(now=None) -> int:
    """Send the daily digest to every eligible user. Driven by a beat job.

    Eligibility is "has any active location/region/org grant, has an email, and
    hasn't opted out" — expressed as an *exclusion* of users whose preference
    row turns the digest off, so the default (no row) is opted in without
    materialising a row for everyone. One user's mail failure never stops the
    sweep.
    """
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    opted_out = set(
        NotificationPreference.objects.filter(daily_digest=False).values_list("user_id", flat=True)
    )
    users = (
        get_user_model()
        .objects.filter(
            Q(memberships__is_active=True)
            | Q(region_memberships__is_active=True)
            | Q(organization_memberships__is_active=True)
        )
        .exclude(email="")
        .exclude(id__in=opted_out)
        .distinct()
    )
    sent = 0
    for user in users:
        try:
            if send_daily_digest(user, now=now):
                sent += 1
        except Exception:  # noqa: BLE001 - one recipient must not stop the rest
            logger.exception("Daily digest failed for user %s", user.pk)
    return sent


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
                    minimum_tier=rule.recipient_tier,
                )
                extra = [
                    addr.strip()
                    for addr in (rule.recipients or [])
                    if isinstance(addr, str) and "@" in addr.strip()
                ]
                if extra:
                    from .tasks import deliver_email

                    enqueue_on_commit(
                        deliver_email,
                        f"[{rule.location.name}] {rule.name}",
                        f"{rule.name}: {target}",
                        extra,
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
            provider="webhook",
            status__in=(IntegrationStatus.CONFIGURED, IntegrationStatus.CONNECTED),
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
        secret = (integration.secrets() or {}).get("signing_secret")
        if not secret:
            failures.append(f"{integration.pk}: signing_secret required before delivery")
            continue
        headers["X-ShiftOS-Signature"] = _sign_webhook(secret, timestamp, body)
        headers["X-ShiftOS-Timestamp"] = timestamp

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
    require_member(actor, location)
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

    try:
        with transaction.atomic():
            run = ImportRun.objects.create(
                organization=location.organization,
                location=location,
                source=source,
                idempotency_key=idempotency_key,
                raw_snapshot=payload,
                status=RunState.RUNNING,
                created_by=actor,
            )
    except IntegrityError:
        return ImportRun.objects.get(
            location=location, source=source, idempotency_key=idempotency_key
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

    Claiming is atomic (PENDING → RUNNING) so concurrent workers cannot both
    render the same run; a second caller exits idempotently.
    """
    with transaction.atomic():
        claimed = (
            locked(ExportRun.objects.filter(pk=run.pk, status=RunState.PENDING)).first()
        )
        if claimed is None:
            current = ExportRun.objects.filter(pk=run.pk).first()
            if current is None:
                raise DomainError("Export run no longer exists.")
            return current
        run = claimed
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
    from .tasks import run_template_rollout

    enqueue_on_commit(run_template_rollout, rollout.pk)
    return rollout


def execute_rollout(rollout: "TemplateRollout") -> "TemplateRollout":
    """Apply the rollout's version to each target location, recording per-site
    outcome. Safe to re-run: a target already applied is left alone."""
    with transaction.atomic():
        claimed = locked(
            TemplateRollout.objects.filter(
                pk=rollout.pk,
                state__in=[RolloutState.PENDING, RolloutState.RUNNING],
            )
        ).first()
        if claimed is None:
            return TemplateRollout.objects.get(pk=rollout.pk)
        was_pending = claimed.state == RolloutState.PENDING
        rollout = claimed
        rollout.state = RolloutState.RUNNING
        rollout.started_at = rollout.started_at or timezone.now()
        rollout.save(update_fields=["state", "started_at", "updated_at"])
        if was_pending:
            AuditEvent.record(
                rollout,
                AuditVerb.ROLLOUT_STARTED,
                actor=rollout.initiated_by,
                meta={"scope": rollout.scope, "locations": rollout.total, "queued": False},
            )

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


# --- Billing & onboarding ---------------------------------------------------


def subscription_for(organization):
    return Subscription.objects.filter(organization=organization).first()


def start_subscription_trial(organization, *, email: str, actor=None) -> Subscription:
    """Open a trialing subscription for a restaurant via the billing gateway."""
    gateway = get_gateway()
    customer_id = gateway.create_customer(organization=organization, email=email)
    gw = gateway.start_trial(customer_id=customer_id, plan="pro", organization=organization)
    sub, _ = Subscription.objects.update_or_create(
        organization=organization,
        defaults={
            "plan": "pro",
            "status": gw.status,
            "trial_ends_at": gw.trial_ends_at,
            "current_period_end": gw.current_period_end,
            "gateway_customer_id": gw.customer_id,
            "gateway_subscription_id": gw.subscription_id or "",
        },
    )
    AuditEvent.record(
        sub.organization, AuditVerb.SUBSCRIPTION_STARTED, actor=actor, meta={"plan": "pro"}
    )
    return sub


def create_billing_checkout(subscription: Subscription, *, success_url: str, cancel_url: str) -> str:
    seats = max(1, billable_seats(subscription.organization))
    return get_gateway().create_checkout_url(
        subscription=subscription,
        success_url=success_url,
        cancel_url=cancel_url,
        quantity=seats,
    )


def sync_subscription_seats(subscription: Subscription, *, enqueue_retry: bool = True) -> None:
    """Push local seat count to Stripe when a gateway subscription exists."""
    if getattr(settings, "BILLING_GATEWAY", "fake") != "stripe":
        return
    if not subscription.gateway_subscription_id:
        return
    seats = max(1, billable_seats(subscription.organization))
    try:
        get_gateway().update_subscription_quantity(
            subscription_id=subscription.gateway_subscription_id, quantity=seats
        )
    except BillingError:
        logger.exception("Seat sync failed for subscription %s", subscription.pk)
        if not enqueue_retry:
            raise
        try:
            from .tasks import sync_subscription_seats_task

            sync_subscription_seats_task.apply_async(args=[subscription.pk], countdown=60)
        except Exception:  # noqa: BLE001 - never fail the membership write
            logger.exception("Could not enqueue seat-sync retry for %s", subscription.pk)


def activate_subscription(subscription: Subscription, *, actor=None) -> Subscription:
    subscription.status = SubscriptionStatus.ACTIVE
    subscription.canceled_at = None
    subscription.save(update_fields=["status", "canceled_at", "updated_at"])
    AuditEvent.record(subscription.organization, AuditVerb.SUBSCRIPTION_ACTIVATED, actor=actor)
    return subscription


def cancel_subscription(subscription: Subscription, *, actor=None) -> Subscription:
    """Cancel locally only after the payment provider confirms.

    Swallowing a gateway failure while flipping local status to canceled left
    Stripe collecting while the app treated the tenant as gone — reverse drift.
    """
    if subscription.gateway_subscription_id:
        try:
            get_gateway().cancel(subscription_id=subscription.gateway_subscription_id)
        except BillingError:
            logger.exception("Gateway cancel failed for subscription %s", subscription.pk)
            raise
    subscription.status = SubscriptionStatus.CANCELED
    subscription.canceled_at = timezone.now()
    subscription.save(update_fields=["status", "canceled_at", "updated_at"])
    AuditEvent.record(subscription.organization, AuditVerb.SUBSCRIPTION_CANCELED, actor=actor)
    return subscription


# --- Billing: plans, metering, invoicing, dunning ---------------------------


def available_plans() -> list:
    return list(Plan.objects.filter(is_active=True))


def billable_seats(organization) -> int:
    """Active seats for an organization, deduplicated by user.

    Counts location Membership, OrganizationMembership, and RegionMembership
    grants so area/org managers are metered even without a per-location row.
    """
    from .models import OrganizationMembership, RegionMembership

    user_ids = set(
        Membership.objects.filter(organization=organization, is_active=True).values_list(
            "user_id", flat=True
        )
    )
    user_ids.update(
        OrganizationMembership.objects.filter(
            organization=organization, is_active=True
        ).values_list("user_id", flat=True)
    )
    user_ids.update(
        RegionMembership.objects.filter(
            region__organization=organization, is_active=True
        ).values_list("user_id", flat=True)
    )
    return len(user_ids)


def offboard_member(membership: Membership, *, actor=None) -> Membership:
    """Deactivate a location membership and sync Stripe seat quantity."""
    if not membership.is_active:
        return membership
    if actor is not None and membership.user_id == getattr(actor, "pk", None):
        raise DomainError("You cannot offboard yourself.")
    if membership.capability_tier >= CapabilityTier.OWNER:
        other_owners = Membership.objects.filter(
            organization_id=membership.organization_id,
            is_active=True,
            capability_tier__gte=CapabilityTier.OWNER,
        ).exclude(pk=membership.pk)
        org_owners = OrganizationMembership.objects.filter(
            organization_id=membership.organization_id,
            is_active=True,
            capability_tier__gte=CapabilityTier.OWNER,
        ).exclude(user_id=membership.user_id)
        if not other_owners.exists() and not org_owners.exists():
            raise DomainError("Cannot offboard the last owner of this organization.")
    if actor is not None:
        require_tier(actor, membership.location, CapabilityTier.MANAGER)
        actor_tier = effective_tier(actor, membership.location)
        if actor_tier is not None and membership.capability_tier > actor_tier:
            raise InsufficientTier("Cannot offboard a member above your tier.")
    membership.is_active = False
    membership.save(update_fields=["is_active", "updated_at"])
    # Machine credentials must die with the membership; a later re-invite must
    # mint a new token rather than reviving the old bearer secret.
    for token in ApiToken.objects.filter(
        owner_id=membership.user_id, location_id=membership.location_id, revoked_at__isnull=True
    ):
        token.revoke(actor=actor)
        token.save()
    AuditEvent.record(
        membership,
        AuditVerb.MEMBER_OFFBOARDED,
        actor=actor,
        meta={"user_id": membership.user_id},
    )
    sub = Subscription.objects.filter(organization_id=membership.organization_id).first()
    if sub is not None:
        sync_subscription_seats(sub)
    return membership


def subscription_amount_cents(subscription) -> int:
    """What this subscription owes for one period at its current headcount."""
    plan = subscription.plan_detail()
    if plan is None:
        return 0
    return plan.price_cents(billable_seats(subscription.organization))


def change_plan(subscription, *, plan_code: str, actor=None):
    plan = Plan.objects.filter(code=plan_code, is_active=True).first()
    if plan is None:
        raise DomainError("Unknown plan.")
    gateway = get_gateway()
    seats = max(1, billable_seats(subscription.organization))
    if subscription.gateway_subscription_id:
        try:
            gateway.update_subscription_plan(
                subscription_id=subscription.gateway_subscription_id,
                plan_code=plan.code,
                quantity=seats,
            )
        except BillingError:
            logger.exception("Gateway plan change failed for subscription %s", subscription.pk)
            raise DomainError("Could not update plan with the payment provider.") from None
    subscription.plan = plan.code
    subscription.save(update_fields=["plan", "updated_at"])
    AuditEvent.record(
        subscription.organization, AuditVerb.PLAN_CHANGED, actor=actor, meta={"plan": plan.code}
    )
    return subscription


def attach_payment_method(subscription, *, card_number: str, actor=None):
    """Validate a simulated card and store only its brand + last four.

    The full number is handed to ``parse_card`` for validation and then dropped
    on the floor -- nothing here, or in the gateway, persists a PAN. Subsequent
    charges reference the stored last four as an opaque token."""
    brand, last4 = parse_card(card_number)  # raises BillingError on a bad number
    subscription.card_brand = brand
    subscription.card_last4 = last4
    subscription.save(update_fields=["card_brand", "card_last4", "updated_at"])
    AuditEvent.record(
        subscription.organization,
        AuditVerb.PAYMENT_METHOD_ATTACHED,
        actor=actor,
        meta={"brand": brand, "last4": last4},
    )
    return subscription


def _period_bounds(subscription, now):
    period_days = getattr(settings, "BILLING_PERIOD_DAYS", 30)
    start = subscription.current_period_end or now
    if start < now:  # a lapsed period: bill from now rather than backdating
        start = now
    return start, start + timedelta(days=period_days)


def _attempt_payment(subscription, invoice, *, actor=None, now=None) -> bool:
    """Run one collection attempt against ``invoice`` using the stored card and
    reconcile subscription state. Returns whether it succeeded.

    A decline is not an exception: it flips the subscription to PAST_DUE and
    bumps the dunning counter, leaving a durable ``Payment`` row either way."""
    now = now or timezone.now()
    invoice.attempts += 1
    if not subscription.has_payment_method:
        succeeded, reason = False, "no_payment_method"
    else:
        result = get_gateway().charge(
            customer_id=subscription.gateway_customer_id,
            amount_cents=invoice.amount_cents,
            card_last4=subscription.card_last4,
        )
        succeeded, reason = result.succeeded, result.failure_reason
    Payment.objects.create(
        invoice=invoice,
        amount_cents=invoice.amount_cents,
        succeeded=succeeded,
        card_brand=subscription.card_brand,
        card_last4=subscription.card_last4,
        failure_reason=reason,
    )
    if succeeded:
        invoice.status = InvoiceStatus.PAID
        invoice.paid_at = now
        invoice.save(update_fields=["status", "paid_at", "attempts", "updated_at"])
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.current_period_end = invoice.period_end
        subscription.canceled_at = None
        subscription.dunning_attempts = 0
        subscription.save(
            update_fields=[
                "status", "current_period_end", "canceled_at", "dunning_attempts", "updated_at"
            ]
        )
        AuditEvent.record(
            invoice, AuditVerb.PAYMENT_SUCCEEDED, actor=actor,
            meta={"amount_cents": invoice.amount_cents},
        )
    else:
        invoice.status = InvoiceStatus.FAILED
        invoice.save(update_fields=["status", "attempts", "updated_at"])
        subscription.status = SubscriptionStatus.PAST_DUE
        subscription.dunning_attempts = (subscription.dunning_attempts or 0) + 1
        subscription.save(update_fields=["status", "dunning_attempts", "updated_at"])
        AuditEvent.record(invoice, AuditVerb.PAYMENT_FAILED, actor=actor, meta={"reason": reason})
    return succeeded


def charge_subscription(subscription, *, actor=None, now=None):
    """Issue an invoice for the current period and attempt to collect it.

    Re-reads the subscription under a row lock before writing, like every other
    write path in this module -- two collection attempts against the same
    subscription (a beat run racing a manual payment) must not both issue an
    invoice."""
    now = now or timezone.now()
    with transaction.atomic():
        sub = locked(Subscription.objects.filter(pk=subscription.pk)).get()
        # Already paid through a future period (concurrent beat or manual pay).
        if (
            sub.status == SubscriptionStatus.ACTIVE
            and sub.current_period_end
            and sub.current_period_end > now
        ):
            return (
                sub.invoices.filter(status=InvoiceStatus.PAID)
                .order_by("-created_at")
                .first()
            )
        seats = billable_seats(sub.organization)
        amount = subscription_amount_cents(sub)
        start, end = _period_bounds(sub, now)
        existing = Invoice.objects.filter(
            subscription=sub, period_start=start
        ).first()
        if existing is not None:
            if existing.status != InvoiceStatus.PAID:
                _attempt_payment(sub, existing, actor=actor, now=now)
            return existing
        invoice = Invoice.objects.create(
            organization=sub.organization,
            subscription=sub,
            plan_code=sub.plan,
            period_start=start,
            period_end=end,
            seats=seats,
            amount_cents=amount,
        )
        AuditEvent.record(
            invoice, AuditVerb.INVOICE_ISSUED, actor=actor,
            meta={"amount_cents": amount, "seats": seats},
        )
        _attempt_payment(sub, invoice, actor=actor, now=now)
    return invoice


def pay_now(subscription, *, card_number: str, actor=None, now=None):
    """Interactive path from the payment form: attach the card and collect.

    Serialised on the subscription row and idempotent: if the current period is
    already paid (a double-clicked "Pay", or "Update card" on an active plan),
    it stores the new card but does *not* charge again. Retries the outstanding
    invoice when past due, otherwise issues a fresh one. Never raises on a
    *decline* -- it returns the invoice so the caller can show the reason from
    the recorded payment; only an unparseable card number raises."""
    now = now or timezone.now()
    with transaction.atomic():
        sub = locked(Subscription.objects.filter(pk=subscription.pk)).get()
        attach_payment_method(sub, card_number=card_number, actor=actor)
        outstanding = (
            sub.invoices.exclude(status=InvoiceStatus.PAID).order_by("-created_at").first()
        )
        if outstanding is not None:
            _attempt_payment(sub, outstanding, actor=actor, now=now)
            return outstanding
        if (
            sub.status == SubscriptionStatus.ACTIVE
            and sub.current_period_end
            and sub.current_period_end > now
        ):
            # Already paid through the current period -- updating the card must
            # not re-charge it.
            return sub.invoices.filter(status=InvoiceStatus.PAID).order_by("-created_at").first()
        return charge_subscription(sub, actor=actor, now=now)


def close_billing_periods(now=None) -> dict:
    """Charge every active subscription whose period has ended. Beat-driven.

    When BILLING_GATEWAY=stripe, Stripe Billing owns collection; local charging
    is skipped and status is driven by webhooks.
    """
    now = now or timezone.now()
    if getattr(settings, "BILLING_GATEWAY", "fake") == "stripe":
        return {"charged": 0, "failed": 0, "skipped": "stripe"}
    due = Subscription.objects.filter(
        status=SubscriptionStatus.ACTIVE, current_period_end__lt=now
    )
    charged = failed = 0
    for subscription in due:
        try:
            invoice = charge_subscription(subscription, now=now)
        except Exception:  # noqa: BLE001 - one tenant must not stop the run
            logger.exception("Billing period close failed for subscription %s", subscription.pk)
            continue
        if invoice is None:
            continue
        if invoice.status == InvoiceStatus.PAID:
            charged += 1
        else:
            failed += 1
            _send_dunning_email(subscription, invoice)
    return {"charged": charged, "failed": failed}


def run_dunning(now=None) -> dict:
    """Work the past-due queue: retry collection, notify, and cancel once the
    attempt budget is spent. Beat-driven.

    Stripe owns dunning when BILLING_GATEWAY=stripe.
    """
    now = now or timezone.now()
    if getattr(settings, "BILLING_GATEWAY", "fake") == "stripe":
        return {"retried": 0, "recovered": 0, "canceled": 0, "skipped": "stripe"}
    max_attempts = getattr(settings, "BILLING_DUNNING_MAX_ATTEMPTS", 3)
    canceled = retried = recovered = 0
    for subscription in Subscription.objects.filter(status=SubscriptionStatus.PAST_DUE):
        final_cancel = False
        notify_invoice = None
        try:
            with transaction.atomic():
                # Lock and re-check: a manual payment may have cleared the debt
                # between the queue read and now (including the cancel path).
                sub = locked(Subscription.objects.filter(pk=subscription.pk)).get()
                if sub.status != SubscriptionStatus.PAST_DUE:
                    continue
                if sub.dunning_attempts >= max_attempts:
                    cancel_subscription(sub)
                    canceled += 1
                    final_cancel = True
                else:
                    invoice = (
                        sub.invoices.exclude(status=InvoiceStatus.PAID)
                        .order_by("-created_at")
                        .first()
                    )
                    if invoice is None:
                        continue
                    paid = _attempt_payment(sub, invoice, now=now)
                    if paid:
                        recovered += 1
                    else:
                        retried += 1
                        notify_invoice = invoice
        except Exception:  # noqa: BLE001
            logger.exception("Dunning retry failed for subscription %s", subscription.pk)
            continue
        if final_cancel:
            _send_dunning_email(sub, None, final=True)
        elif notify_invoice is not None:
            sub.refresh_from_db()
            _send_dunning_email(sub, notify_invoice)
    return {"retried": retried, "recovered": recovered, "canceled": canceled}


def _org_owner_email(organization):
    membership = (
        Membership.objects.filter(
            organization=organization, capability_tier=CapabilityTier.OWNER, is_active=True
        )
        .select_related("user")
        .first()
    )
    if membership and membership.user.email:
        return membership.user.email
    org_owner = (
        OrganizationMembership.objects.filter(
            organization=organization,
            capability_tier__gte=CapabilityTier.OWNER,
            is_active=True,
        )
        .select_related("user")
        .first()
    )
    if org_owner and org_owner.user.email:
        return org_owner.user.email
    return None


def _send_dunning_email(subscription, invoice, *, final=False) -> None:
    email = _org_owner_email(subscription.organization)
    if not email:
        return
    if final:
        subject = "Your Shift OS subscription has been canceled"
        body = (
            "We were unable to collect payment after several attempts, so your "
            "subscription has been canceled. You can update your card and "
            "resubscribe any time from the billing page."
        )
    else:
        amount = invoice.amount_display if invoice else ""
        subject = f"Payment failed — action needed (attempt {subscription.dunning_attempts})"
        body = (
            f"We couldn't collect {amount} for your Shift OS subscription. "
            "Please update your card on the billing page to avoid interruption."
        )
    _send_email(
        EmailMessage(subject=subject, body=body, from_email=settings.DEFAULT_FROM_EMAIL, to=[email])
    )
    AuditEvent.record(
        subscription.organization, AuditVerb.DUNNING_NOTICE, actor=None, meta={"final": final}
    )


def _normalize_subscription_status(raw: str | None) -> str | None:
    """Map gateway statuses onto SubscriptionStatus values only."""
    if not raw:
        return None
    allowed = {c.value for c in SubscriptionStatus}
    if raw in allowed:
        return raw
    return {
        "unpaid": SubscriptionStatus.PAST_DUE,
        "incomplete": SubscriptionStatus.PAST_DUE,
        "incomplete_expired": SubscriptionStatus.CANCELED,
        "paused": SubscriptionStatus.PAST_DUE,
    }.get(raw, SubscriptionStatus.PAST_DUE)


def apply_billing_event(event) -> BillingEvent:
    """Record and apply a gateway webhook event, idempotent on the event id.

    Never matches gateway_subscription_id to the Stripe *event* id. Resolves
    the tenant via organization_id, then subscription id, then customer id.
    Status-changing events without a resolvable subscription stay unprocessed.
    """
    from django.db import IntegrityError

    from .billing import BillingError

    event_id = (getattr(event, "event_id", None) or "").strip()
    if not event_id:
        raise BillingError("Webhook event id is required.")

    existing = BillingEvent.objects.filter(gateway_event_id=event_id).first()
    if existing and existing.processed:
        return existing

    new_status = _normalize_subscription_status(event.new_status)

    try:
        with transaction.atomic():
            subscription = None
            # Prefer gateway subscription id so bad metadata cannot retarget another org.
            if getattr(event, "gateway_subscription_id", None):
                subscription = locked(
                    Subscription.objects.filter(gateway_subscription_id=event.gateway_subscription_id)
                ).first()
            if subscription is None and event.organization_id:
                subscription = (
                    locked(Subscription.objects.filter(organization_id=event.organization_id)).first()
                )
            if subscription is None and getattr(event, "gateway_customer_id", None):
                subscription = locked(
                    Subscription.objects.filter(gateway_customer_id=event.gateway_customer_id)
                ).first()

            record = existing or BillingEvent(gateway_event_id=event_id)
            record.organization = subscription.organization if subscription else record.organization
            record.event_type = event.type
            record.payload = {
                "status": new_status,
                "gateway_subscription_id": getattr(event, "gateway_subscription_id", None),
                "gateway_customer_id": getattr(event, "gateway_customer_id", None),
            }
            applied = False
            if subscription and new_status:
                # invoice.paid must not resurrect a canceled tenant.
                if (
                    event.type == "invoice.paid"
                    and subscription.status == SubscriptionStatus.CANCELED
                ):
                    new_status = None
                elif (
                    event.type == "invoice.paid"
                    and subscription.status
                    not in (SubscriptionStatus.PAST_DUE, SubscriptionStatus.TRIALING, SubscriptionStatus.ACTIVE)
                ):
                    new_status = None
            if subscription and new_status:
                subscription.status = new_status
                if new_status == SubscriptionStatus.CANCELED:
                    subscription.canceled_at = timezone.now()
                elif new_status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING):
                    subscription.canceled_at = None
                if event.current_period_end:
                    subscription.current_period_end = event.current_period_end
                trial_end = getattr(event, "trial_ends_at", None)
                if trial_end is not None:
                    subscription.trial_ends_at = trial_end
                elif new_status == SubscriptionStatus.TRIALING and not subscription.trial_ends_at:
                    if event.current_period_end:
                        subscription.trial_ends_at = event.current_period_end
                if getattr(event, "gateway_subscription_id", None):
                    subscription.gateway_subscription_id = event.gateway_subscription_id
                subscription.save()
                applied = True
            if applied or not new_status:
                record.processed = True
            else:
                record.processed = False
            record.save()
            return record
    except IntegrityError:
        # Concurrent duplicate delivery of the same gateway_event_id.
        existing = BillingEvent.objects.filter(gateway_event_id=event_id).first()
        if existing:
            return existing
        raise


def signup_restaurant(
    *,
    email: str,
    password: str,
    restaurant_name: str,
    timezone_name: str,
    owner_name: str = "",
    industry_pack: str = "default",
):
    """Stand up a new independent restaurant: user, org, location, owner, trial.

    The whole thing is one transaction so a half-created tenant is impossible.
    Starter content is seeded so the owner lands on a working dashboard.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    with transaction.atomic():
        if User.objects.filter(username=email).exists():
            raise DomainError("An account with that email already exists.")
        owner = User.objects.create_user(username=email, email=email, password=password)
        if owner_name:
            owner.first_name = owner_name[:150]
            owner.save(update_fields=["first_name"])
        org = Organization.objects.create(name=_unique_org_name(restaurant_name))
        location = Location.objects.create(
            organization=org, name=restaurant_name[:200], timezone=timezone_name
        )
        Membership.objects.create(
            organization=org, user=owner, location=location,
            capability_tier=CapabilityTier.OWNER, title="Owner",
        )
        AuditEvent.record(org, AuditVerb.SIGNUP_COMPLETED, actor=owner)
        bootstrap_starter_content(location, owner, industry_pack=industry_pack)
    # The tenant is committed above; provisioning the trial talks to the billing
    # gateway (a network call on the real provider) and must not roll back signup.
    # On a gateway outage we still create a local Subscription that fails closed
    # (trialing with no end date => is_blocking), so self-serve orgs are never
    # permanently ungated. The owner lands on the paywall /billing/ to recover.
    try:
        start_subscription_trial(org, email=email, actor=owner)
    except BillingError:
        logger.exception("Trial provisioning failed for new org %s; seeding blocked sub", org.pk)
        Subscription.objects.update_or_create(
            organization=org,
            defaults={
                "plan": "pro",
                "status": SubscriptionStatus.TRIALING,
                "trial_ends_at": None,
                "current_period_end": None,
            },
        )
    return owner, org, location


def _unique_org_name(base: str) -> str:
    """Organization.name is globally unique; disambiguate collisions at signup."""
    name = base[:200] or "New restaurant"
    if not Organization.objects.filter(name=name).exists():
        return name
    for suffix in range(2, 1000):
        candidate = f"{name} ({suffix})"[:200]
        if not Organization.objects.filter(name=candidate).exists():
            return candidate
    return f"{name} {secrets.token_hex(3)}"[:200]


def bootstrap_starter_content(location, owner, *, industry_pack: str = "default"):
    """Seed a pack-based opening/closing checklist and today's shift."""
    from datetime import time

    from .business_time import business_date_for
    from .industry_packs import resolve_pack
    from .models import ChecklistTemplate, ShiftTemplate

    pack = resolve_pack(industry_pack)
    org = location.organization
    template = ShiftTemplate.objects.create(
        organization=org,
        location=location,
        name=pack["shift_name"],
        kind=ShiftKind.SERVICE,
        starts_at_local=time(16, 0),
        ends_at_local=time(23, 0),
    )
    checklists = {}
    for phase in (TaskPhase.OPENING, TaskPhase.CLOSING):
        checklists[phase] = ChecklistTemplate.objects.create(
            organization=org,
            location=location,
            shift_template=template,
            name=phase.label if hasattr(phase, "label") else str(phase).title(),
            phase=phase,
        )
    for phase, title, offset, evidence, blocks in pack["items"]:
        item = TemplateItem.objects.create(
            organization=org,
            checklist=checklists[phase],
            title=title,
            due_offset_minutes=offset,
            evidence_kinds=evidence,
            blocks_phase_exit=blocks,
            sort_order=offset,
        )
        item.stations.set([])

    now = timezone.now()
    business_date = business_date_for(now, location)
    start, end = template.window_for(business_date)
    shift = Shift.objects.create(
        organization=org, location=location, template=template,
        template_version=template.version, business_date=business_date,
        kind=ShiftKind.SERVICE, utc_start=start, utc_end=end, manager=owner,
    )
    materialize_shift_tasks(shift)
    return shift


# --- Team onboarding: invitations & guided setup ----------------------------


def invite_teammate(*, location, email: str, tier, actor) -> Invitation:
    """Invite someone to a location's team by email. Manager+ only.

    A still-pending invite to the same email is refreshed in place (new token,
    new expiry) rather than duplicated, and inviting an existing active member is
    refused. Owners cannot be minted by invitation."""
    require_tier(actor, location, CapabilityTier.MANAGER)
    email = (email or "").strip().lower()
    if not email:
        raise DomainError("An email address is required.")
    if int(tier) >= CapabilityTier.OWNER:
        raise DomainError("You cannot invite an owner.")
    if Membership.objects.filter(
        location=location, user__email__iexact=email, is_active=True
    ).exists():
        raise DomainError("That person is already on the team.")

    expires = timezone.now() + timedelta(days=getattr(settings, "INVITE_TTL_DAYS", 14))
    prefix, secret, digest = Invitation.mint_secret()
    raw = Invitation.raw_token(prefix, secret)
    invitation = Invitation.objects.filter(
        location=location, email=email, accepted_at__isnull=True, revoked_at__isnull=True
    ).first()
    if invitation is not None:
        invitation.capability_tier = tier
        invitation.token_prefix = prefix
        invitation.token_hash = digest
        invitation.expires_at = expires
        invitation.invited_by = actor
        invitation.save(
            update_fields=[
                "capability_tier",
                "token_prefix",
                "token_hash",
                "expires_at",
                "invited_by",
                "updated_at",
            ]
        )
    else:
        invitation = Invitation.objects.create(
            organization=location.organization,
            location=location,
            email=email,
            capability_tier=tier,
            token_prefix=prefix,
            token_hash=digest,
            invited_by=actor,
            expires_at=expires,
        )
    invitation.raw_token = raw  # plaintext only for the outbound email / caller
    _send_invitation_email(invitation)
    AuditEvent.record(
        invitation, AuditVerb.INVITE_SENT, actor=actor,
        meta={"email": email, "tier": int(tier)},
    )
    return invitation


def _send_invitation_email(invitation: Invitation) -> None:
    from django.urls import reverse
    from urllib.parse import urlencode

    raw = getattr(invitation, "raw_token", None)
    if not raw:
        raise DomainError("Invitation secret is only available at mint time.")
    prefix, _sep, secret = raw.partition(".")
    base = getattr(settings, "PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
    # Path carries only the opaque prefix; secret travels as a query param for
    # the one-time form populate (POST submits it in the body, not the path).
    link = (
        base
        + reverse("accept_invite", args=[prefix])
        + "?"
        + urlencode({"k": secret})
    )
    inviter = invitation.invited_by.get_username() if invitation.invited_by else "A manager"
    subject = f"You're invited to {invitation.location.name} on Shift OS"
    body = (
        f"{inviter} invited you to join {invitation.location.name} as "
        f"{invitation.get_capability_tier_display()}.\n\n"
        f"Accept your invitation:\n{link}\n\n"
        f"This link expires {invitation.expires_at:%b %d, %Y}."
    )
    # An invitee is actively waiting on this, so deliver it through the retried
    # task (broker-resilient via enqueue_on_commit) rather than a best-effort
    # inline send.
    from .tasks import deliver_email

    enqueue_on_commit(deliver_email, subject, body, [invitation.email])


def accept_invitation(*, token: str, password: str = "", name: str = ""):
    """Claim a pending invitation, creating the user if they are new.

    Atomic and single-use: a brand-new user (no account for the invited email)
    must set a password; an existing user is simply granted the membership. The
    membership create is idempotent against the unique (user, location) rule."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    with transaction.atomic():
        invitation = Invitation.lookup_raw(token)
        if invitation is None:
            raise DomainError("This invitation is no longer valid.")
        invitation = locked(
            Invitation.objects.select_related("location", "organization").filter(pk=invitation.pk)
        ).first()
        if invitation is None or not invitation.is_pending:
            raise DomainError("This invitation is no longer valid.")
        user = (
            User.objects.filter(email__iexact=invitation.email).first()
            or User.objects.filter(username=invitation.email).first()
        )
        if user is None:
            if not password:
                raise DomainError("Choose a password to accept the invitation.")
            user = User(username=invitation.email, email=invitation.email)
            if name:
                user.first_name = name[:150]
            user.set_password(password)
            user.save()
        membership, _created = Membership.objects.get_or_create(
            organization=invitation.organization,
            user=user,
            location=invitation.location,
            defaults={"capability_tier": invitation.capability_tier, "is_active": True},
        )
        # Re-inviting an offboarded member must restore access and apply the
        # invited tier; get_or_create alone left is_active=False rows dead.
        updates = []
        if not membership.is_active:
            membership.is_active = True
            updates.append("is_active")
        if membership.capability_tier != invitation.capability_tier:
            membership.capability_tier = invitation.capability_tier
            updates.append("capability_tier")
        if updates:
            membership.save(update_fields=[*updates, "updated_at"])
        invitation.accepted_at = timezone.now()
        invitation.save(update_fields=["accepted_at", "updated_at"])
        AuditEvent.record(invitation, AuditVerb.INVITE_ACCEPTED, actor=user)
    sub = Subscription.objects.filter(organization=invitation.organization).first()
    if sub is not None:
        sync_subscription_seats(sub)
    return user


def revoke_invitation(invitation: Invitation, *, actor) -> Invitation:
    require_tier(actor, invitation.location, CapabilityTier.MANAGER)
    if invitation.is_accepted:
        raise DomainError("That invitation was already accepted.")
    invitation.revoked_at = timezone.now()
    invitation.save(update_fields=["revoked_at", "updated_at"])
    AuditEvent.record(invitation, AuditVerb.INVITE_REVOKED, actor=actor)
    return invitation


def setup_progress(location) -> dict:
    """Guided-setup checklist state for a restaurant, computed from live data so
    a step ticks off the moment the underlying thing exists -- no separate flag
    to fall out of sync."""
    from .models import CertificationType, ServiceStandard

    org = location.organization
    subscription = Subscription.objects.filter(organization=org).first()
    steps = [
        {
            "key": "checklist",
            "label": "Review your opening & closing checklist",
            "done": TemplateItem.objects.filter(checklist__location=location).exists(),
        },
        {
            "key": "team",
            "label": "Invite your team",
            "done": Membership.objects.filter(location=location, is_active=True).count() > 1,
        },
        {
            "key": "certs",
            "label": "Track a staff certification",
            "done": CertificationType.objects.filter(organization=org, is_active=True).exists(),
        },
        {
            "key": "standards",
            "label": "Define a service standard",
            "done": ServiceStandard.objects.filter(location=location).exists(),
        },
        {
            "key": "billing",
            "label": "Add a payment method",
            "done": bool(subscription and subscription.has_payment_method),
        },
    ]
    done = sum(1 for step in steps if step["done"])
    return {
        "steps": steps,
        "done": done,
        "total": len(steps),
        "percent": round(100 * done / len(steps)),
        "complete": done == len(steps),
    }


# --- Training & certifications ----------------------------------------------


def add_training_resource(
    *, organization, actor, title: str, kind: str, url: str = "", file=None, body: str = "",
    template_item_ids=None,
) -> TrainingResource:
    """Attach an SOP / video / link / document, org-scoped, to checklist items."""
    require_org_tier(actor, organization, CapabilityTier.MANAGER)
    resource = TrainingResource(
        organization=organization,
        title=title,
        kind=kind,
        url=url,
        file=file,
        body=body,
        created_by=actor,
    )
    resource.full_clean(exclude=["created_by"])
    resource.save()
    if template_item_ids:
        items = TemplateItem.objects.filter(
            id__in=template_item_ids, organization=organization
        )
        resource.template_items.set(items)
    AuditEvent.record(resource, AuditVerb.RESOURCE_ADDED, actor=actor, meta={"kind": kind})
    return resource


def record_certification(
    *, organization, actor, user, certification_type, issued_at, reference: str = "",
    file=None, expires_at=None,
) -> Certification:
    """Record a credential a person holds; expiry defaults from the type."""
    require_org_tier(actor, organization, CapabilityTier.MANAGER)
    if certification_type.organization_id != organization.id:
        raise DomainError("Certification type belongs to a different organization.")
    if expires_at is None and certification_type.validity_days:
        expires_at = issued_at + timedelta(days=certification_type.validity_days)
    cert = Certification.objects.create(
        organization=organization,
        user=user,
        certification_type=certification_type,
        issued_at=issued_at,
        expires_at=expires_at,
        reference=reference,
        file=file,
        verified_by=actor,
    )
    AuditEvent.record(
        cert, AuditVerb.CERT_RECORDED, actor=actor,
        meta={"type": certification_type.name, "expires_at": str(expires_at) if expires_at else None},
    )
    return cert


def revoke_certification(cert: Certification, *, actor=None) -> Certification:
    require_org_tier(actor, cert.organization, CapabilityTier.MANAGER)
    if cert.revoked_at is not None:
        raise DomainError("This certification is already revoked.")
    cert.revoked_at = timezone.now()
    cert.save(update_fields=["revoked_at", "updated_at"])
    AuditEvent.record(cert, AuditVerb.CERT_REVOKED, actor=actor)
    return cert


def sweep_certification_expiry(now=None, warn_days: int = 30) -> int:
    """Warn holders and their managers about credentials nearing expiry.

    Idempotent per cert via expiry_warned_at; a superseded cert (a newer one of
    the same type exists) is marked warned without notifying, so a renewal does
    not trigger a needless alert on the old card.
    """
    now = now or timezone.now()
    today = timezone.localdate()
    window_end = today + timedelta(days=warn_days)
    warned = 0
    candidates = (
        Certification.objects.filter(
            revoked_at__isnull=True,
            expires_at__isnull=False,
            expires_at__gte=today,
            expires_at__lte=window_end,
            expiry_warned_at__isnull=True,
        )
        .select_related("user", "certification_type", "organization")
    )
    for cert in candidates:
        superseded = Certification.objects.filter(
            user=cert.user,
            certification_type=cert.certification_type,
            revoked_at__isnull=True,
            issued_at__gt=cert.issued_at,
        ).exists()
        if not superseded:
            locations = Location.objects.filter(
                memberships__user=cert.user,
                memberships__is_active=True,
                organization=cert.organization,
                is_active=True,
            ).distinct()
            for location in locations:
                notify_managers(
                    location, NotificationVerb.CERT_EXPIRING, None, cert,
                    f"{cert.user} — {cert.certification_type} expires {cert.expires_at}",
                )
            if locations:
                notify_user(
                    locations[0], cert.user, NotificationVerb.CERT_EXPIRING, None, cert,
                    f"Your {cert.certification_type} expires {cert.expires_at}",
                )
            AuditEvent.record(cert, AuditVerb.CERT_EXPIRY_WARNED, actor=None)
            warned += 1
        cert.expiry_warned_at = now
        cert.save(update_fields=["expiry_warned_at", "updated_at"])
    return warned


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
    temp_cutoff = now - timedelta(days=policy.temperature_log_days)
    # Separate cutoffs so a shorter temperature window is actually honored.
    non_temp_qs = EvidenceArtifact.objects.filter(
        received_at__lt=evidence_cutoff
    ).exclude(kind=EvidenceKind.TEMPERATURE)
    temp_qs = EvidenceArtifact.objects.filter(
        kind=EvidenceKind.TEMPERATURE, received_at__lt=temp_cutoff
    )
    if policy.location_id:
        non_temp_qs = non_temp_qs.filter(location_id=policy.location_id)
        temp_qs = temp_qs.filter(location_id=policy.location_id)
    else:
        non_temp_qs = non_temp_qs.filter(organization_id=policy.organization_id)
        temp_qs = temp_qs.filter(organization_id=policy.organization_id)
    evidence_ids = list(non_temp_qs.values_list("pk", flat=True)) + list(
        temp_qs.values_list("pk", flat=True)
    )
    evidence_qs = EvidenceArtifact.objects.filter(pk__in=evidence_ids)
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


# --- Operability: tenant data export & erasure (GDPR/CCPA) ------------------


def export_tenant(organization) -> dict:
    """A portable snapshot of everything Shift OS holds for one organization.

    Read-only and JSON-serialisable at the boundary (the caller renders dates
    with a Django-aware encoder). This is the data-portability half of
    GDPR/CCPA: hand the operator their records without a raw database dump."""
    from .models import (
        ApiToken,
        Certification,
        CorrectiveAction,
        EightySixItem,
        EvidenceArtifact,
        GuestRecoveryAction,
        HandoffPacket,
        Incident,
        IntegrationConnection,
        Invitation,
        Invoice,
        ManagerLogEntry,
        Membership,
        Notification,
        NotificationPreference,
        OfflineReplayConflict,
        OrganizationMembership,
        Payment,
        PushSubscription,
        RegionMembership,
        RosterAssignment,
        Shift,
        Subscription,
        SupportAction,
        TaskInstance,
    )

    org = organization
    audit_cap = 50000

    def rows(model, *fields):
        return list(model.objects.filter(organization=org).values(*fields))

    audit_total = AuditEvent.objects.filter(organization=org).count()
    member_ids = set(
        Membership.objects.filter(organization=org).values_list("user_id", flat=True)
    ) | set(
        OrganizationMembership.objects.filter(organization=org).values_list(
            "user_id", flat=True
        )
    ) | set(
        RegionMembership.objects.filter(region__organization=org).values_list(
            "user_id", flat=True
        )
    )

    return {
        "audit_events_truncated": audit_total > audit_cap,
        "audit_events_total": audit_total,
        "exported_at": timezone.now().isoformat(),
        "organization": {
            "id": org.id,
            "name": org.name,
            "created_at": org.created_at.isoformat(),
        },
        "locations": rows(Location, "id", "name", "timezone", "is_active"),
        "team": list(
            Membership.objects.filter(organization=org).values(
                "user__username", "user__email", "location__name",
                "capability_tier", "is_active",
            )
        ),
        "organization_memberships": list(
            OrganizationMembership.objects.filter(organization=org).values(
                "user__username", "user__email", "capability_tier", "is_active"
            )
        ),
        "region_memberships": list(
            RegionMembership.objects.filter(region__organization=org).values(
                "user__username",
                "user__email",
                "region__name",
                "capability_tier",
                "is_active",
            )
        ),
        "invitations": rows(
            Invitation, "email", "capability_tier", "expires_at", "accepted_at", "revoked_at"
        ),
        "shifts": rows(Shift, "id", "business_date", "kind", "state"),
        "tasks": list(
            TaskInstance.objects.filter(organization=org).values(
                "title", "phase", "state", "was_late"
            )
        ),
        "incidents": rows(Incident, "id", "category", "severity", "summary", "state"),
        "corrective_actions": rows(
            CorrectiveAction, "id", "title", "state", "severity", "due_at"
        ),
        "manager_log": rows(ManagerLogEntry, "id", "category", "severity", "body", "state"),
        "eighty_six": rows(EightySixItem, "id", "item_name", "state", "reason", "notes"),
        "guest_recovery": rows(
            GuestRecoveryAction, "id", "action_type", "notes", "comp_or_void_reference"
        ),
        "evidence": list(
            EvidenceArtifact.objects.filter(organization=org).values(
                "id",
                "kind",
                "status",
                "content_type",
                "byte_size",
                "text_value",
                "numeric_value",
                "captured_at",
                "received_at",
                "task_id",
                "log_entry_id",
                "file",
            )
        ),
        "handoffs": list(
            HandoffPacket.objects.filter(organization=org).values(
                "id", "shift_id", "frozen_at", "ai_summary", "ai_summary_generated_at"
            )
        ),
        "notifications": list(
            Notification.objects.filter(organization=org).values(
                "recipient__username", "verb", "message", "read_at", "created_at"
            )
        ),
        "api_tokens": list(
            ApiToken.objects.filter(organization=org).values(
                "name", "prefix", "expires_at", "revoked_at", "last_used_at", "location__name"
            )
        ),
        "integrations": list(
            IntegrationConnection.objects.filter(organization=org).values(
                "provider", "status", "config", "last_synced_at", "location__name"
            )
        ),
        "roster_assignments": list(
            RosterAssignment.objects.filter(organization=org).values(
                "location__name",
                "provider",
                "external_id",
                "employee_name",
                "employee_email",
                "role",
                "starts_at",
                "ends_at",
                "synced_at",
            )
        ),
        "notification_preferences": list(
            NotificationPreference.objects.filter(user_id__in=member_ids).values(
                "user__username",
                "user__email",
                "email_immediate",
                "daily_digest",
                "sms_immediate",
                "push_immediate",
                "phone_number",
            )
        ),
        "push_subscriptions": list(
            PushSubscription.objects.filter(user_id__in=member_ids).values(
                "user__username",
                "endpoint",
                "user_agent",
                "created_at",
            )
        ),
        "offline_conflicts": rows(
            OfflineReplayConflict, "id", "kind", "idempotency_key", "created_at"
        ),
        "support_actions": rows(SupportAction, "id", "action", "reason", "created_at"),
        "subscription": list(
            Subscription.objects.filter(organization=org).values(
                "plan", "status", "trial_ends_at", "current_period_end", "canceled_at"
            )
        ),
        "invoices": list(
            Invoice.objects.filter(organization=org).values(
                "plan_code",
                "period_start",
                "period_end",
                "seats",
                "amount_cents",
                "status",
                "paid_at",
            )
        ),
        "payments": list(
            Payment.objects.filter(invoice__organization=org).values(
                "invoice_id",
                "amount_cents",
                "succeeded",
                "card_brand",
                "card_last4",
                "failure_reason",
                "created_at",
            )
        ),
        "billing_events": list(
            BillingEvent.objects.filter(organization=org).values(
                "gateway_event_id", "event_type", "processed", "created_at"
            )
        ),
        "certifications": list(
            Certification.objects.filter(organization=org).values(
                "user__username", "certification_type__name",
                "issued_at", "expires_at", "revoked_at",
            )
        ),
        "audit_events": list(
            AuditEvent.objects.filter(organization=org).values(
                "created_at", "verb", "target_type", "target_id", "actor__username"
            )[:audit_cap]
        ),
    }


def request_tenant_erasure(organization, *, actor, reason: str = "") -> dict:
    """Record an owner-initiated erasure request (GDPR/CCPA).

    Hard delete remains an operator CLI (``delete_tenant``); this creates an
    auditable support ticket and emails the configured ops address.
    """
    from .models import SupportAction

    if not (reason or "").strip():
        reason = "Owner requested permanent erasure of organization data."
    location = Location.objects.filter(organization=organization).order_by("id").first()
    action = SupportAction.objects.create(
        organization=organization,
        location=location,
        actor=actor,
        action="tenant_erasure_requested",
        reason=reason.strip(),
        metadata={"organization_id": organization.pk, "organization_name": organization.name},
    )
    AuditEvent.record(
        action,
        AuditVerb.SUPPORT_ACTION,
        actor=actor,
        meta={"action": "tenant_erasure_requested", "support_action_id": action.pk},
    )
    ops = (
        getattr(settings, "OPS_ALERT_EMAIL", "")
        or getattr(settings, "DEFAULT_FROM_EMAIL", "")
        or ""
    )
    if ops:
        from django.core.mail import send_mail

        sent = send_mail(
            subject=f"[Shift OS] Erasure request for {organization.name}",
            message=(
                f"Organization #{organization.pk} ({organization.name}) requested "
                f"permanent erasure.\nRequested by: {getattr(actor, 'email', '') or actor}\n"
                f"Reason: {reason.strip()}\n\n"
                f"Run: python manage.py delete_tenant {organization.pk} --reason '…'"
            ),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", ops) or ops,
            recipient_list=[ops],
            fail_silently=False,
        )
        if not sent:
            logger.error(
                "Erasure request mail failed for org %s (support_action=%s)",
                organization.pk,
                action.pk,
            )
    else:
        logger.warning(
            "OPS_ALERT_EMAIL unset; erasure request %s for org %s was not emailed.",
            action.pk,
            organization.pk,
        )
    return {"support_action_id": action.pk, "organization_id": organization.pk}


def delete_tenant(
    organization,
    *,
    actor=None,
    reason: str = "",
    purge_orphan_users: bool = True,
    skip_gateway: bool = False,
) -> dict:
    """Hard-delete an organization and all of its data (GDPR/CCPA offboarding).

    Order is load-bearing:

    1. File blobs are purged explicitly -- a ``FileField`` never removes the
       underlying file when its row is deleted.
    2. Template imports/rollouts are deleted first: they PROTECT their library
       version, so the org cascade would otherwise raise ``ProtectedError``.
    3. Audit events are purged via the sanctioned append-only escape hatch (they
       PROTECT the org and its locations).
    4. Deleting the ``Organization`` cascades every remaining tenant-scoped row.
    5. Users left with no membership anywhere are removed (their only tie was
       this tenant); staff and superusers are never touched.

    Requires a reason and returns a manifest of what was erased.
    """
    from django.contrib.auth import get_user_model

    from .models import Certification, TemplateImport, TemplateRollout, TrainingResource

    if not (reason or "").strip():
        raise DomainError("Tenant deletion requires a reason.")

    manifest = {"organization": organization.name, "reason": reason}
    member_user_ids = set(
        Membership.objects.filter(organization=organization).values_list("user_id", flat=True)
    )
    member_user_ids.update(
        OrganizationMembership.objects.filter(organization=organization).values_list(
            "user_id", flat=True
        )
    )
    member_user_ids.update(
        RegionMembership.objects.filter(region__organization=organization).values_list(
            "user_id", flat=True
        )
    )
    member_user_ids = list(member_user_ids)

    # Cancel Stripe before hard-delete so the provider stops invoicing.
    sub = Subscription.objects.filter(organization=organization).first()
    if sub is not None and sub.gateway_subscription_id and not skip_gateway:
        try:
            get_gateway().cancel(subscription_id=sub.gateway_subscription_id)
            manifest["gateway_canceled"] = sub.gateway_subscription_id
        except BillingError:
            logger.exception(
                "Gateway cancel failed during delete_tenant for org %s", organization.pk
            )
            raise DomainError(
                "Could not cancel the payment-provider subscription. "
                "Resolve billing first, or pass --skip-gateway."
            ) from None
    elif skip_gateway and sub is not None and sub.gateway_subscription_id:
        manifest["gateway_skipped"] = sub.gateway_subscription_id

    with transaction.atomic():
        manifest["evidence_files"] = _purge_files(
            EvidenceArtifact.objects.filter(organization=organization), "file"
        )
        manifest["cert_files"] = _purge_files(
            Certification.objects.filter(organization=organization), "file"
        )
        manifest["training_files"] = _purge_files(
            TrainingResource.objects.filter(organization=organization), "file"
        )
        manifest["export_files"] = _purge_files(
            ExportRun.objects.filter(organization=organization), "artifact"
        )
        TemplateImport.objects.filter(organization=organization).delete()
        TemplateRollout.objects.filter(organization=organization).delete()
        # BillingEvent.organization is SET_NULL, so the org cascade would leave
        # these rows behind with a null org -- billing residue after an erasure
        # request. Delete them explicitly.
        manifest["billing_events"] = BillingEvent.objects.filter(
            organization=organization
        ).delete()[0]
        manifest["audit_events"] = AuditEvent.objects.purge_for_organization(organization)[0]
        deleted, _by_model = organization.delete()
        manifest["rows_deleted"] = deleted

        manifest["users_deleted"] = 0
        manifest["sessions_deleted"] = 0
        if purge_orphan_users and member_user_ids:
            User = get_user_model()
            orphans = User.objects.filter(
                id__in=member_user_ids, is_staff=False, is_superuser=False
            ).filter(
                memberships__isnull=True,
                region_memberships__isnull=True,
                organization_memberships__isnull=True,
            )
            orphan_ids = list(orphans.values_list("id", flat=True))
            manifest["users_deleted"] = orphans.count()
            orphans.delete()
            if orphan_ids:
                from django.contrib.sessions.models import Session

                deleted_sessions = 0
                for session in Session.objects.iterator():
                    try:
                        uid = session.get_decoded().get("_auth_user_id")
                    except Exception:  # noqa: BLE001 - corrupt session payloads
                        continue
                    if uid is not None and int(uid) in orphan_ids:
                        session.delete()
                        deleted_sessions += 1
                manifest["sessions_deleted"] = deleted_sessions

    logger.info("Tenant erased: %s", manifest)
    return manifest

# --- Labor integrations & market-ready surfaces -----------------------------


def upsert_integration(
    *,
    location,
    actor,
    provider: str,
    config: dict | None = None,
    secrets: dict | None = None,
    status: str | None = None,
):
    """Create or update an IntegrationConnection for a location."""
    from django.core.exceptions import ValidationError

    from .enums import IntegrationStatus
    from .labor import LABOR_PROVIDERS, PROVIDER_LABELS

    require_tier(actor, location, CapabilityTier.MANAGER)
    provider = (provider or "").strip().lower()
    allowed = set(LABOR_PROVIDERS) | {"webhook", "pos", "fake"}
    if provider not in allowed:
        raise DomainError(f"Unknown integration provider: {provider!r}")
    if config is not None:
        # Drop tenant-controlled egress overrides (HotSchedules api_base SSRF).
        config = {k: v for k, v in dict(config).items() if k != "api_base"}
    with transaction.atomic():
        conn = (
            IntegrationConnection.objects.select_for_update()
            .filter(location=location, provider=provider)
            .first()
        )
        if conn is None:
            conn = IntegrationConnection(
                location=location,
                organization=location.organization,
                provider=provider,
                status=status or IntegrationStatus.CONFIGURED,
                config=config or {},
            )
        if config is not None:
            conn.config = config
        elif isinstance(conn.config, dict) and "api_base" in conn.config:
            conn.config = {k: v for k, v in conn.config.items() if k != "api_base"}
        if secrets is not None:
            conn.set_secrets(secrets)
        if status is not None:
            conn.status = status
        elif secrets or config:
            conn.status = IntegrationStatus.CONNECTED
        conn.last_error = ""
        try:
            conn.full_clean()
        except ValidationError as exc:
            raise DomainError("; ".join(exc.messages)) from exc
        conn.save()
    DomainEvent.record(
        conn,
        "IntegrationUpserted",
        actor=actor,
        payload={"provider": provider, "label": PROVIDER_LABELS.get(provider, provider)},
    )
    return conn


def disconnect_integration(*, location, actor, connection) -> str:
    """Remove an integration and clear synced roster rows for that provider."""
    from .models import RosterAssignment

    require_tier(actor, location, CapabilityTier.MANAGER)
    if connection.location_id != location.id:
        raise DomainError("Integration does not belong to this location.")
    provider = connection.provider
    with transaction.atomic():
        RosterAssignment.objects.filter(location=location, provider=provider).delete()
        connection.delete()
    DomainEvent.record(
        location,
        "IntegrationDisconnected",
        actor=actor,
        payload={"provider": provider},
    )
    return provider


def sync_labor_roster(*, location, actor, provider: str, window_hours: int = 18) -> dict:
    """Pull on-duty slots from a labor provider into RosterAssignment rows."""
    from .enums import IntegrationStatus
    from .labor import LABOR_PROVIDERS, LaborError, get_labor_gateway
    from .models import RosterAssignment

    require_tier(actor, location, CapabilityTier.MANAGER)
    provider = (provider or "").strip().lower()
    if provider not in set(LABOR_PROVIDERS) | {"fake"}:
        raise DomainError(f"Unsupported labor provider: {provider!r}")

    conn = IntegrationConnection.objects.filter(location=location, provider=provider).first()
    if conn is None and provider == "fake":
        conn = upsert_integration(
            location=location, actor=actor, provider="fake", config={"demo": True}
        )
    if conn is None:
        raise DomainError(f"Connect {provider} under Integrations before syncing.")

    now = timezone.now()
    window_start = now - timedelta(hours=1)
    window_end = now + timedelta(hours=max(1, min(window_hours, 48)))
    gateway = get_labor_gateway("fake" if provider == "fake" else provider)
    try:
        slots = gateway.fetch_on_duty(
            location=location,
            secrets=conn.secrets(),
            config=conn.config or {},
            window_start=window_start,
            window_end=window_end,
        )
    except LaborError as exc:
        conn.status = IntegrationStatus.ERROR
        conn.last_error = str(exc)[:2000]
        conn.save(update_fields=["status", "last_error", "updated_at"])
        raise DomainError(str(exc)) from exc

    created = updated = 0
    with transaction.atomic():
        seen = []
        for slot in slots:
            obj, was_created = RosterAssignment.objects.update_or_create(
                location=location,
                provider=provider,
                external_id=slot.external_id,
                defaults={
                    "organization": location.organization,
                    "employee_name": slot.employee_name[:160],
                    "employee_email": (slot.employee_email or "")[:254],
                    "role": (slot.role or "")[:120],
                    "starts_at": slot.starts_at,
                    "ends_at": slot.ends_at,
                    "raw": slot.raw,
                    "synced_at": now,
                },
            )
            seen.append(obj.pk)
            created += int(was_created)
            updated += int(not was_created)
        RosterAssignment.objects.filter(location=location, provider=provider).exclude(
            pk__in=seen
        ).filter(ends_at__lt=window_start).delete()
        conn.status = IntegrationStatus.CONNECTED
        conn.last_error = ""
        conn.last_synced_at = now
        conn.save(update_fields=["status", "last_error", "last_synced_at", "updated_at"])
    return {"provider": provider, "created": created, "updated": updated, "count": len(slots)}


def on_duty_for(location, *, now=None):
    """Roster rows overlapping *now* for the dashboard / API."""
    from .models import RosterAssignment

    now = now or timezone.now()
    return list(
        RosterAssignment.objects.filter(
            location=location, starts_at__lte=now + timedelta(hours=1), ends_at__gte=now
        ).order_by("starts_at", "employee_name")[:40]
    )


def covers_snapshot_for(location):
    """Latest reservations/POS import summary for the dashboard strip."""
    run = (
        ImportRun.objects.filter(
            location=location,
            source__in=[ImportSource.RESERVATIONS, ImportSource.POS_SALES],
            status=RunState.SUCCEEDED,
        )
        .order_by("-created_at")
        .first()
    )
    if run is None:
        return None
    rows = (run.raw_snapshot or {}).get("rows") or []
    covers = 0
    sales = 0.0
    for row in rows:
        if isinstance(row, dict):
            covers += int(row.get("covers") or row.get("party_size") or 0)
            try:
                sales += float(row.get("sales") or row.get("total") or 0)
            except (TypeError, ValueError):
                pass
    return {
        "source": run.source,
        "imported_at": run.created_at,
        "rows": len(rows),
        "covers": covers or None,
        "sales": sales or None,
    }


def send_weekly_owner_emails(now=None) -> int:
    """Email each org owner a weekly outcomes brief (scorecard + CAPAs + certs)."""
    from .analytics import Window, location_scorecard
    from .models import Organization
    from .selectors import certification_gaps, open_corrective_actions

    now = now or timezone.now()
    sent = 0
    for org in Organization.objects.filter(is_active=True):
        email = _org_owner_email(org)
        if not email:
            continue
        locations = list(Location.objects.filter(organization=org, is_active=True)[:20])
        if not locations:
            continue
        lines = [f"Weekly Shift OS brief for {org.name}", ""]
        window = Window.trailing(days=7, now=now)
        for loc in locations:
            try:
                card = location_scorecard(loc, window=window)
                score = card.get("compliance_score") if isinstance(card, dict) else None
            except Exception:  # noqa: BLE001
                score = None
            capas = open_corrective_actions(loc).count()
            gaps = len(certification_gaps(loc))
            lines.append(
                f"- {loc.name}: score={score if score is not None else 'n/a'}, "
                f"open CAPAs={capas}, cert gaps={gaps}"
            )
        lines.append("")
        lines.append("Open the scorecard in Shift OS for details.")
        ok = _send_email(
            EmailMessage(
                subject=f"[{org.name}] Weekly operations brief",
                body="\n".join(lines),
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[email],
            )
        )
        sent += int(bool(ok))
    return sent


def register_push_subscription(*, user, endpoint: str, p256dh: str, auth: str, user_agent: str = ""):
    from .models import PushSubscription
    from .notify_channels import validate_push_endpoint

    endpoint = (endpoint or "").strip()
    if not endpoint or not p256dh or not auth:
        raise DomainError("Invalid push subscription.")
    endpoint = validate_push_endpoint(endpoint)
    sub, _ = PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            "user": user,
            "p256dh": p256dh[:200],
            "auth": auth[:100],
            "user_agent": (user_agent or "")[:240],
        },
    )
    return sub
