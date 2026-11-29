"""Read-side compliance & operations analytics.

Turns the data the floor already produces -- task states, evidence, standard
misses, incidents, corrective actions, override audit events -- into a location
scorecard a manager or above-store leader can act on. Everything here is pure
aggregation: no writes, no side effects.

Task windows are scoped by the venue's *business date* (via business_date_for),
not the server calendar, so a West-Coast dinner service lands in the right day.
Event-stream metrics (evidence, incidents, CAPAs, overrides) are scoped by their
own timestamps.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Q
from django.utils import timezone

from .business_time import business_date_for
from .enums import (
    OPEN_CAPA_STATES,
    AuditVerb,
    CorrectiveActionState,
    EvidenceStatus,
    Priority,
    ResolutionState,
    TaskState,
)

# Score-then-cap for multi-location rollups (web + API). Prevents unbounded
# per-location scorecard work for large orgs while keeping worst sites first.
ROLLUP_SCORE_LIMIT = 500
ROLLUP_RESULT_LIMIT = 50
from .models import (
    AuditEvent,
    CorrectiveAction,
    EvidenceArtifact,
    Incident,
    StandardMiss,
    TaskInstance,
)

DEFAULT_WINDOW_DAYS = 7

DONE_STATES = (TaskState.COMPLETED, TaskState.VERIFIED, TaskState.SKIPPED)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    @classmethod
    def trailing(cls, days: int = DEFAULT_WINDOW_DAYS, now: datetime | None = None) -> "Window":
        now = now or timezone.now()
        return cls(start=now - timedelta(days=days), end=now)


def _rate(numerator: int, denominator: int) -> float | None:
    """A ratio, or None when there is nothing to divide -- 'no data' is not 100%."""
    if not denominator:
        return None
    return round(numerator / denominator, 4)


def location_scorecard(location, window: Window | None = None, now: datetime | None = None) -> dict:
    """Compute one location's compliance & operations scorecard for a window."""
    now = now or timezone.now()
    window = window or Window.trailing(now=now)
    biz_start = business_date_for(window.start, location)
    biz_end = business_date_for(window.end, location)

    tasks = _task_metrics(location, biz_start, biz_end)
    evidence = _evidence_metrics(location, window)
    standards = {"misses": StandardMiss.objects.filter(
        location=location, created_at__gte=window.start, created_at__lt=window.end
    ).count()}
    incidents = _incident_metrics(location, window)
    capa = _capa_metrics(location, window, now)
    overrides = _override_metrics(location, window)

    return {
        "location_id": location.id,
        "location_name": location.name,
        "window": {
            "start": window.start.isoformat(),
            "end": window.end.isoformat(),
            "business_start": biz_start.isoformat(),
            "business_end": biz_end.isoformat(),
        },
        "tasks": tasks,
        "evidence": evidence,
        "standards": standards,
        "incidents": incidents,
        "corrective_actions": capa,
        "shift_overrides": overrides,
        "compliance_score": _compliance_score(tasks, evidence, capa),
    }


def _task_metrics(location, biz_start, biz_end) -> dict:
    agg = TaskInstance.objects.filter(
        location=location, shift__business_date__gte=biz_start, shift__business_date__lte=biz_end
    ).aggregate(
        total=Count("id"),
        done=Count("id", filter=Q(state__in=DONE_STATES)),
        completed=Count("id", filter=Q(state=TaskState.COMPLETED)),
        verified=Count("id", filter=Q(state=TaskState.VERIFIED)),
        skipped=Count("id", filter=Q(state=TaskState.SKIPPED)),
        overdue=Count("id", filter=Q(state=TaskState.OVERDUE)),
        late=Count("id", filter=Q(was_late=True) & Q(state__in=DONE_STATES)),
        blocking_total=Count("id", filter=Q(blocks_phase_exit=True)),
        blocking_done=Count("id", filter=Q(blocks_phase_exit=True, state__in=DONE_STATES)),
    )
    finished = agg["completed"] + agg["verified"] + agg["skipped"]
    return {
        **agg,
        "completion_rate": _rate(agg["done"], agg["total"]),
        # On time is measured against work that actually finished, not skips.
        "on_time_rate": _rate(
            agg["completed"] + agg["verified"] - agg["late"], agg["completed"] + agg["verified"]
        ),
        "blocking_completion_rate": _rate(agg["blocking_done"], agg["blocking_total"]),
        "_finished": finished,
    }


