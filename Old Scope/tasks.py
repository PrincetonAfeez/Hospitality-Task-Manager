"""Background jobs for Shift OS (Celery + Beat + Redis).

Phase 0 ships the SHAPE of these jobs — the idempotency, locking, and dedup
patterns that make them correct. Full Beat wiring and the schedule live in
Phase 1; see README_PHASE0.md for the schedule block.

The pattern worth internalizing: query broadly, lock narrowly. Grab the set of
ids in one cheap query, then lock and transition each row in its own short
transaction, so one stuck row never holds a lock over the whole batch.
"""
from __future__ import annotations

from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.utils import timezone
from django_fsm import ConcurrentTransition

from .enums import ShiftState, TaskStatus
from .models import ChecklistTemplate, Handoff, Shift, TaskInstance


@shared_task
def sweep_overdue():
    """Flip PENDING/IN_PROGRESS tasks past their window to OVERDUE.

    Idempotent (source states only — an already-OVERDUE task is invisible next
    run). Concurrency-safe: if a server completes a task in the same instant,
    ConcurrentTransition fires and we skip it; the user's completion routed
    through the OVERDUE->COMPLETED (late) edge instead.
    """
    now = timezone.now()
    ids = list(
        TaskInstance.objects.filter(
            status__in=[TaskStatus.PENDING, TaskStatus.IN_PROGRESS],
            due_at__lt=now,
        ).values_list("id", flat=True)
    )
    swept = 0
    for task_id in ids:
        with transaction.atomic():
            try:
                task = TaskInstance.objects.select_for_update().get(id=task_id)
            except TaskInstance.DoesNotExist:
                continue
            try:
                task.mark_overdue()
                task.save()
                swept += 1
            except ConcurrentTransition:
                continue  # someone moved it first — fine
    return {"swept": swept}


@shared_task
def materialize_upcoming(horizon_hours: int = 48):
    """Create TaskInstances from templates for scheduled shifts within the
    horizon. Idempotent via the unique (shift, template_item) constraint, so
    re-runs and overlapping workers never duplicate."""
    now = timezone.now()
    horizon = now + timedelta(hours=horizon_hours)
    shifts = Shift.objects.filter(
        state=ShiftState.SCHEDULED,
        expected_start__gte=now,
        expected_start__lte=horizon,
    )
    created = 0
    for shift in shifts:
        templates = ChecklistTemplate.objects.filter(
            location=shift.location, shift_type=shift.shift_type
        ).prefetch_related("items")
        for tpl in templates:
            for item in tpl.items.all():
                due_at = None
                if item.window_minutes is not None and shift.expected_start:
                    due_at = shift.expected_start + timedelta(minutes=item.window_minutes)
                _, was_created = TaskInstance.objects.get_or_create(
                    shift=shift,
                    template_item=item,
                    defaults=dict(
                        organization=shift.organization,
                        location=shift.location,
                        title=item.title,
                        phase=tpl.phase,
                        operational_role=tpl.operational_role,
                        area=tpl.area,
                        priority=item.priority,
                        requires_photo=item.requires_photo,
                        requires_temp=item.requires_temp,
                        requires_verification=item.requires_verification,
                        blocks_phase_exit=item.blocks_phase_exit,
                        due_at=due_at,
                    ),
                )
                created += int(was_created)
    return {"created": created}


@shared_task(bind=True, max_retries=5, default_retry_delay=30)
def dispatch_handoff(self, handoff_id: int):
    """Send a frozen handoff. At-least-once + dedup: the dispatched_at guard
    makes a retried delivery a no-op instead of a double-text."""
    with transaction.atomic():
        try:
            handoff = Handoff.objects.select_for_update().get(id=handoff_id)
        except Handoff.DoesNotExist:
            return
        if handoff.dispatched_at:  # already sent — dedup
            return
        # TODO (Phase 3): actually send email/SMS/push to handoff.delivered_to
        # using handoff.content. On a delivery error, raise -> Celery retries.
        handoff.dispatched_at = timezone.now()
        handoff.save(update_fields=["dispatched_at"])
    return {"dispatched": handoff_id}
