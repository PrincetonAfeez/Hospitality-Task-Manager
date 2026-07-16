from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .enums import CapabilityTier, EvidenceKind
from .forms import EightySixForm, EvidenceForm, IncidentForm, ManagerLogForm
from .models import DomainError, Location, ManagerLogEntry, Shift, TaskInstance
from .policies import InsufficientTier, NotAMember, accessible_locations, require_member, require_tier
from .selectors import current_shift_for, dashboard_context
from .services import (
    attach_evidence,
    complete_task,
    create_log_entry,
    create_or_update_86,
    freeze_handoff_packet,
    log_incident,
    skip_task,
    start_task,
    transition_shift,
    verify_task,
)


def _active_location(user, location_id=None):
    qs = accessible_locations(user)
    if location_id:
        return qs.get(pk=location_id)
    return qs.first()


def _guard_domain_errors(view_func):
    def wrapped(request: HttpRequest, *args, **kwargs):
        try:
            return view_func(request, *args, **kwargs)
        except Location.DoesNotExist as exc:
            raise Http404 from exc
        except NotAMember as exc:
            raise Http404 from exc
        except InsufficientTier:
            messages.error(request, "You do not have permission for that action.")
        except DomainError as exc:
            messages.error(request, str(exc))
        return redirect("shift_dashboard")

    return wrapped


@login_required
@_guard_domain_errors
def shift_dashboard(request: HttpRequest, location_id=None) -> HttpResponse:
    location = _active_location(request.user, location_id)
    if location is None:
        return render(request, "shifts/no_access.html")
    require_member(request.user, location)
    shift = current_shift_for(location)
    if shift is None:
        return render(request, "shifts/empty_state.html", {"location": location})
    context = dashboard_context(request.user, location, shift)
    context.update(
        {
            "log_form": ManagerLogForm(),
            "eighty_six_form": EightySixForm(location=location),
            "incident_form": IncidentForm(),
            "evidence_form": EvidenceForm(initial={"kind": EvidenceKind.TEXT}),
        }
    )
    template = "shifts/partials/dashboard_main.html" if request.headers.get("HX-Request") else "shifts/dashboard.html"
    return render(request, template, context)


@login_required
@require_POST
@_guard_domain_errors
def shift_action(request: HttpRequest, shift_id: int, action: str) -> HttpResponse:
    shift = get_object_or_404(Shift, pk=shift_id)
    minimum = CapabilityTier.MANAGER if action in {"open_service", "force_open", "start_closing", "close_out", "force_close"} else CapabilityTier.STAFF
    require_tier(request.user, shift.location, minimum)
    transition_shift(shift, action, actor=request.user, reason=request.POST.get("reason", ""))
    return redirect("shift_dashboard_location", location_id=shift.location_id)


@login_required
@require_POST
@_guard_domain_errors
def task_action(request: HttpRequest, task_id: int, action: str) -> HttpResponse:
    task = get_object_or_404(TaskInstance, pk=task_id)
    require_member(request.user, task.location)
    if action == "start":
        start_task(task, actor=request.user)
    elif action == "complete":
        if request.POST.get("kind"):
            attach_evidence(
                organization=task.organization,
                location=task.location,
                actor=request.user,
                task=task,
                kind=request.POST["kind"],
                text_value=request.POST.get("text_value", ""),
                numeric_value=request.POST.get("numeric_value") or None,
                file=request.FILES.get("file"),
                captured_offline=bool(request.POST.get("captured_offline")),
            )
        complete_task(task, actor=request.user)
    elif action == "verify":
        require_tier(request.user, task.location, CapabilityTier.MANAGER)
        verify_task(task, actor=request.user)
    elif action == "skip":
        skip_task(task, request.POST.get("reason", "No reason provided"), actor=request.user)
    else:
        raise Http404
    return redirect("shift_dashboard_location", location_id=task.location_id)


@login_required
@require_POST
@_guard_domain_errors
def create_log(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift, pk=shift_id)
    require_member(request.user, shift.location)
    form = ManagerLogForm(request.POST)
    if form.is_valid():
        create_log_entry(
            shift=shift,
            actor=request.user,
            category=form.cleaned_data["category"],
            body=form.cleaned_data["body"],
            severity=form.cleaned_data["severity"],
            carry_forward=form.cleaned_data["carry_forward"],
        )
    else:
        messages.error(request, "Manager log entry could not be saved.")
    return redirect("shift_dashboard_location", location_id=shift.location_id)


@login_required
@require_POST
@_guard_domain_errors
def resolve_log(request: HttpRequest, entry_id: int) -> HttpResponse:
    entry = get_object_or_404(ManagerLogEntry, pk=entry_id)
    require_tier(request.user, entry.location, CapabilityTier.MANAGER)
    entry.resolve(actor=request.user)
    entry.save()
    return redirect("shift_dashboard_location", location_id=entry.location_id)


@login_required
@require_POST
@_guard_domain_errors
def update_86(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift, pk=shift_id)
    require_member(request.user, shift.location)
    form = EightySixForm(request.POST, location=shift.location)
    if form.is_valid():
        create_or_update_86(
            shift=shift,
            actor=request.user,
            item_name=form.cleaned_data["item_name"],
            state=form.cleaned_data["state"],
            station=form.cleaned_data["station"],
            reason=form.cleaned_data["reason"],
            expected_return=form.cleaned_data["expected_return"],
        )
    else:
        messages.error(request, "86 board update could not be saved.")
    return redirect("shift_dashboard_location", location_id=shift.location_id)


@login_required
@require_POST
@_guard_domain_errors
def create_incident(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift, pk=shift_id)
    require_member(request.user, shift.location)
    form = IncidentForm(request.POST)
    if form.is_valid():
        log_incident(
            shift=shift,
            actor=request.user,
            category=form.cleaned_data["category"],
            summary=form.cleaned_data["summary"],
            details=form.cleaned_data["details"],
            severity=form.cleaned_data["severity"],
        )
    else:
        messages.error(request, "Incident could not be saved.")
    return redirect("shift_dashboard_location", location_id=shift.location_id)


@login_required
@_guard_domain_errors
def handoff_preview(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift, pk=shift_id)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    packet = getattr(shift, "handoff_packet", None)
    if packet is None and request.method == "POST":
        packet = freeze_handoff_packet(shift, actor=request.user)
    return render(request, "shifts/handoff.html", {"shift": shift, "packet": packet})