def _evidence_metrics(location, window: Window) -> dict:
    agg = EvidenceArtifact.objects.filter(
        location=location, received_at__gte=window.start, received_at__lt=window.end
    ).aggregate(
        total=Count("id"),
        validated=Count("id", filter=Q(status=EvidenceStatus.VALIDATED)),
        failed=Count("id", filter=Q(status=EvidenceStatus.FAILED)),
    )
    return {**agg, "pass_rate": _rate(agg["validated"], agg["total"])}


def _incident_metrics(location, window: Window) -> dict:
    qs = Incident.objects.filter(
        location=location, created_at__gte=window.start, created_at__lt=window.end
    )
    agg = qs.aggregate(
        total=Count("id"),
        open=Count("id", filter=Q(state=ResolutionState.OPEN)),
        high=Count("id", filter=Q(severity__gte=Priority.HIGH)),
    )
    return agg


def _capa_metrics(location, window: Window, now: datetime) -> dict:
    raised = CorrectiveAction.objects.filter(
        location=location, created_at__gte=window.start, created_at__lt=window.end
    )
    resolved_in_window = raised.filter(
        state__in=[CorrectiveActionState.RESOLVED, CorrectiveActionState.VERIFIED],
        resolved_at__isnull=False,
    ).annotate(
        resolution=ExpressionWrapper(F("resolved_at") - F("created_at"), output_field=DurationField())
    )
    avg_resolution = resolved_in_window.aggregate(avg=Avg("resolution"))["avg"]
    # Current-state counts, not window-scoped: "how many are open right now" is
    # the number a manager acts on.
    open_now = CorrectiveAction.objects.filter(location=location, state__in=OPEN_CAPA_STATES)
    return {
        "raised": raised.count(),
        "verified": raised.filter(state=CorrectiveActionState.VERIFIED).count(),
        "open": open_now.count(),
        "overdue": open_now.filter(due_at__lt=now).count(),
        "avg_resolution_hours": round(avg_resolution.total_seconds() / 3600, 1)
        if avg_resolution
        else None,
    }


def _override_metrics(location, window: Window) -> dict:
    agg = AuditEvent.objects.filter(
        location=location, created_at__gte=window.start, created_at__lt=window.end
    ).aggregate(
        force_open=Count("id", filter=Q(verb=AuditVerb.SHIFT_FORCE_OPENED)),
        force_close=Count("id", filter=Q(verb=AuditVerb.SHIFT_FORCE_CLOSED)),
    )
    return agg


def _compliance_score(tasks: dict, evidence: dict, capa: dict) -> float | None:
    """A single 0-100 headline, blended from the rates that have data.

    Heuristic, not gospel: an even weight across task completion, on-time
    performance, and evidence quality, then a flat penalty per currently-overdue
    corrective action (capped). Documented here so nobody mistakes it for a
    calibrated metric -- it is a directional management signal.
    """
    components = [
        tasks.get("completion_rate"),
        tasks.get("on_time_rate"),
        evidence.get("pass_rate"),
    ]
    present = [c for c in components if c is not None]
    if not present:
        return None
    base = sum(present) / len(present) * 100
    penalty = min(capa.get("overdue", 0) * 5, 25)
    return round(max(0.0, base - penalty), 1)


def rollup(locations, window: Window | None = None, now: datetime | None = None) -> list[dict]:
    """Scorecards for several locations, worst compliance first.

    One scorecard is a handful of aggregate queries; a rollup is that per
    location. Fine for a district (tens of sites); a chain-wide roll-up should
    move to a materialised nightly summary rather than compute live.

    Callers should pass at most ``ROLLUP_SCORE_LIMIT`` locations; this function
    also truncates to ``ROLLUP_RESULT_LIMIT`` after sorting (worst first).
    """
    now = now or timezone.now()
    window = window or Window.trailing(now=now)
    locations = list(locations)[:ROLLUP_SCORE_LIMIT]
    cards = [location_scorecard(loc, window=window, now=now) for loc in locations]
    cards.sort(key=lambda c: (c["compliance_score"] is None, c["compliance_score"] or 0))
    return cards[:ROLLUP_RESULT_LIMIT]
