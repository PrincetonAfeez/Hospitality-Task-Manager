from __future__ import annotations

import hashlib
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.utils import timezone
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.views.decorators.http import require_POST

from .analytics import DEFAULT_WINDOW_DAYS, Window, location_scorecard, rollup
from .enums import SHIFT_TRANSITIONS, CapabilityTier, EvidenceKind
from .forms import (
    CorrectiveActionForm,
    EightySixForm,
    EvidenceForm,
    IncidentForm,
    ManagerLogForm,
    ReasonForm,
    ShiftActionForm,
)
from .enums import RolloutScope
from .models import (
    CorrectiveAction,
    DomainError,
    LibraryTemplateVersion,
    Location,
    ManagerLogEntry,
    OfflineReplayConflict,
    Region,
    Shift,
    TaskInstance,
    TemplateRollout,
)
from .policies import (
    InsufficientTier,
    NotAMember,
    accessible_locations,
    require_member,
    require_tier,
)
from .selectors import current_shift_for, dashboard_context
from .services import (
    attach_evidence,
    complete_task,
    create_log_entry,
    create_or_update_86,
    freeze_handoff_packet,
    log_incident,
    mark_notifications_read,
    queue_handoff_dispatch,
    raise_corrective_action,
    reject_task_evidence,
    reopen_task,
    request_template_rollout,
    resolve_corrective_action,
    resolve_log_entry,
    resolve_offline_conflict,
    skip_task,
    start_task,
    transition_shift,
    verify_corrective_action,
    verify_task,
)

#: Minimum tier per shift action. Anything absent from SHIFT_TRANSITIONS is not
#: dispatchable at all; anything absent here defaults to MANAGER rather than
#: silently falling back to STAFF.
SHIFT_ACTION_TIERS = {
    "start_opening": CapabilityTier.STAFF,
    "open_service": CapabilityTier.MANAGER,
    "force_open": CapabilityTier.MANAGER,
    "start_closing": CapabilityTier.MANAGER,
    "close_out": CapabilityTier.MANAGER,
    "force_close": CapabilityTier.MANAGER,
    "hand_off": CapabilityTier.MANAGER,
    "cancel": CapabilityTier.MANAGER,
}

TASK_ACTIONS = {"start", "complete", "verify", "skip", "reopen", "reject_evidence"}

#: Headroom over EVIDENCE_MAX_BYTES for multipart boundaries and the other form
#: fields riding alongside the file.
_NON_FILE_BODY_ALLOWANCE = 1024 * 1024

#: NOTE: this is a courtesy check, not a defence. A client can lie about
#: Content-Length or stream without one. Cap the body at the reverse proxy
#: (nginx client_max_body_size) as the real control.


def _active_location(user, location_id=None):
    qs = accessible_locations(user)
    if location_id:
        return qs.get(pk=location_id)
    return qs.first()


def _guard_domain_errors(view_func):
    @wraps(view_func)
    def wrapped(request: HttpRequest, *args, **kwargs):
        try:
            return view_func(request, *args, **kwargs)
        except (Location.DoesNotExist, NotAMember) as exc:
            # 404 rather than 403: a non-member must not learn the tenant exists.
            raise Http404 from exc
        except InsufficientTier as exc:
            # A real 403. Previously this was swallowed into a redirect, so an
            # authorization failure was indistinguishable from success.
            raise PermissionDenied(str(exc) or "You do not have permission for that action.") from exc
        except (DomainError, ValidationError) as exc:
            messages.error(request, _error_text(exc))
            return _redirect_back(request)

    return wrapped


def _error_text(exc) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(exc.messages)
    return str(exc)


def _remember_location(request: HttpRequest, obj) -> None:
    """Record which location the request resolved to.

    _redirect_back used to read a `location_id` POST field that no template ever
    submitted, so every domain error bounced the operator to the global
    dashboard instead of back to the location they were working.
    """
    request.shift_os_location_id = getattr(obj, "location_id", None)


def _redirect_back(request: HttpRequest):
    location_id = getattr(request, "shift_os_location_id", None)
    if location_id:
        return redirect("shift_dashboard_location", location_id=location_id)
    return redirect("shift_dashboard")


