"""Read-side queries for floor-critical pages."""
from __future__ import annotations

from django.db.models import Count, Q

from .enums import AvailabilityState, ResolutionState, ShiftState, TaskState
from .models import ManagerLogEntry, Shift, TaskInstance
from .policies import can_manage, station_ids_for


def current_shift_for(location):
    return (
        Shift.objects.filter(location=location)
        .exclude(state__in=[ShiftState.CANCELLED, ShiftState.HANDED_OFF])
        .order_by("-business_date", "local_start")
        .first()
    )


def visible_tasks_for(user, shift):
    qs = (
        TaskInstance.objects.filter(shift=shift)
        .select_related("completed_by", "verified_by")
        .prefetch_related("stations", "evidence")
    )
    if can_manage(user, shift.location):
        return qs
    station_ids = station_ids_for(user, shift.location)
    if not station_ids:
        return qs.filter(stations__isnull=True).distinct()
    return qs.filter(Q(stations__isnull=True) | Q(stations__id__in=station_ids)).distinct()


def dashboard_context(user, location, shift):
    tasks = visible_tasks_for(user, shift)
    return {
        "location": location,
        "shift": shift,
        "tasks": tasks,
        "task_counts": tasks.aggregate(
            total=Count("id"),
            open=Count("id", filter=Q(state__in=[TaskState.PENDING, TaskState.IN_PROGRESS, TaskState.OVERDUE, TaskState.REOPENED])),
            pending_evidence=Count("id", filter=Q(state=TaskState.COMPLETION_PENDING_EVIDENCE)),
            done=Count("id", filter=Q(state__in=[TaskState.COMPLETED, TaskState.VERIFIED, TaskState.SKIPPED])),
            overdue=Count("id", filter=Q(state=TaskState.OVERDUE)),
        ),
        "log_entries": ManagerLogEntry.objects.filter(location=location, shift=shift)[:12],
        "carry_forward": ManagerLogEntry.open_carry_forward(location)[:10],
        "active_86": shift.eighty_six_items.exclude(state=AvailabilityState.BACK_AVAILABLE).select_related("station"),
        "incidents": shift.incidents.exclude(state=ResolutionState.RESOLVED)[:10],
        "can_manage": can_manage(user, location),
        "unread_count": user.notifications.filter(location=location, read_at__isnull=True).count(),
    }
