from __future__ import annotations

import hashlib
import logging
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, PasswordResetConfirmView, PasswordResetView
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .analytics import DEFAULT_WINDOW_DAYS, Window, location_scorecard, rollup
from .ratelimit import rate_limit
from .enums import SHIFT_TRANSITIONS, CapabilityTier, EvidenceKind
from .forms import (
    AcceptInviteForm,
    CorrectiveActionForm,
    EightySixForm,
    EvidenceForm,
    IncidentForm,
    InviteForm,
    LaborIntegrationForm,
    ManagerLogForm,
    NotificationPreferenceForm,
    ReasonForm,
    ShiftActionForm,
    SimulatedCardForm,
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
from .entitlement import SubscriptionBlocked, entitled_locations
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

logger = logging.getLogger(__name__)


class RateLimitedLoginView(LoginView):
    """Django's login view with brute-force rate limiting on the POST."""

    template_name = "shifts/login.html"

    @method_decorator(rate_limit("login", limit=10, window=300))
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class RateLimitedPasswordResetView(PasswordResetView):
    """Password-reset request form with the same IP throttle as login."""

    @method_decorator(rate_limit("password_reset", limit=5, window=300))
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class RateLimitedPasswordResetConfirmView(PasswordResetConfirmView):
    """Throttle reset-confirm POSTs to slow token-guessing against a uid."""

    @method_decorator(rate_limit("password_reset_confirm", limit=20, window=300))
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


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
        except SubscriptionBlocked as exc:
            messages.warning(request, str(exc) or "Subscription inactive.")
            from .entitlement import subscription_for

            org = getattr(exc, "organization", None)
            location = None
            location_id = getattr(request, "shift_os_location_id", None)
            if location_id:
                location = Location.objects.filter(pk=location_id).select_related("organization").first()
                if org is None and location is not None:
                    org = location.organization
            is_owner = bool(org and _user_owns_organization(request.user, org))
            return render(
                request,
                "shifts/paywall.html",
                {
                    "location": location,
                    "organization": org,
                    "subscription": subscription_for(org) if org else None,
                    "is_owner": is_owner,
                },
            )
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


@rate_limit("signup", limit=5, window=3600)
def signup(request: HttpRequest) -> HttpResponse:
    """Public self-serve onboarding: stand up a restaurant and sign the owner in."""
    from django.contrib.auth import login

    from .forms import SignupForm
    from .services import signup_restaurant

    if request.user.is_authenticated:
        return redirect("shift_dashboard")
    form = SignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            owner, _org, _location = signup_restaurant(
                email=form.cleaned_data["email"],
                password=form.cleaned_data["password"],
                restaurant_name=form.cleaned_data["restaurant_name"],
                timezone_name=form.cleaned_data["timezone_name"],
                owner_name=form.cleaned_data.get("owner_name", ""),
                industry_pack=form.cleaned_data.get("industry_pack") or "default",
            )
        except DomainError as exc:
            form.add_error(None, str(exc))
        else:
            login(request, owner)
            messages.success(request, "Welcome! Your free trial has started.")
            return redirect("shift_dashboard")
    return render(
        request, "shifts/signup.html",
        {"form": form, "trial_days": settings.BILLING_TRIAL_DAYS},
    )


def terms(request: HttpRequest) -> HttpResponse:
    """Public terms of service page (referenced from signup)."""
    return render(request, "shifts/terms.html")


def privacy(request: HttpRequest) -> HttpResponse:
    """Public privacy policy, including the third-party data-processor disclosure."""
    return render(request, "shifts/privacy.html")


def healthz(request: HttpRequest) -> HttpResponse:
    """Liveness: the process is up and can serve. No dependencies touched, so a
    slow database never fails the liveness probe and triggers a needless restart."""
    return HttpResponse("ok", content_type="text/plain")


def readyz(request: HttpRequest) -> JsonResponse:
    """Readiness: can we actually serve traffic? Checks the database round-trip.
    503 (not 200) when a dependency is down so a load balancer stops routing."""
    from django.db import connection

    checks = {}
    ok = True
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001 - report, don't raise, on a probe
        checks["database"] = f"error: {exc.__class__.__name__}"
        ok = False
    return JsonResponse({"status": "ok" if ok else "error", "checks": checks},
                        status=200 if ok else 503)


@login_required
@_guard_domain_errors
def tenant_export(request: HttpRequest) -> HttpResponse:
    """Owner-only GDPR/CCPA data-portability download of the org's records."""
    from django.core.serializers.json import DjangoJSONEncoder

    from .services import export_tenant

    org = _resolve_owned_organization(request)
    if org is None:
        raise Http404
    response = JsonResponse(export_tenant(org), encoder=DjangoJSONEncoder, json_dumps_params={"indent": 2})
    response["Content-Disposition"] = f'attachment; filename="shiftos-export-{org.id}.json"'
    return response


@login_required
@require_POST
@_guard_domain_errors
def tenant_erase_request(request: HttpRequest) -> HttpResponse:
    """Owner-initiated erasure request (hard delete is CLI-only)."""
    from .services import request_tenant_erasure

    org = _resolve_owned_organization(request)
    if org is None:
        raise Http404
    request_tenant_erasure(
        org, actor=request.user, reason=(request.POST.get("reason") or "").strip()
    )
    messages.success(
        request,
        "Erasure request submitted. We will permanently delete this organization's "
        "data after verification.",
    )
    return redirect("billing")


@login_required
@_guard_domain_errors
def evidence_file(request: HttpRequest, evidence_id: int) -> HttpResponse:
    """Serve an evidence photo through an access-controlled path.

    Evidence is customer content; it must never be reachable from a public media
    mount. Only a member of the evidence's location may fetch it, and the bytes
    are streamed from storage rather than exposing ``file.url``."""
    from django.http import FileResponse

    from .models import EvidenceArtifact

    artifact = get_object_or_404(
        EvidenceArtifact.objects.select_related("location"), pk=evidence_id
    )
    require_member(request.user, artifact.location)  # NotAMember -> 404 via guard
    if not artifact.file:
        raise Http404
    return FileResponse(
        artifact.file.open("rb"),
        content_type=artifact.content_type or "application/octet-stream",
    )


def _resolve_invite_token(request: HttpRequest, token: str) -> str | None:
    """Build a full ``prefix.secret`` from path + body/query.

    Path carries only the opaque prefix (so access logs do not store the
    secret). Legacy links that still embed ``prefix.secret`` in the path keep
    working. Fresh emails put the secret in ``?k=`` (GET form populate) or the
    POST body field ``k``.
    """
    if "." in token:
        return token
    secret = (request.POST.get("k") or request.GET.get("k") or "").strip()
    if not secret:
        return None
    return f"{token}.{secret}"


@rate_limit("invite_accept", limit=20, window=3600)
def accept_invite(request: HttpRequest, token: str) -> HttpResponse:
    """Public invitation-acceptance flow. New users set a password here; an
    existing user must prove control of the invited email (authenticated
    session) before membership is attached."""
    from django.contrib.auth import get_user_model, login
    from django.urls import reverse

    from .models import Invitation
    from .services import accept_invitation

    raw = _resolve_invite_token(request, token)
    invitation = Invitation.lookup_raw(raw) if raw else None
    if invitation is None and "." not in token and request.method == "GET":
        # Prefix-only GET without secret: show invalid rather than leaking
        # whether the prefix exists.
        pending = Invitation.objects.filter(token_prefix=token).first()
        if pending is not None and pending.is_pending and not request.GET.get("k"):
            return render(
                request,
                "shifts/accept_invite.html",
                {"invalid": True, "need_secret": True},
                status=400,
            )
    if invitation is None or not invitation.is_pending:
        return render(request, "shifts/accept_invite.html", {"invalid": True}, status=410)

    existing = get_user_model().objects.filter(email__iexact=invitation.email).exists()
    form = AcceptInviteForm(request.POST or None)
    prefix = invitation.token_prefix
    secret = raw.partition(".")[2] if raw and "." in raw else ""

    if existing and request.method == "POST":
        user = request.user
        if not user.is_authenticated:
            messages.info(request, "Sign in with the invited email to accept this invitation.")
            return redirect(f"{reverse('login')}?next={request.get_full_path()}")
        if (user.email or "").lower() != invitation.email.lower():
            form = AcceptInviteForm()
            form.add_error(
                None,
                "Sign in as the invited email address to accept this invitation.",
            )
            return render(
                request,
                "shifts/accept_invite.html",
                {
                    "invitation": invitation,
                    "existing": existing,
                    "form": form,
                    "invite_prefix": prefix,
                    "invite_secret": secret,
                },
                status=403,
            )

    if request.method == "POST" and (existing or form.is_valid()):
        try:
            user = accept_invitation(
                token=raw,
                password="" if existing else form.cleaned_data["password"],
                name="" if existing else form.cleaned_data.get("name", ""),
            )
        except DomainError as exc:
            form.add_error(None, str(exc))
        else:
            login(request, user)
            messages.success(request, f"You've joined {invitation.location.name}.")
            return redirect("shift_dashboard")
    return render(
        request,
        "shifts/accept_invite.html",
        {
            "invitation": invitation,
            "existing": existing,
            "form": form,
            "invite_prefix": prefix,
            "invite_secret": secret,
        },
    )


def _owned_organizations(user):
    """Organizations the user owns via location or org membership.

    Region/SUPPORT grants do not confer org-owner powers (billing, GDPR export,
    erasure) — those stay limited to explicit OWNER memberships.
    """
    from .models import Organization, OrganizationMembership

    org_ids: set[int] = set(
        Location.objects.filter(
            memberships__user=user,
            memberships__is_active=True,
            memberships__capability_tier__gte=CapabilityTier.OWNER,
        ).values_list("organization_id", flat=True)
    )
    org_ids.update(
        OrganizationMembership.objects.filter(
            user=user, is_active=True, capability_tier__gte=CapabilityTier.OWNER
        ).values_list("organization_id", flat=True)
    )
    if not org_ids:
        return []
    return list(Organization.objects.filter(pk__in=org_ids).order_by("name"))


def _user_owns_organization(user, organization) -> bool:
    if organization is None:
        return False
    return any(o.pk == organization.pk for o in _owned_organizations(user))


def _owned_organization(user, organization_id=None):
    """Resolve a single owned organization, or None if ambiguous/missing.

    When ``organization_id`` is given, return that org only if the user owns it.
    When omitted, return the sole owned org, or None if the user owns zero or
    more than one (callers must force an explicit pick).
    """
    orgs = _owned_organizations(user)
    if organization_id is not None:
        try:
            wanted = int(organization_id)
        except (TypeError, ValueError):
            return None
        for org in orgs:
            if org.pk == wanted:
                return org
        return None
    if len(orgs) == 1:
        return orgs[0]
    return None


def _resolve_owned_organization(request):
    """Pick the owned org from query/POST, or the sole ownership."""
    raw = request.POST.get("organization_id") or request.GET.get("organization")
    return _owned_organization(request.user, organization_id=raw or None)


@login_required
@_guard_domain_errors
def billing(request: HttpRequest) -> HttpResponse:
    from .billing import uses_fake_gateway
    from .models import Plan
    from .services import (
        available_plans,
        billable_seats,
        subscription_amount_cents,
        subscription_for,
    )

    owned = _owned_organizations(request.user)
    if not owned:
        raise Http404
    org = _resolve_owned_organization(request)
    if org is None and len(owned) > 1:
        return render(
            request,
            "shifts/billing.html",
            {
                "organizations": owned,
                "organization": None,
                "subscription": None,
                "plans": available_plans(),
                "billing_uses_fake": uses_fake_gateway(),
                "price_display": settings.BILLING_PRICE_DISPLAY,
            },
        )
    if org is None:
        org = owned[0]
    subscription = subscription_for(org)
    current_plan = subscription.plan_detail() if subscription else None
    if current_plan is None:
        current_plan = Plan.objects.filter(code="pro", is_active=True).first()
    price_display = (
        current_plan.base_price_display
        if current_plan is not None
        else settings.BILLING_PRICE_DISPLAY
    )
    context = {
        "organization": org,
        "organizations": owned,
        "subscription": subscription,
        "price_display": price_display,
        "plans": available_plans(),
        "billing_uses_fake": uses_fake_gateway(),
    }
    if subscription is not None:
        amount_cents = subscription_amount_cents(subscription)
        context.update(
            {
                "seats": billable_seats(org),
                "amount_display": f"${amount_cents / 100:.2f}",
                "current_plan": subscription.plan_detail(),
                "invoices": subscription.invoices.all()[:10],
            }
        )
    return render(request, "shifts/billing.html", context)


@login_required
@_guard_domain_errors
@rate_limit("payment", limit=15, window=3600)
def billing_payment(request: HttpRequest) -> HttpResponse:
    """Simulated card entry that collects payment and activates immediately.

    FakeGateway only — Stripe collects via hosted Checkout.
    """
    from .billing import BillingError, uses_fake_gateway
    from .services import pay_now, start_subscription_trial, subscription_for

    if not uses_fake_gateway():
        return redirect("billing_checkout")

    org = _resolve_owned_organization(request)
    if org is None:
        raise Http404
    subscription = subscription_for(org) or start_subscription_trial(
        org, email=request.user.email or request.user.username, actor=request.user
    )
    form = SimulatedCardForm(request.POST or None)
    billing_url = f"{reverse('billing')}?organization={org.pk}"
    payment_url = f"{reverse('billing_payment')}?organization={org.pk}"
    if request.method == "POST" and form.is_valid():
        try:
            invoice = pay_now(
                subscription, card_number=form.cleaned_data["card_number"], actor=request.user
            )
        except BillingError as exc:
            form.add_error("card_number", str(exc))
        else:
            from .enums import InvoiceStatus

            if invoice is not None and invoice.status == InvoiceStatus.PAID:
                messages.success(request, "Payment received. Subscription active.")
                return redirect(billing_url)
            reason = (
                invoice.payments.first().failure_reason
                if invoice is not None and invoice.payments.exists()
                else ""
            )
            messages.error(request, f"Card declined ({reason.replace('_', ' ')}). Try another card.")
            return redirect(payment_url)
    return render(
        request,
        "shifts/billing_payment.html",
        {
            "organization": org,
            "subscription": subscription,
            "form": form,
            "price_display": settings.BILLING_PRICE_DISPLAY,
        },
    )


@login_required
@require_POST
@_guard_domain_errors
def billing_change_plan(request: HttpRequest) -> HttpResponse:
    from .services import change_plan, subscription_for

    org = _resolve_owned_organization(request)
    subscription = subscription_for(org) if org else None
    if subscription is None:
        raise Http404
    change_plan(subscription, plan_code=request.POST.get("plan_code", ""), actor=request.user)
    messages.success(request, "Plan updated.")
    return redirect(f"{reverse('billing')}?organization={org.pk}")


@login_required
@_guard_domain_errors
def billing_checkout(request: HttpRequest) -> HttpResponse:
    """Start hosted checkout (Stripe) or the fake success URL.

    Accepts GET so the billing CTA can link here when the PAN form is disabled.
    """
    from .services import create_billing_checkout, start_subscription_trial, subscription_for

    org = _resolve_owned_organization(request)
    if org is None:
        raise Http404
    sub = subscription_for(org) or start_subscription_trial(
        org, email=request.user.email or f"{request.user.username}", actor=request.user
    )
    success = f"{reverse('billing_success')}?organization={org.pk}"
    cancel = f"{reverse('billing')}?organization={org.pk}"
    url = create_billing_checkout(
        sub,
        success_url=request.build_absolute_uri(success),
        cancel_url=request.build_absolute_uri(cancel),
    )
    return redirect(url)


@login_required
@_guard_domain_errors
def billing_success(request: HttpRequest) -> HttpResponse:
    from .billing import uses_fake_gateway
    from .services import activate_subscription, subscription_for

    org = _resolve_owned_organization(request)
    sub = subscription_for(org) if org else None
    if sub is not None and uses_fake_gateway():
        # Fake gateway has no async webhook; activate on return. Stripe
        # activation is webhook-only — never trust the success redirect alone.
        activate_subscription(sub, actor=request.user)
        messages.success(request, "Subscription active. Thank you!")
    elif sub is not None:
        messages.success(
            request,
            "Thanks — payment is confirming. Access unlocks once the provider confirms.",
        )
    if org is not None:
        return redirect(f"{reverse('billing')}?organization={org.pk}")
    return redirect("billing")


@login_required
@require_POST
@_guard_domain_errors
def billing_cancel(request: HttpRequest) -> HttpResponse:
    from .services import cancel_subscription, subscription_for

    org = _resolve_owned_organization(request)
    sub = subscription_for(org) if org else None
    if sub is not None:
        cancel_subscription(sub, actor=request.user)
        messages.info(request, "Subscription canceled.")
    if org is not None:
        return redirect(f"{reverse('billing')}?organization={org.pk}")
    return redirect("billing")


@csrf_exempt
@require_POST
@rate_limit("billing_webhook", limit=120, window=60, methods=("POST",))
def billing_webhook(request: HttpRequest) -> HttpResponse:
    """Receive gateway (Stripe/Fake) events. Public, signature-verified."""
    from .billing import BillingError, get_gateway
    from .services import apply_billing_event

    max_bytes = int(getattr(settings, "BILLING_WEBHOOK_MAX_BYTES", 262_144))
    if len(request.body) > max_bytes:
        return HttpResponse("Payload too large.", status=413)
    try:
        event = get_gateway().parse_webhook(
            body=request.body, signature=request.headers.get("X-Signature", "")
            or request.META.get("HTTP_STRIPE_SIGNATURE", ""),
        )
        record = apply_billing_event(event)
    except BillingError as exc:
        return HttpResponse(str(exc), status=400)
    # Unresolved status-changing events must not be ACKed — Stripe will not
    # redeliver after HTTP 200, which permanently drops the update.
    if record is not None and not getattr(record, "processed", True):
        return HttpResponse("Event not yet applicable; retry.", status=503)
    return HttpResponse(status=200)


@login_required
@_guard_domain_errors
def shift_dashboard(request: HttpRequest, location_id=None) -> HttpResponse:
    from .services import subscription_for

    location = _active_location(request.user, location_id)
    if location is None:
        return render(request, "shifts/no_access.html")
    try:
        require_member(request.user, location)
    except SubscriptionBlocked:
        subscription = subscription_for(location.organization)
        return render(
            request,
            "shifts/paywall.html",
            {
                "location": location,
                "organization": location.organization,
                "subscription": subscription,
                "is_owner": _user_owns_organization(request.user, location.organization),
            },
        )
    from .services import covers_snapshot_for, on_duty_for

    subscription = subscription_for(location.organization)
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
            "subscription": subscription,
            "on_duty": on_duty_for(location),
            "covers": covers_snapshot_for(location),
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
    from .models import IntegrationConnection

    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    packet = getattr(shift, "handoff_packet", None)
    integration = IntegrationConnection.objects.filter(
        location=shift.location, provider="webhook"
    ).first()
    webhook_url = (integration.config or {}).get("url", "") if integration else ""
    return render(
        request,
        "shifts/handoff.html",
        {
            "shift": shift,
            "packet": packet,
            "webhook_integration_url": webhook_url,
        },
    )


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
@rate_limit("ai_summary", limit=30, window=3600, by="user")
def handoff_summary(request: HttpRequest, shift_id: int) -> HttpResponse:
    """Generate (or regenerate) the AI briefing for a frozen handoff packet."""
    from .ai import AISummaryError
    from .services import generate_handoff_summary

    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    packet = getattr(shift, "handoff_packet", None)
    if packet is None:
        messages.error(request, "Freeze the packet before generating a summary.")
    else:
        try:
            generate_handoff_summary(packet, actor=request.user, force=True)
        except AISummaryError:
            # A provider outage must not 500 the page; the packet is unchanged.
            logger.exception("AI summary generation failed for packet %s", packet.pk)
            messages.error(request, "The summary service is unavailable right now. Try again later.")
        else:
            messages.success(request, "Summary generated.")
    return redirect("handoff_preview", shift_id=shift.pk)


@login_required
@require_POST
@_guard_domain_errors
def send_handoff(request: HttpRequest, shift_id: int) -> HttpResponse:
    from .enums import DispatchChannel, IntegrationStatus
    from .models import IntegrationConnection

    shift = get_object_or_404(Shift.objects.select_related("location"), pk=shift_id)
    _remember_location(request, shift)
    require_tier(request.user, shift.location, CapabilityTier.MANAGER)
    packet = getattr(shift, "handoff_packet", None)
    if packet is None:
        raise DomainError("Freeze the handoff packet before sending it.")
    channel = (request.POST.get("channel") or DispatchChannel.EMAIL).strip()
    if channel == DispatchChannel.WEBHOOK:
        # Never trust POST recipient for webhooks — managers could exfiltrate
        # the handoff snapshot to an attacker-controlled URL.
        integration = IntegrationConnection.objects.filter(
            location=shift.location,
            provider="webhook",
            status=IntegrationStatus.CONFIGURED,
        ).first()
        recipient = ((integration.config or {}).get("url") or "").strip() if integration else ""
        if not recipient:
            raise DomainError("Configure a webhook integration URL before sending.")
        queue_handoff_dispatch(
            packet=packet, recipient=recipient, channel=DispatchChannel.WEBHOOK, actor=request.user
        )
        messages.success(request, "Handoff webhook queued.")
    else:
        recipient = (request.POST.get("recipient") or "").strip()
        if not recipient:
            raise DomainError("A recipient is required.")
        queue_handoff_dispatch(
            packet=packet, recipient=recipient, channel=DispatchChannel.EMAIL, actor=request.user
        )
        messages.success(request, f"Handoff queued for {recipient}.")
    return redirect("handoff_preview", shift_id=shift.pk)


@login_required
@require_POST
@_guard_domain_errors
def read_notifications(request: HttpRequest, location_id: int) -> HttpResponse:
    location = get_object_or_404(entitled_locations(request.user), pk=location_id)
    require_member(request.user, location)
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
    recent rollouts. Org-level, so it spans the viewer's entitled orgs."""
    org_ids = list(
        entitled_locations(request.user).values_list("organization_id", flat=True).distinct()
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
    org_ids = entitled_locations(request.user).values_list("organization_id", flat=True)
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
    org_ids = entitled_locations(request.user).values_list("organization_id", flat=True)
    rollout = get_object_or_404(
        TemplateRollout.objects.filter(organization_id__in=org_ids)
        .select_related("source_version", "region", "initiated_by")
        .prefetch_related("targets__location"),
        pk=rollout_id,
    )
    return render(request, "shifts/rollout_detail.html", {"rollout": rollout})


@login_required
@_guard_domain_errors
def certifications(request: HttpRequest, location_id: int) -> HttpResponse:
    """Manager view of a location's team certifications, gaps, and a record form."""
    from django.contrib.auth import get_user_model

    from .models import Certification, CertificationType
    from .selectors import certification_gaps

    location = get_object_or_404(accessible_locations(request.user), pk=location_id)
    require_tier(request.user, location, CapabilityTier.MANAGER)
    org = location.organization
    members = (
        get_user_model()
        .objects.filter(memberships__location=location, memberships__is_active=True)
        .distinct()
        .order_by("username")
    )
    context = {
        "location": location,
        "cert_types": CertificationType.objects.filter(organization=org, is_active=True),
        "members": members,
        "certs": (
            Certification.objects.filter(organization=org, user__in=members)
            .select_related("user", "certification_type")
            .order_by("-issued_at")[:100]
        ),
        "gaps": certification_gaps(location),
    }
    return render(request, "shifts/certifications.html", context)


@login_required
def notification_settings(request: HttpRequest) -> HttpResponse:
    """Per-user delivery preferences: digest, email, SMS, and push."""
    from .services import notification_preference_for

    preference = notification_preference_for(request.user)
    if request.method == "POST":
        form = NotificationPreferenceForm(request.POST, instance=preference)
        if form.is_valid():
            form.save()
            return redirect("notification_settings")
    else:
        form = NotificationPreferenceForm(instance=preference)
    return render(
        request,
        "shifts/settings_notifications.html",
        {
            "form": form,
            "vapid_public_key": getattr(settings, "WEB_PUSH_VAPID_PUBLIC_KEY", ""),
        },
    )


@login_required
@_guard_domain_errors
def integrations(request: HttpRequest, location_id=None) -> HttpResponse:
    """Connect labor schedulers (7shifts / HotSchedules / Sling / When I Work)."""
    from .labor import PROVIDER_LABELS
    from .models import IntegrationConnection
    from .services import sync_labor_roster, upsert_integration

    location = _active_location(request.user, location_id)
    if location is None:
        return render(request, "shifts/no_access.html")
    require_tier(request.user, location, CapabilityTier.MANAGER)
    form = LaborIntegrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        provider = form.cleaned_data["provider"]
        config_key = {
            "seven_shifts": "company_id",
            "hotschedules": "store_id",
            "sling": "organization_id",
            "wheniwork": "location_id",
        }.get(provider, "external_id")
        config = {}
        if form.cleaned_data.get("company_id"):
            config[config_key] = form.cleaned_data["company_id"].strip()
        upsert_integration(
            location=location,
            actor=request.user,
            provider=provider,
            config=config,
            secrets={"api_key": form.cleaned_data["api_key"]},
        )
        try:
            result = sync_labor_roster(
                location=location, actor=request.user, provider=provider
            )
            messages.success(
                request,
                f"Connected {PROVIDER_LABELS.get(provider, provider)} "
                f"({result['count']} on-duty slots).",
            )
        except DomainError as exc:
            messages.warning(request, f"Saved credentials; sync failed: {exc}")
        return redirect("integrations_location", location_id=location.id)
    connections = list(
        IntegrationConnection.objects.filter(location=location).order_by("provider")
    )
    for conn in connections:
        conn.label = PROVIDER_LABELS.get(conn.provider, conn.provider)
    return render(
        request,
        "shifts/integrations.html",
        {
            "location": location,
            "form": form,
            "connections": connections,
        },
    )


@login_required
@require_POST
@_guard_domain_errors
def integrations_sync(request: HttpRequest, location_id: int, provider: str) -> HttpResponse:
    from .services import sync_labor_roster

    location = get_object_or_404(accessible_locations(request.user), pk=location_id)
    require_tier(request.user, location, CapabilityTier.MANAGER)
    result = sync_labor_roster(location=location, actor=request.user, provider=provider)
    messages.success(request, f"Synced {result['count']} roster slots from {provider}.")
    return redirect("integrations_location", location_id=location.id)


@login_required
@require_POST
@_guard_domain_errors
def integrations_disconnect(
    request: HttpRequest, location_id: int, connection_id: int
) -> HttpResponse:
    from .models import IntegrationConnection
    from .services import disconnect_integration

    location = get_object_or_404(accessible_locations(request.user), pk=location_id)
    require_tier(request.user, location, CapabilityTier.MANAGER)
    conn = get_object_or_404(IntegrationConnection, pk=connection_id, location=location)
    provider = disconnect_integration(location=location, actor=request.user, connection=conn)
    messages.success(request, f"Disconnected {provider}.")
    return redirect("integrations_location", location_id=location.id)


@login_required
@_guard_domain_errors
def region_rollup(request: HttpRequest) -> HttpResponse:
    """Multi-location compliance rollup for area managers / owners.

    Scores up to ROLLUP_SCORE_LIMIT entitled sites, then returns the worst
    ROLLUP_RESULT_LIMIT by compliance (score-then-cap — not alphabetical truncation).
    """
    from .analytics import ROLLUP_RESULT_LIMIT, ROLLUP_SCORE_LIMIT

    locations = list(entitled_locations(request.user)[:ROLLUP_SCORE_LIMIT])
    if not locations:
        return render(request, "shifts/no_access.html")
    cards = rollup(locations, window=Window.trailing(days=DEFAULT_WINDOW_DAYS))
    return render(
        request,
        "shifts/region_rollup.html",
        {
            "cards": cards,
            "window_days": DEFAULT_WINDOW_DAYS,
            "locations": locations,
            "rollup_cap": ROLLUP_RESULT_LIMIT,
            "scored_locations": len(locations),
        },
    )


@login_required
@_guard_domain_errors
def team(request: HttpRequest, location_id=None) -> HttpResponse:
    """Team roster + pending invitations for managers. Send new invites here."""
    from .models import Invitation, Membership

    location = _active_location(request.user, location_id)
    if location is None:
        return render(request, "shifts/no_access.html")
    require_tier(request.user, location, CapabilityTier.MANAGER)
    members = (
        Membership.objects.filter(location=location, is_active=True)
        .select_related("user")
        .order_by("-capability_tier", "user__username")
    )
    invitations = Invitation.objects.filter(
        location=location, accepted_at__isnull=True, revoked_at__isnull=True
    ).order_by("-created_at")
    return render(
        request,
        "shifts/team.html",
        {
            "location": location,
            "members": members,
            "invitations": [inv for inv in invitations if not inv.is_expired()],
            "form": InviteForm(),
        },
    )


@login_required
@require_POST
@rate_limit("team_invite", limit=30, window=3600, by="user")
@_guard_domain_errors
def team_invite(request: HttpRequest, location_id: int) -> HttpResponse:
    from .services import invite_teammate

    location = get_object_or_404(Location, pk=location_id)
    form = InviteForm(request.POST)
    if form.is_valid():
        invite_teammate(
            location=location,
            email=form.cleaned_data["email"],
            tier=form.cleaned_data["capability_tier"],
            actor=request.user,
        )
        messages.success(request, f"Invitation sent to {form.cleaned_data['email']}.")
    else:
        messages.error(request, "Enter a valid email and role.")
    return redirect("team_location", location_id=location.id)


@login_required
@require_POST
@_guard_domain_errors
def team_offboard(request: HttpRequest, membership_id: int) -> HttpResponse:
    from .models import Membership
    from .services import offboard_member

    membership = get_object_or_404(
        Membership.objects.select_related("location", "user"), pk=membership_id
    )
    _remember_location(request, membership)
    require_tier(request.user, membership.location, CapabilityTier.MANAGER)
    offboard_member(membership, actor=request.user)
    messages.success(request, f"Offboarded {membership.user.get_username()}.")
    return redirect("team_location", location_id=membership.location_id)


@login_required
@require_POST
@_guard_domain_errors
def invite_revoke(request: HttpRequest, invite_id: int) -> HttpResponse:
    from .models import Invitation
    from .services import revoke_invitation

    invitation = get_object_or_404(Invitation, pk=invite_id)
    location_id = invitation.location_id
    revoke_invitation(invitation, actor=request.user)
    messages.info(request, "Invitation revoked.")
    return redirect("team_location", location_id=location_id)


@login_required
@_guard_domain_errors
def setup(request: HttpRequest, location_id=None) -> HttpResponse:
    """Guided-setup checklist for a new restaurant."""
    from .services import setup_progress

    location = _active_location(request.user, location_id)
    if location is None:
        return render(request, "shifts/no_access.html")
    require_member(request.user, location)
    return render(
        request,
        "shifts/setup.html",
        {"location": location, "progress": setup_progress(location)},
    )


@login_required
@require_POST
@_guard_domain_errors
def certification_record(request: HttpRequest, location_id: int) -> HttpResponse:
    from django.contrib.auth import get_user_model
    from django.utils.dateparse import parse_date

    from .models import CertificationType
    from .services import record_certification

    location = get_object_or_404(accessible_locations(request.user), pk=location_id)
    request.shift_os_location_id = location.pk
    org = location.organization
    cert_type = get_object_or_404(
        CertificationType.objects.filter(organization=org), pk=request.POST.get("certification_type")
    )
    holder = get_object_or_404(
        get_user_model().objects.filter(
            memberships__location__organization=org, memberships__is_active=True
        ).distinct(),
        pk=request.POST.get("user"),
    )
    issued = parse_date(request.POST.get("issued_at", "")) or timezone.localdate()
    record_certification(
        organization=org,
        actor=request.user,
        user=holder,
        certification_type=cert_type,
        issued_at=issued,
        reference=request.POST.get("reference", ""),
        file=request.FILES.get("file"),
    )
    messages.success(request, "Certification recorded.")
    return redirect("certifications", location_id=location.pk)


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
    location = get_object_or_404(entitled_locations(request.user), pk=location_id)
    require_tier(request.user, location, CapabilityTier.MANAGER)
    try:
        days = max(1, min(int(request.GET.get("days", DEFAULT_WINDOW_DAYS)), 366))
    except ValueError:
        days = DEFAULT_WINDOW_DAYS
    from .analytics import ROLLUP_SCORE_LIMIT

    window = Window.trailing(days=days)
    context = {
        "location": location,
        "days": days,
        "card": location_scorecard(location, window=window),
        "rollup": rollup(
            list(entitled_locations(request.user)[:ROLLUP_SCORE_LIMIT]),
            window=window,
        ),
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