def _dashboard_response(request: HttpRequest, context) -> HttpResponse:
    template = (
        "shifts/partials/dashboard_main.html"
        if getattr(request, "htmx", False)
        else "shifts/dashboard.html"
    )
    return render(request, template, context)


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
            "corrective_action_form": CorrectiveActionForm(),
            "shift_transitions": SHIFT_TRANSITIONS,
        }
    )
    return _dashboard_response(request, context)


@login_required
@require_POST
@_guard_domain_errors
def shift_action(request: HttpRequest, shift_id: int, action: str) -> HttpResponse:
    # The action arrives from a URL segment. Only known transitions may be
    # dispatched; getattr(shift, action) previously reached any public method.
    if action not in SHIFT_TRANSITIONS:
        raise Http404
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, SHIFT_ACTION_TIERS.get(action, CapabilityTier.MANAGER))
    form = ShiftActionForm(request.POST, requires_reason=SHIFT_TRANSITIONS[action])
    if not form.is_valid():
        messages.error(request, "A reason is required for that action.")
        return redirect("shift_dashboard_location", location_id=shift.location_id)
    transition_shift(shift, action, actor=request.user, reason=form.cleaned_data["reason"])
    return redirect("shift_dashboard_location", location_id=shift.location_id)


@login_required
@require_POST
@_guard_domain_errors
def task_action(request: HttpRequest, task_id: int, action: str) -> HttpResponse:
    if action not in TASK_ACTIONS:
        raise Http404
    task = get_object_or_404(TaskInstance.objects.select_related("location"), pk=task_id)
    _remember_location(request, task)
    require_member(request.user, task.location)

    if action == "start":
        start_task(task, actor=request.user)
    elif action == "complete":
        _reject_oversized_body(request)
        _attach_inline_evidence(request, task)
        complete_task(task, actor=request.user)
    elif action == "verify":
        verify_task(task, actor=request.user)
    elif action in {"skip", "reopen", "reject_evidence"}:
        form = ReasonForm(request.POST)
        if not form.is_valid():
            messages.error(request, "A reason is required for that action.")
            return redirect("shift_dashboard_location", location_id=task.location_id)
        reason = form.cleaned_data["reason"]
        if action == "skip":
            skip_task(task, reason, actor=request.user)
        elif action == "reopen":
            reopen_task(task, reason, actor=request.user)
        else:
            reject_task_evidence(task, reason, actor=request.user)
    return redirect("shift_dashboard_location", location_id=task.location_id)


def _reject_oversized_body(request: HttpRequest) -> None:
    """Refuse before reading the body, not after spooling it to disk.

    The size cap lived only in the evidence validator, so a multi-hundred-MB
    upload was fully received and written to temp storage before being told no.
    """
    declared = request.META.get("CONTENT_LENGTH")
    if not declared:
        return
    try:
        length = int(declared)
    except (TypeError, ValueError):
        return
    if length > settings.EVIDENCE_MAX_BYTES + _NON_FILE_BODY_ALLOWANCE:
        raise DomainError(
            f"That upload is {length // (1024 * 1024)}MB; the limit is "
            f"{settings.EVIDENCE_MAX_BYTES // (1024 * 1024)}MB."
        )


def _attach_inline_evidence(request: HttpRequest, task: TaskInstance) -> None:
    kind = request.POST.get("kind")
    if not kind:
        return
    if kind not in EvidenceKind.values:
        raise DomainError("Unknown evidence kind.")
    attach_evidence(
        organization=task.organization,
        location=task.location,
        actor=request.user,
        task=task,
        kind=kind,
        text_value=request.POST.get("text_value", ""),
        numeric_value=request.POST.get("numeric_value"),
        file=request.FILES.get("file"),
        captured_offline=bool(request.POST.get("captured_offline")),
        client_idempotency_key=request.POST.get("client_idempotency_key", ""),
    )


