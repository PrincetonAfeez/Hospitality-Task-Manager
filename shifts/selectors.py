"""Read-side queries for floor-critical pages."""
from __future__ import annotations

from django.db.models import Count, Prefetch, Q
from django.utils import timezone

from .business_time import business_date_for
from .enums import (
    OPEN_CAPA_STATES,
    AvailabilityState,
    ResolutionState,
    TERMINAL_SHIFT_STATES,
    TaskState,
)
from .models import (
    CorrectiveAction,
    EvidenceArtifact,
    ManagerLogEntry,
    OfflineReplayConflict,
    Shift,
    TaskInstance,
)
from .policies import can_manage, station_ids_for

#: States a manager may reopen from; mirrors TaskInstance.reopen's guard.
REOPENABLE_STATES = [
    TaskState.COMPLETED,
    TaskState.VERIFIED,
    TaskState.SKIPPED,
    TaskState.COMPLETION_PENDING_EVIDENCE,
    TaskState.EVIDENCE_REJECTED,
]


def current_shift_for(location, now=None):
    """The shift the floor is actually working right now.

    Ordering by -business_date alone surfaced a shift up to a full
    materialisation horizon in the future, and only CANCELLED/HANDED_OFF were
    excluded, so a CLOSED shift stayed "current" forever. Both are scoped here:
    never ahead of today's business date, never in a terminal state.
    """
    now = now or timezone.now()
    today = business_date_for(now, location)
    return (
        Shift.objects.filter(location=location, business_date__lte=today)
        .exclude(state__in=TERMINAL_SHIFT_STATES)
        .select_related("location", "template")
        .order_by("-business_date", "-utc_start")
        .first()
    )


def visible_tasks_for(user, shift):
    qs = (
        TaskInstance.objects.filter(shift=shift)
        .select_related("completed_by", "verified_by", "location")
        .prefetch_related(
            "stations",
            Prefetch("evidence", queryset=EvidenceArtifact.objects.order_by("-received_at")),
        )
    )
    if can_manage(user, shift.location):
        return qs
    station_ids = station_ids_for(user, shift.location)
    if not station_ids:
        return qs.filter(stations__isnull=True).distinct()
    return qs.filter(Q(stations__isnull=True) | Q(stations__id__in=station_ids)).distinct()


def task_counts_for(tasks):
    return tasks.aggregate(
        total=Count("id", distinct=True),
        open=Count(
            "id",
            distinct=True,
            filter=Q(
                state__in=[
                    TaskState.PENDING,
                    TaskState.IN_PROGRESS,
                    TaskState.OVERDUE,
                    TaskState.REOPENED,
                ]
            ),
        ),
        pending_evidence=Count(
            "id",
            distinct=True,
            filter=Q(
                state__in=[TaskState.COMPLETION_PENDING_EVIDENCE, TaskState.EVIDENCE_REJECTED]
            ),
        ),
        done=Count(
            "id",
            distinct=True,
            filter=Q(state__in=[TaskState.COMPLETED, TaskState.VERIFIED, TaskState.SKIPPED]),
        ),
        overdue=Count("id", distinct=True, filter=Q(state=TaskState.OVERDUE)),
    )


def dashboard_context(user, location, shift):
    tasks = visible_tasks_for(user, shift)
    return {
        "location": location,
        "shift": shift,
        "tasks": tasks,
        "task_counts": task_counts_for(tasks),
        "log_entries": ManagerLogEntry.objects.filter(location=location, shift=shift).select_related(
            "author"
        )[:12],
        "carry_forward": ManagerLogEntry.open_carry_forward(location)[:10],
        "active_86": shift.eighty_six_items.exclude(
            state=AvailabilityState.BACK_AVAILABLE
        ).select_related("station"),
        "incidents": shift.incidents.exclude(state=ResolutionState.RESOLVED).select_related("owner")[
            :10
        ],
        "can_manage": can_manage(user, location),
        "unread_count": user.notifications.filter(location=location, read_at__isnull=True).count(),
        "reopenable_states": REOPENABLE_STATES,
        # Offline work that could not be replayed. Without a surface, these rows
        # accumulated unseen while the client told operators a manager would
        # review them.
        "offline_conflicts": OfflineReplayConflict.objects.filter(
            location=location, resolved_at__isnull=True
        ).select_related("actor")[:10],
        "corrective_actions": open_corrective_actions(location)[:10],
    }


def open_corrective_actions(location):
    """Corrective actions still needing work, most urgent first."""
    return (
        CorrectiveAction.objects.filter(location=location, state__in=OPEN_CAPA_STATES)
        .select_related("assigned_to", "raised_by")
        .order_by("-severity", "due_at")
    )
