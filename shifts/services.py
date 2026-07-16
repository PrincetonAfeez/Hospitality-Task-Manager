"""Transactional write workflows for Shift OS."""
from __future__ import annotations

from datetime import timedelta
from typing import Iterable

from django.db import IntegrityError, transaction
from django.utils import timezone

from .enums import (
    AuditVerb,
    ConflictKind,
    EvidenceStatus,
    IncidentCategory,
    NotificationVerb,
    Priority,
    TaskState,
)
from .models import (
    AuditEvent,
    DomainError,
    EightySixItem,
    EvidenceArtifact,
    HandoffPacket,
    Incident,
    ManagerLogEntry,
    Notification,
    OfflineReplayConflict,
    Shift,
    TaskInstance,
)
from .policies import can_see_task


def materialize_shift_tasks(shift: Shift) -> int:
    """Create task instances from the pinned shift template version."""
    if not shift.template:
        return 0
    created = 0
    checklists = shift.template.checklists.filter(is_active=True).prefetch_related("items__stations")
    with transaction.atomic():
        for checklist in checklists:
            for item in checklist.items.filter(is_active=True):
                due_at = None
                if item.due_offset_minutes is not None:
                    due_at = shift.utc_start + timedelta(minutes=item.due_offset_minutes)
                try:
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
                except IntegrityError:
                    continue
                if was_created:
                    task.stations.set(item.stations.all())
                    AuditEvent.record(task, AuditVerb.TASK_GENERATED, actor=None)
                    created += 1
    return created


def transition_shift(shift: Shift, action: str, actor=None, reason: str = "") -> Shift:
    with transaction.atomic():
        shift = Shift.objects.select_for_update().get(pk=shift.pk)
        method = getattr(shift, action)
        if action in {"force_open", "force_close", "cancel"}:
            method(reason=reason, actor=actor)
        else:
            method(actor=actor)
        shift.save()
    return shift


def complete_task(task: TaskInstance, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = TaskInstance.objects.select_for_update().get(pk=task.pk)
        if actor and not can_see_task(actor, task):
            raise DomainError("You cannot act on this task.")
        task.complete(actor=actor)
        task.save()
        if task.requires_verification:
            notify_managers(
                task.location,
                NotificationVerb.VERIFICATION_REQUESTED,
                actor,
                task,
                f"Verification requested: {task.title}",
            )
    return task


def start_task(task: TaskInstance, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = TaskInstance.objects.select_for_update().get(pk=task.pk)
        task.start(actor=actor)
        task.save()
    return task


def verify_task(task: TaskInstance, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = TaskInstance.objects.select_for_update().get(pk=task.pk)
        task.verify(actor=actor)
        task.save()
    return task


def skip_task(task: TaskInstance, reason: str, actor=None) -> TaskInstance:
    with transaction.atomic():
        task = TaskInstance.objects.select_for_update().get(pk=task.pk)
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


def attach_evidence(
    *,
    location,
    organization,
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
    status = EvidenceStatus.VALIDATED
    if file and getattr(file, "size", 0) == 0:
        status = EvidenceStatus.FAILED
    with transaction.atomic():
        evidence = EvidenceArtifact.objects.create(
            organization=organization,
            location=location,
            task=task,
            log_entry=log_entry,
            kind=kind,
            status=status,
            file=file,
            text_value=text_value,
            numeric_value=numeric_value or None,
            captured_at=captured_at,
            captured_offline=captured_offline,
            client_idempotency_key=client_idempotency_key,
            created_by=actor,
            byte_size=getattr(file, "size", 0) or 0,
            content_type=getattr(file, "content_type", "") if file else "",
        )
        AuditEvent.record(evidence, AuditVerb.EVIDENCE_UPLOADED, actor=actor)
        if task:
            task = TaskInstance.objects.select_for_update().get(pk=task.pk)
            task.maybe_promote_after_evidence(actor=actor)
            task.save()
    return evidence


def create_log_entry(*, shift, actor, category, body, severity=Priority.MEDIUM, carry_forward=False):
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
        )
        AuditEvent.record(entry, AuditVerb.LOG_CREATED, actor=actor)
    return entry


def create_or_update_86(*, shift, actor, item_name: str, state: str, station=None, reason: str = "", expected_return=None):
    with transaction.atomic():
        item, _ = EightySixItem.objects.get_or_create(
            organization=shift.organization,
            location=shift.location,
            shift=shift,
            item_name=item_name,
            defaults={"station": station, "reason": reason, "expected_return": expected_return},
        )
        item.station = station or item.station
        item.expected_return = expected_return or item.expected_return
        item.set_state(state, actor=actor, reason=reason)
        item.save()
    return item


def log_incident(*, shift, actor, category: str = IncidentCategory.GENERAL, summary: str, details: str = "", severity=Priority.MEDIUM):
    with transaction.atomic():
        log_entry = ManagerLogEntry.objects.create(
            organization=shift.organization,
            location=shift.location,
            shift=shift,
            author=actor,
            category="incident",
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
    return incident


def freeze_handoff_packet(shift: Shift, actor=None) -> HandoffPacket:
    with transaction.atomic():
        shift = Shift.objects.select_for_update().get(pk=shift.pk)
        packet, _ = HandoffPacket.objects.update_or_create(
            organization=shift.organization,
            location=shift.location,
            shift=shift,
            defaults={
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


def notify_managers(location, verb: str, actor, obj, message: str) -> int:
    recipients = location.memberships.filter(
        is_active=True, capability_tier__gte=20
    ).select_related("user")
    count = 0
    for membership in recipients:
        Notification.objects.create(
            organization=location.organization,
            location=location,
            recipient=membership.user,
            actor=actor if getattr(actor, "is_authenticated", False) else None,
            verb=verb,
            object_type=obj.__class__.__name__,
            object_id=str(obj.pk),
            message=message,
        )
        count += 1
    return count


def sweep_overdue_tasks(now=None) -> int:
    now = now or timezone.now()
    ids: Iterable[int] = TaskInstance.objects.filter(
        state__in=[TaskState.PENDING, TaskState.IN_PROGRESS],
        due_at__lt=now,
    ).values_list("id", flat=True)
    swept = 0
    for task_id in ids:
        with transaction.atomic():
            task = TaskInstance.objects.select_for_update().get(pk=task_id)
            if task.state not in [TaskState.PENDING, TaskState.IN_PROGRESS]:
                continue
            task.mark_overdue()
            task.save()
            swept += 1
    return swept


def preserve_offline_conflict(*, location, organization, actor, target, idempotency_key: str, payload: dict, evidence_ids: list[int]):
    return OfflineReplayConflict.objects.create(
        organization=organization,
        location=location,
        actor=actor,
        idempotency_key=idempotency_key,
        kind=ConflictKind.STALE_AND_ILLEGAL,
        target_type=target.__class__.__name__,
        target_id=str(target.pk),
        request_payload=payload,
        preserved_evidence_ids=evidence_ids,
    )