@login_required
@require_POST
@_guard_domain_errors
def create_log(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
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
    entry = get_object_or_404(ManagerLogEntry.objects.select_related("location"), pk=entry_id)
    _remember_location(request, entry)
    resolve_log_entry(entry, actor=request.user)
    return redirect("shift_dashboard_location", location_id=entry.location_id)


@login_required
@require_POST
@_guard_domain_errors
def update_86(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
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
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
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
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    packet = getattr(shift, "handoff_packet", None)
    return render(request, "shifts/handoff.html", {"shift": shift, "packet": packet})


@login_required
@require_POST
@_guard_domain_errors
def freeze_handoff(request: HttpRequest, shift_id: int) -> HttpResponse:
    """Freeze the packet.

    This used to live inside handoff_preview behind `request.method == "POST"`,
    but the dashboard only ever linked to it with an <a href>, so the packet
    could never actually be created.
    """
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    freeze_handoff_packet(shift, actor=request.user)
    messages.success(request, "Handoff packet frozen.")
    return redirect("handoff_preview", shift_id=shift.pk)


@login_required
@require_POST
@_guard_domain_errors
def send_handoff(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    packet = getattr(shift, "handoff_packet", None)
    if packet is None:
        raise DomainError("Freeze the handoff packet before sending it.")
    recipient = (request.POST.get("recipient") or "").strip()
    if not recipient:
        raise DomainError("A recipient is required.")
    queue_handoff_dispatch(packet=packet, recipient=recipient, channel="email", actor=request.user)
    messages.success(request, f"Handoff queued for {recipient}.")
    return redirect("handoff_preview", shift_id=shift.pk)


@login_required
@require_POST
@_guard_domain_errors
def read_notifications(request: HttpRequest, location_id: int) -> HttpResponse:
    location = get_object_or_404(accessible_locations(request.user), pk=location_id)
    mark_notifications_read(request.user, location=location)
    return redirect("shift_dashboard_location", location_id=location.pk)


@login_required
@require_POST
@_guard_domain_errors
def resolve_conflict(request: HttpRequest, conflict_id: int) -> HttpResponse:
    """Adjudicate a queued offline mutation that could not be applied."""
    conflict = get_object_or_404(
        OfflineReplayConflict.objects.select_related("location"), pk=conflict_id
    )
    _remember_location(request, conflict)
    resolve_offline_conflict(conflict, actor=request.user, note=request.POST.get("note", ""))
    messages.success(request, "Conflict resolved.")
    return redirect("shift_dashboard_location", location_id=conflict.location_id)


@login_required
@require_POST
@_guard_domain_errors
def corrective_action_create(request: HttpRequest, shift_id: int) -> HttpResponse:
    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    form = CorrectiveActionForm(request.POST)
    if form.is_valid():
        raise_corrective_action(
            location=shift.location,
            actor=request.user,
            title=form.cleaned_data["title"],
            kind=form.cleaned_data["kind"],
            severity=form.cleaned_data["severity"],
            description=form.cleaned_data["description"],
            shift=shift,
        )
    else:
        messages.error(request, "Corrective action could not be saved.")
    return redirect("shift_dashboard_location", location_id=shift.location_id)


@login_required
@require_POST
@_guard_domain_errors
def corrective_action_resolve(request: HttpRequest, capa_id: int) -> HttpResponse:
    capa = get_object_or_404(CorrectiveAction.objects.select_related("location"), pk=capa_id)
    _remember_location(request, capa)
    resolve_corrective_action(
        capa,
        root_cause=request.POST.get("root_cause", ""),
        notes=request.POST.get("notes", ""),
        actor=request.user,
    )
    messages.success(request, "Corrective action resolved; awaiting verification.")
    return redirect("shift_dashboard_location", location_id=capa.location_id)


@login_required
@require_POST
@_guard_domain_errors
def corrective_action_verify(request: HttpRequest, capa_id: int) -> HttpResponse:
    capa = get_object_or_404(CorrectiveAction.objects.select_related("location"), pk=capa_id)
    _remember_location(request, capa)
    verify_corrective_action(capa, actor=request.user)
    messages.success(request, "Corrective action verified.")
    return redirect("shift_dashboard_location", location_id=capa.location_id)


@login_required
@_guard_domain_errors
def governance(request: HttpRequest) -> HttpResponse:
    """Template rollout governance: library versions the viewer can publish, and
    recent rollouts. Org-level, so it spans the viewer's accessible orgs."""
    org_ids = list(
        accessible_locations(request.user).values_list("organization_id", flat=True).distinct()
    )
    versions = (
        LibraryTemplateVersion.objects.filter(library__organization_id__in=org_ids)
        .select_related("library")
        .order_by("library__name", "-version")
    )
    rollouts = (
        TemplateRollout.objects.filter(organization_id__in=org_ids)
        .select_related("source_version", "region", "initiated_by")
        .order_by("-created_at")[:20]
    )
    regions = Region.objects.filter(organization_id__in=org_ids, is_active=True).order_by("name")
    return render(
        request,
        "shifts/governance.html",
        {"versions": versions, "rollouts": rollouts, "regions": regions, "scopes": RolloutScope},
    )


@login_required
@require_POST
@_guard_domain_errors
def rollout_launch(request: HttpRequest) -> HttpResponse:
    org_ids = accessible_locations(request.user).values_list("organization_id", flat=True)
    version = get_object_or_404(
        LibraryTemplateVersion.objects.filter(library__organization_id__in=org_ids),
        pk=request.POST.get("source_version"),
    )
    scope = request.POST.get("scope")
    region = None
    if scope == RolloutScope.REGION:
        region = get_object_or_404(
            Region.objects.filter(organization_id__in=org_ids), pk=request.POST.get("region")
        )
    rollout = request_template_rollout(
        actor=request.user, source_version=version, scope=scope, region=region
    )
    messages.success(request, "Rollout launched.")
    return redirect("rollout_detail", rollout_id=rollout.pk)


@login_required
@_guard_domain_errors
def rollout_detail(request: HttpRequest, rollout_id: int) -> HttpResponse:
    org_ids = accessible_locations(request.user).values_list("organization_id", flat=True)
    rollout = get_object_or_404(
        TemplateRollout.objects.filter(organization_id__in=org_ids)
        .select_related("source_version", "region", "initiated_by")
        .prefetch_related("targets__location"),
        pk=rollout_id,
    )
    return render(request, "shifts/rollout_detail.html", {"rollout": rollout})


@login_required
@_guard_domain_errors
def compliance_report_pdf(request: HttpRequest, location_id: int) -> HttpResponse:
    """Build and stream a location's compliance report PDF inline.

    A single-location report is small and bounded, so the web path renders it
    on the spot for an instant download. The async ExportRun path
    (kind=compliance_report) exists for programmatic/bulk use.
    """
    from .reports import build_compliance_pdf

    location = get_object_or_404(accessible_locations(request.user), pk=location_id)
    require_tier(request.user, location, CapabilityTier.MANAGER)
    try:
        days = max(1, min(int(request.GET.get("days", 30)), 366))
    except ValueError:
        days = 30
    pdf = build_compliance_pdf(location, window=Window.trailing(days=days))
    response = HttpResponse(pdf, content_type="application/pdf")
    stamp = timezone.now().strftime("%Y%m%d")
    response["Content-Disposition"] = f'attachment; filename="compliance_{location.pk}_{stamp}.pdf"'
    return response


@login_required
@_guard_domain_errors
def scorecard(request: HttpRequest, location_id: int) -> HttpResponse:
    """Manager-facing compliance & operations scorecard for a location, plus a
    worst-first rollup across every location the viewer can see."""
    location = get_object_or_404(accessible_locations(request.user), pk=location_id)
    require_tier(request.user, location, CapabilityTier.MANAGER)
    try:
        days = max(1, min(int(request.GET.get("days", DEFAULT_WINDOW_DAYS)), 366))
    except ValueError:
        days = DEFAULT_WINDOW_DAYS
    window = Window.trailing(days=days)
    context = {
        "location": location,
        "days": days,
        "card": location_scorecard(location, window=window),
        "rollup": rollup(accessible_locations(request.user), window=window),
    }
    return render(request, "shifts/scorecard.html", context)


def service_worker(request: HttpRequest) -> HttpResponse:
    """Serve the service worker from the origin root.

    A worker's scope is capped by the path it is served from, so the previous
    /static/shifts/sw.js could only ever control /static/shifts/ -- its
    navigation handling was dead. Rendering it as a template also lets the
    precache list resolve to the same hashed URLs the pages actually request.
    """
    assets = [
        static("shifts/app.css"),
        static("shifts/app.js"),
        static("shifts/htmx.min.js"),
        static("shifts/offline.html"),
    ]
    # Version the cache by asset content so a deploy invalidates it exactly once.
    cache_version = "shift-os-" + hashlib.sha256("|".join(assets).encode()).hexdigest()[:12]
    response = render(
        request,
        "shifts/sw.js",
        {"cache_version": cache_version},
        content_type="application/javascript",
    )
    # Never let a proxy pin an old worker; the browser revalidates on every load.
    response["Cache-Control"] = "no-cache, max-age=0"
    response["Service-Worker-Allowed"] = "/"
    return response
