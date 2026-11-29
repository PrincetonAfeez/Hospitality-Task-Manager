from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_field,
    extend_schema_view,
)
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler

from .enums import (
    OPEN_CAPA_STATES,
    ApiScope,
    CapabilityTier,
    CorrectiveActionKind,
    Priority,
    RolloutScope,
    RunState,
)
from .models import (
    ApiToken,
    Certification,
    CertificationType,
    CorrectiveAction,
    DomainError,
    ExportRun,
    IntegrationConnection,
    LibraryTemplateVersion,
    Location,
    ManagerLogEntry,
    Notification,
    Region,
    Shift,
    TaskInstance,
    TemplateRollout,
    TemplateRolloutTarget,
)
from .analytics import DEFAULT_WINDOW_DAYS, Window, location_scorecard, rollup
from .entitlement import SubscriptionBlocked, entitled_locations
from .policies import (
    InsufficientTier,
    NotAMember,
    can_manage,
    require_member,
    require_tier,
    station_ids_for,
)
from .selectors import current_shift_for, dashboard_context, visible_tasks_for
from .services import (
    assign_corrective_action,
    cancel_corrective_action,
    complete_task,
    create_log_entry,
    mark_notifications_read,
    raise_corrective_action,
    record_certification,
    register_push_subscription,
    reopen_task,
    replay_offline_mutation,
    request_export,
    request_template_rollout,
    resolve_corrective_action,
    resolve_log_entry,
    revoke_certification,
    skip_task,
    start_corrective_action,
    start_task,
    verify_corrective_action,
    verify_task,
)


def shift_os_exception_handler(exc, context):
    """Translate domain exceptions into HTTP instead of 500s.

    NotAMember and InsufficientTier are plain Python exceptions that DRF has no
    mapping for, so every authorization failure in the API surfaced as a 500 --
    which also meant a non-member could distinguish "exists" from "doesn't" by
    the error alone.
    """
    from rest_framework.exceptions import APIException

    if isinstance(exc, SubscriptionBlocked):
        class PaymentRequired(APIException):
            status_code = 402
            default_detail = "Subscription inactive."
            default_code = "subscription_inactive"

        exc = PaymentRequired(str(exc) or "Subscription inactive.")
    elif isinstance(exc, NotAMember):
        exc = NotFound()
    elif isinstance(exc, (InsufficientTier, PermissionDenied)):
        exc = DRFPermissionDenied(str(exc) or None)
    elif isinstance(exc, DomainError):
        exc = DRFValidationError({"detail": str(exc)})
    elif isinstance(exc, DjangoValidationError):
        exc = DRFValidationError({"detail": list(exc.messages)})
    return exception_handler(exc, context)


def scoped_locations(request, *, for_write: bool = False):
    """Locations visible to this request: ∩ ApiToken location binding.

    Reads use entitled locations (blocked orgs hidden → 404 on list/retrieve).
    Writes use all accessible locations so ``require_member`` / entitlement can
    return a real HTTP 402 instead of a misleading 404.
    """
    if for_write:
        from .policies import accessible_locations

        qs = accessible_locations(request.user).select_related("organization")
    else:
        qs = entitled_locations(request.user)
    token = getattr(request, "auth", None)
    if isinstance(token, ApiToken):
        qs = qs.filter(pk=token.location_id)
    return qs


def _api_token(request) -> ApiToken | None:
    token = getattr(request, "auth", None)
    return token if isinstance(token, ApiToken) else None


def _station_visible_tasks(user, locations):
    """Apply the same station scoping as ``visible_tasks_for`` across locations."""
    from django.db.models import Q

    locations = list(locations)
    if not locations:
        return TaskInstance.objects.none()
    managed_ids = [loc.id for loc in locations if can_manage(user, loc)]
    q = Q(location_id__in=managed_ids) if managed_ids else Q(pk__in=[])
    for loc in locations:
        if loc.id in managed_ids:
            continue
        station_ids = station_ids_for(user, loc)
        if not station_ids:
            q |= Q(location=loc, stations__isnull=True)
        else:
            q |= Q(location=loc) & (Q(stations__isnull=True) | Q(stations__id__in=station_ids))
    return (
        TaskInstance.objects.filter(q)
        .select_related("shift", "location")
        .prefetch_related("stations")
        .distinct()
    )


class HasScope(IsAuthenticated):
    """Enforce ApiToken scopes. Session auth is unscoped by design."""

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        token = request.auth
        if not isinstance(token, ApiToken):
            return True
        required = getattr(view, "required_scope_map", {}).get(
            "write" if request.method not in ("GET", "HEAD", "OPTIONS") else "read"
        )
        return required is None or token.has_scope(required)


# --- Serializers ------------------------------------------------------------


class LocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Location
        fields = ["id", "name", "timezone", "business_day_cutoff"]


class ShiftSerializer(serializers.ModelSerializer):
    location = LocationSerializer(read_only=True)
    # Derived from utc_start/utc_end; the DB no longer stores a duplicate
    # "local" instant that was identical to the UTC one.
    local_start = serializers.DateTimeField(read_only=True)
    local_end = serializers.DateTimeField(read_only=True)

    class Meta:
        model = Shift
        fields = [
            "id",
            "location",
            "business_date",
            "kind",
            "state",
            "utc_start",
            "utc_end",
            "local_start",
            "local_end",
        ]


class TaskSerializer(serializers.ModelSerializer):
    stations = serializers.StringRelatedField(many=True)

    class Meta:
        model = TaskInstance
        fields = [
            "id",
            "shift_id",
            "title",
            "phase",
            "stations",
            "due_at",
            "evidence_kinds",
            "requires_verification",
            "blocks_phase_exit",
            "priority",
            "state",
            "was_late",
            "completed_at",
            "verified_at",
        ]


class ManagerLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = ManagerLogEntry
        fields = [
            "id",
            "shift",
            "category",
            "severity",
            "body",
            "carry_forward",
            "state",
            "created_at",
        ]
        read_only_fields = ["id", "state", "created_at"]


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ["id", "verb", "object_type", "object_id", "message", "read_at", "created_at"]
        read_only_fields = fields


class ReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=3, max_length=240, trim_whitespace=True)


class PushSubscribeSerializer(serializers.Serializer):
    endpoint = serializers.URLField(max_length=500)
    p256dh = serializers.CharField(max_length=200)
    auth = serializers.CharField(max_length=100)
    user_agent = serializers.CharField(required=False, allow_blank=True, max_length=240)


# --- ViewSets ---------------------------------------------------------------


class LocationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LocationSerializer
    permission_classes = [HasScope]
    # Its own scope: gating locations behind tasks:read conflated two things.
    required_scope_map = {"read": ApiScope.READ_LOCATIONS}

    def get_queryset(self):
        return scoped_locations(self.request).order_by("-created_at")

    @action(detail=True, methods=["get"])
    def dashboard(self, request, pk=None):
        location = self.get_object()
        require_member(request.user, location)
        shift = current_shift_for(location)
        if shift is None:
            return Response({"location": LocationSerializer(location).data, "shift": None})
        context = dashboard_context(request.user, location, shift)
        return Response(
            {
                "location": LocationSerializer(location).data,
                "shift": ShiftSerializer(shift).data,
                "task_counts": context["task_counts"],
                "tasks": TaskSerializer(context["tasks"], many=True).data,
            }
        )


class TaskViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TaskSerializer
    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.READ_TASKS, "write": ApiScope.WRITE_TASKS}
    _write_actions = frozenset({"start", "complete", "verify", "skip", "reopen"})

    def get_queryset(self):
        for_write = getattr(self, "action", None) in self._write_actions
        locations = scoped_locations(self.request, for_write=for_write)
        shift_id = self.request.query_params.get("shift")
        if shift_id:
            # Scoped lookup: Shift.objects.get() here raised DoesNotExist (500)
            # for any id outside the caller's tenant.
            shift = get_object_or_404(
                Shift.objects.filter(location__in=locations),
                pk=shift_id,
            )
            require_member(self.request.user, shift.location)
            return visible_tasks_for(self.request.user, shift)
        # Without ?shift=, still honour station scoping — listing every task at
        # the location previously leaked other stations' work to floor staff.
        return _station_visible_tasks(self.request.user, locations)

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        task = self.get_object()
        require_member(request.user, task.location)
        task = start_task(task, actor=request.user)
        return Response(TaskSerializer(task).data)

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        task = self.get_object()
        require_member(request.user, task.location)
        task = complete_task(task, actor=request.user)
        return Response(TaskSerializer(task).data)

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        task = self.get_object()
        require_tier(request.user, task.location, CapabilityTier.MANAGER)
        task = verify_task(task, actor=request.user)
        return Response(TaskSerializer(task).data)

    @action(detail=True, methods=["post"])
    def skip(self, request, pk=None):
        task = self.get_object()
        require_member(request.user, task.location)
        payload = ReasonSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        task = skip_task(task, payload.validated_data["reason"], actor=request.user)
        return Response(TaskSerializer(task).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        task = self.get_object()
        payload = ReasonSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        task = reopen_task(task, payload.validated_data["reason"], actor=request.user)
        return Response(TaskSerializer(task).data)


class ManagerLogViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    """List/read/create only.

    A full ModelViewSet let any authenticated member of the location PATCH or
    DELETE anybody's entry straight past the service layer and the audit trail.
    Correcting an entry is a resolve-and-supersede operation, not an edit.
    """

    serializer_class = ManagerLogSerializer
    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.READ_LOG, "write": ApiScope.WRITE_LOG}

    def get_queryset(self):
        for_write = getattr(self, "action", None) in {"create", "resolve"}
        return (
            ManagerLogEntry.objects.filter(
                location__in=scoped_locations(self.request, for_write=for_write)
            )
            .select_related("author", "location")
            .order_by("-created_at")
        )

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shift = serializer.validated_data["shift"]
        # Shift PK alone is not enough: a location-bound token must not write
        # into another location the owner can also reach via session membership.
        get_object_or_404(scoped_locations(request, for_write=True), pk=shift.location_id)
        require_member(request.user, shift.location)
        entry = create_log_entry(
            shift=shift,
            actor=request.user,
            category=serializer.validated_data["category"],
            body=serializer.validated_data["body"],
            severity=serializer.validated_data["severity"],
            carry_forward=serializer.validated_data.get("carry_forward", False),
        )
        return Response(self.get_serializer(entry).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        entry = self.get_object()
        entry = resolve_log_entry(entry, actor=request.user)
        return Response(self.get_serializer(entry).data)


class NotificationViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Read and clear notifications.

    Scope-gated like every other token-reachable endpoint: bare IsAuthenticated
    let a tasks:read token read and clear a user's notifications.
    """

    serializer_class = NotificationSerializer
    permission_classes = [HasScope]
    required_scope_map = {
        "read": ApiScope.READ_NOTIFICATIONS,
        "write": ApiScope.WRITE_NOTIFICATIONS,
    }

    def get_queryset(self):
        qs = Notification.objects.filter(recipient=self.request.user)
        token = _api_token(self.request)
        if token is not None:
            qs = qs.filter(location_id=token.location_id)
        return qs.order_by("-created_at")

    @action(detail=False, methods=["post"])
    def read(self, request):
        ids = request.data.get("ids")
        token = _api_token(request)
        location = token.location if token is not None else None
        count = mark_notifications_read(request.user, ids=ids, location=location)
        return Response({"marked_read": count})

    @extend_schema(
        request=None,
        responses={201: OpenApiTypes.OBJECT},
        operation_id="notifications_push_subscribe",
    )
    @action(detail=False, methods=["post"], url_path="push-subscribe")
    def push_subscribe(self, request):
        """Register a browser Web Push subscription for the authenticated user."""
        payload = PushSubscribeSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        sub = register_push_subscription(
            user=request.user,
            endpoint=payload.validated_data["endpoint"],
            p256dh=payload.validated_data["p256dh"],
            auth=payload.validated_data["auth"],
            user_agent=payload.validated_data.get("user_agent")
            or request.META.get("HTTP_USER_AGENT", ""),
        )
        return Response({"id": sub.id, "endpoint": sub.endpoint}, status=status.HTTP_201_CREATED)


class ExportRunSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExportRun
        fields = [
            "id", "kind", "status", "params", "row_count",
            "error", "expires_at", "finished_at", "created_at",
        ]
        read_only_fields = [
            "id", "status", "row_count", "error", "expires_at", "finished_at", "created_at",
        ]


class ExportViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    """Request and poll CSV exports.

    Creation queues the work and returns 202 with a PENDING run: generating a
    year of audit trail inline would hold a worker until the caller timed out.
    Poll the run, then fetch `download` once it succeeds.
    """

    serializer_class = ExportRunSerializer
    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.READ_EXPORTS, "write": ApiScope.WRITE_EXPORTS}

    def get_queryset(self):
        return (
            ExportRun.objects.filter(location__in=scoped_locations(self.request))
            .select_related("location")
            .order_by("-created_at")
        )

    def create(self, request, *args, **kwargs):
        location = get_object_or_404(
            scoped_locations(request, for_write=True), pk=request.data.get("location")
        )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        run = request_export(
            location=location,
            actor=request.user,
            kind=serializer.validated_data["kind"],
            params=serializer.validated_data.get("params") or {},
        )
        return Response(self.get_serializer(run).data, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        run = self.get_object()
        if run.status != RunState.SUCCEEDED or not run.artifact:
            raise DRFValidationError({"detail": f"Export is {run.status}; nothing to download."})
        if run.expires_at and run.expires_at <= timezone.now():
            raise NotFound("This export has expired.")
        # Served through the app, not a public MEDIA url: exports carry a whole
        # tenant's audit trail and must stay behind authorization.
        response = FileResponse(
            run.artifact.open("rb"), as_attachment=True, filename=run.artifact.name.split("/")[-1]
        )
        return response


class OfflineMutationSerializer(serializers.Serializer):
    idempotency_key = serializers.CharField(max_length=120)
    action = serializers.ChoiceField(choices=["start", "complete", "skip"])
    task_id = serializers.IntegerField()
    location_id = serializers.IntegerField()
    captured_at = serializers.DateTimeField(required=False, allow_null=True)
    payload = serializers.DictField(required=False, default=dict)


class CorrectiveActionSerializer(serializers.ModelSerializer):
    is_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = CorrectiveAction
        fields = [
            "id", "location", "shift", "source", "source_type", "source_id",
            "kind", "severity", "title", "description", "state",
            "assigned_to", "due_at", "raised_by", "root_cause", "resolution_notes",
            "resolved_by", "resolved_at", "verified_by", "verified_at",
            "is_overdue", "created_at",
        ]
        read_only_fields = [
            "id", "location", "shift", "source", "source_type", "source_id", "state",
            "assigned_to", "raised_by", "root_cause", "resolution_notes",
            "resolved_by", "resolved_at", "verified_by", "verified_at",
            "is_overdue", "created_at",
        ]


class CorrectiveActionResolveSerializer(serializers.Serializer):
    root_cause = serializers.CharField(min_length=3, max_length=2000, trim_whitespace=True)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class CorrectiveActionViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    """Raise, assign, work, resolve and verify corrective actions.

    Incidents and standard misses auto-raise these; managers can also raise one
    by hand. Every transition is guarded and audited.
    """

    serializer_class = CorrectiveActionSerializer
    permission_classes = [HasScope]
    required_scope_map = {
        "read": ApiScope.READ_CORRECTIVE_ACTIONS,
        "write": ApiScope.WRITE_CORRECTIVE_ACTIONS,
    }

    _write_actions = frozenset(
        {"create", "assign", "start", "resolve", "verify", "cancel"}
    )

    def get_queryset(self):
        for_write = getattr(self, "action", None) in self._write_actions
        qs = CorrectiveAction.objects.filter(
            location__in=scoped_locations(self.request, for_write=for_write)
        ).select_related("location", "assigned_to", "raised_by", "resolved_by", "verified_by")
        if self.request.query_params.get("open") == "true":
            qs = qs.filter(state__in=OPEN_CAPA_STATES)
        return qs.order_by("-created_at")

    def create(self, request, *args, **kwargs):
        location = get_object_or_404(
            scoped_locations(request, for_write=True), pk=request.data.get("location")
        )
        require_tier(request.user, location, CapabilityTier.MANAGER)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        assignee = None
        assignee_id = request.data.get("assigned_to")
        if assignee_id not in (None, ""):
            # Only a member of this location may be named — never a raw global user PK.
            assignee = get_object_or_404(
                get_user_model().objects.filter(
                    memberships__location=location, memberships__is_active=True
                ).distinct(),
                pk=assignee_id,
            )
        shift = None
        shift_id = request.data.get("shift")
        if shift_id not in (None, ""):
            shift = get_object_or_404(
                Shift.objects.filter(location=location),
                pk=shift_id,
            )
        capa = raise_corrective_action(
            location=location,
            actor=request.user,
            title=data["title"],
            kind=data.get("kind", CorrectiveActionKind.GENERAL),
            severity=data.get("severity", Priority.MEDIUM),
            description=data.get("description", ""),
            assigned_to=assignee,
            shift=shift,
            due_at=data.get("due_at"),
        )
        return Response(self.get_serializer(capa).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        capa = self.get_object()
        # Only a member of this location may be assigned; look the user up
        # through the location's memberships so an arbitrary user id cannot be
        # named.
        assignee = get_object_or_404(
            get_user_model().objects.filter(
                memberships__location=capa.location, memberships__is_active=True
            ).distinct(),
            pk=request.data.get("assignee"),
        )
        capa = assign_corrective_action(capa, assignee, actor=request.user)
        return Response(self.get_serializer(capa).data)

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        capa = start_corrective_action(self.get_object(), actor=request.user)
        return Response(self.get_serializer(capa).data)

    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        capa = self.get_object()
        payload = CorrectiveActionResolveSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        capa = resolve_corrective_action(
            capa, root_cause=payload.validated_data["root_cause"],
            notes=payload.validated_data.get("notes", ""), actor=request.user,
        )
        return Response(self.get_serializer(capa).data)

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        capa = verify_corrective_action(self.get_object(), actor=request.user)
        return Response(self.get_serializer(capa).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        capa = self.get_object()
        payload = ReasonSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        capa = cancel_corrective_action(capa, reason=payload.validated_data["reason"], actor=request.user)
        return Response(self.get_serializer(capa).data)


class RolloutTargetSerializer(serializers.ModelSerializer):
    location_name = serializers.CharField(source="location.name", read_only=True)

    class Meta:
        model = TemplateRolloutTarget
        fields = ["id", "location", "location_name", "state", "diverged_items", "detail", "applied_at"]


class TemplateRolloutSerializer(serializers.ModelSerializer):
    targets = serializers.SerializerMethodField()

    class Meta:
        model = TemplateRollout
        fields = [
            "id", "source_version", "scope", "region", "state", "initiated_by",
            "total", "applied", "diverged", "failed", "started_at", "finished_at",
            "created_at", "targets",
        ]

    @extend_schema_field(RolloutTargetSerializer(many=True))
    def get_targets(self, obj):
        qs = obj.targets.all()
        request = self.context.get("request")
        token = _api_token(request) if request is not None else None
        if token is not None:
            qs = qs.filter(location_id=token.location_id)
        return RolloutTargetSerializer(qs, many=True).data


class TemplateRolloutCreateSerializer(serializers.Serializer):
    source_version = serializers.IntegerField()
    scope = serializers.ChoiceField(choices=RolloutScope.values)
    region = serializers.IntegerField(required=False, allow_null=True)


class TemplateRolloutViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    """Launch and track template rollouts across a region or organization.

    Create queues the rollout (202, PENDING) and a worker fans it out; poll the
    resource for per-location state. Authorisation is enforced in the service by
    target -- the caller must hold MANAGER+ at every location the rollout touches.
    """

    serializer_class = TemplateRolloutSerializer
    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.READ_ROLLOUTS, "write": ApiScope.WRITE_ROLLOUTS}

    def _accessible_org_ids(self, *, for_write: bool = False):
        return scoped_locations(self.request, for_write=for_write).values_list(
            "organization_id", flat=True
        )

    def get_queryset(self):
        for_write = getattr(self, "action", None) == "create"
        qs = (
            TemplateRollout.objects.filter(
                organization_id__in=self._accessible_org_ids(for_write=for_write)
            )
            .select_related("source_version", "region", "initiated_by")
            .prefetch_related("targets__location")
            .order_by("-created_at")
        )
        token = _api_token(self.request)
        if token is not None:
            # Location-bound tokens only see rollouts that touch their location.
            qs = qs.filter(targets__location_id=token.location_id).distinct()
        return qs

    def create(self, request, *args, **kwargs):
        from .entitlement import require_entitlement

        payload = TemplateRolloutCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        org_ids = self._accessible_org_ids(for_write=True)
        version = get_object_or_404(
            LibraryTemplateVersion.objects.filter(library__organization_id__in=org_ids),
            pk=payload.validated_data["source_version"],
        )
        require_entitlement(version.library.organization)
        region = None
        token = _api_token(request)
        if token is not None and payload.validated_data["scope"] == RolloutScope.ORGANIZATION:
            raise DRFPermissionDenied(
                "Location-bound API tokens cannot launch organization-wide rollouts."
            )
        if payload.validated_data["scope"] == RolloutScope.REGION:
            region = get_object_or_404(
                Region.objects.filter(organization_id__in=org_ids),
                pk=payload.validated_data.get("region"),
            )
            if token is not None:
                # A region rollout fans out to every site in the region; a
                # location-bound token must not be able to mutate sister venues.
                if region.locations.exclude(pk=token.location_id).exists():
                    raise DRFPermissionDenied(
                        "Location-bound API tokens cannot roll out to other locations."
                    )
                if not region.locations.filter(pk=token.location_id).exists():
                    raise DRFPermissionDenied(
                        "Location-bound API tokens can only roll out within their location's region."
                    )
        rollout = request_template_rollout(
            actor=request.user,
            source_version=version,
            scope=payload.validated_data["scope"],
            region=region,
        )
        return Response(
            self.get_serializer(rollout).data, status=status.HTTP_202_ACCEPTED
        )


class AnalyticsWindowSerializer(serializers.Serializer):
    start = serializers.CharField()
    end = serializers.CharField()
    business_start = serializers.CharField()
    business_end = serializers.CharField()


class AnalyticsScorecardSerializer(serializers.Serializer):
    location_id = serializers.IntegerField()
    location_name = serializers.CharField()
    window = AnalyticsWindowSerializer()
    tasks = serializers.DictField(child=serializers.JSONField())
    evidence = serializers.DictField(child=serializers.JSONField())
    standards = serializers.DictField(child=serializers.JSONField())
    incidents = serializers.DictField(child=serializers.JSONField())
    corrective_actions = serializers.DictField(child=serializers.JSONField())
    shift_overrides = serializers.DictField(child=serializers.JSONField())
    compliance_score = serializers.FloatField(allow_null=True)


class AnalyticsListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    results = AnalyticsScorecardSerializer(many=True)


@extend_schema_view(
    list=extend_schema(
        responses=AnalyticsListSerializer,
        operation_id="analytics_list",
    ),
    retrieve=extend_schema(
        responses=AnalyticsScorecardSerializer,
        operation_id="analytics_retrieve",
        parameters=[
            OpenApiParameter(
                name="id",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
            ),
        ],
    ),
)
class AnalyticsViewSet(viewsets.ViewSet):
    """Location compliance & operations scorecards.

    ``list`` returns a rollup across every location the caller can see, worst
    compliance first (the multi-unit view). ``retrieve`` returns one location's
    scorecard. Both accept ?days=N or ?since=&until= ISO timestamps.
    """

    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.READ_ANALYTICS}
    serializer_class = AnalyticsScorecardSerializer

    def _window(self, request):
        since = request.query_params.get("since")
        until = request.query_params.get("until")
        if since or until:
            end = parse_datetime(until) if until else timezone.now()
            start = parse_datetime(since) if since else None
            if (since and start is None) or (until and end is None):
                raise DRFValidationError({"detail": "since/until must be ISO 8601 timestamps."})
            if start is None:
                start = end - timedelta(days=DEFAULT_WINDOW_DAYS)
            if start >= end:
                raise DRFValidationError({"detail": "since must be before until."})
            return Window(start=start, end=end)
        days = request.query_params.get("days")
        if days is not None:
            try:
                days = max(1, min(int(days), 366))
            except ValueError as exc:
                raise DRFValidationError({"detail": "days must be an integer."}) from exc
            return Window.trailing(days=days)
        return Window.trailing()

    def list(self, request):
        from .analytics import ROLLUP_SCORE_LIMIT

        window = self._window(request)
        # Same score-then-cap as /regions/ — avoid unbounded per-location work.
        locations = list(scoped_locations(request)[:ROLLUP_SCORE_LIMIT])
        cards = rollup(locations, window=window)
        return Response({"count": len(cards), "results": cards})

    def retrieve(self, request, pk=None):
        location = get_object_or_404(scoped_locations(request), pk=pk)
        require_member(request.user, location)
        return Response(location_scorecard(location, window=self._window(request)))


class CertificationSerializer(serializers.ModelSerializer):
    state = serializers.SerializerMethodField()
    user_name = serializers.CharField(source="user.username", read_only=True)
    type_name = serializers.CharField(source="certification_type.name", read_only=True)

    class Meta:
        model = Certification
        fields = [
            "id", "user", "user_name", "certification_type", "type_name",
            "issued_at", "expires_at", "reference", "revoked_at", "state", "created_at",
        ]
        read_only_fields = ["id", "revoked_at", "state", "created_at"]

    @extend_schema_field(OpenApiTypes.STR)
    def get_state(self, obj):
        return obj.state()


class CertificationViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    """Team credentials, org-scoped. Create records a cert; expiry defaults from
    the certification type."""

    serializer_class = CertificationSerializer
    permission_classes = [HasScope]
    required_scope_map = {
        "read": ApiScope.READ_CERTIFICATIONS,
        "write": ApiScope.WRITE_CERTIFICATIONS,
    }

    def _org_ids(self, *, for_write: bool = False):
        return scoped_locations(self.request, for_write=for_write).values_list(
            "organization_id", flat=True
        )

    def get_queryset(self):
        for_write = getattr(self, "action", None) in {"create", "revoke"}
        qs = (
            Certification.objects.filter(
                organization_id__in=self._org_ids(for_write=for_write)
            )
            .select_related("user", "certification_type", "organization")
            .order_by("-issued_at")
        )
        token = _api_token(self.request)
        if token is not None:
            # Location-bound tokens only see credentials of people at that site.
            qs = qs.filter(
                user__memberships__location_id=token.location_id,
                user__memberships__is_active=True,
            ).distinct()
        return qs

    def create(self, request, *args, **kwargs):
        from .entitlement import require_entitlement

        cert_type = get_object_or_404(
            CertificationType.objects.filter(
                organization_id__in=self._org_ids(for_write=True)
            ),
            pk=request.data.get("certification_type"),
        )
        require_entitlement(cert_type.organization)
        holder_qs = get_user_model().objects.filter(
            memberships__location__organization=cert_type.organization,
            memberships__is_active=True,
        )
        token = _api_token(request)
        if token is not None:
            holder_qs = holder_qs.filter(memberships__location_id=token.location_id)
        holder = get_object_or_404(holder_qs.distinct(), pk=request.data.get("user"))
        issued = parse_date(str(request.data.get("issued_at", ""))) or timezone.localdate()
        cert = record_certification(
            organization=cert_type.organization,
            actor=request.user,
            user=holder,
            certification_type=cert_type,
            issued_at=issued,
            reference=request.data.get("reference", ""),
        )
        return Response(self.get_serializer(cert).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        cert = revoke_certification(self.get_object(), actor=request.user)
        return Response(self.get_serializer(cert).data)


class OfflineReplaySerializer(serializers.Serializer):
    mutations = OfflineMutationSerializer(many=True, allow_empty=False)


class OfflineReplayOutcomeSerializer(serializers.Serializer):
    status = serializers.CharField()
    detail = serializers.CharField(required=False, allow_blank=True)
    idempotency_key = serializers.CharField()


class OfflineReplayResponseSerializer(serializers.Serializer):
    results = OfflineReplayOutcomeSerializer(many=True)


class OfflineReplayView(APIView):
    """Apply work captured while a tablet was offline.

    Each mutation is applied independently and idempotently. A mutation that is
    no longer legal (someone else already closed the shift) is not silently
    dropped -- it is persisted as an OfflineReplayConflict for a manager.

    This endpoint performs the same writes as the task endpoints, so it MUST
    enforce the same scopes: it previously used bare IsAuthenticated, which let
    a tasks:read token start/complete/skip tasks that /tasks/N/start/ refused.
    """

    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.WRITE_TASKS, "write": ApiScope.WRITE_TASKS}
    serializer_class = OfflineReplaySerializer

    @extend_schema(
        request=OfflineReplaySerializer,
        responses={200: OfflineReplayResponseSerializer},
        operation_id="offline_replay",
    )
    def post(self, request):
        payload = OfflineReplaySerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        results = []
        for mutation in payload.validated_data["mutations"]:
            location = get_object_or_404(
                scoped_locations(request, for_write=True), pk=mutation["location_id"]
            )
            # captured_at rides at the top level of the mutation but is consumed
            # as evidence provenance, so hand it down with the rest of the body.
            body = dict(mutation.get("payload") or {})
            if mutation.get("captured_at"):
                body["captured_at"] = mutation["captured_at"]
            try:
                outcome = replay_offline_mutation(
                    actor=request.user,
                    location=location,
                    idempotency_key=mutation["idempotency_key"],
                    action=mutation["action"],
                    task_id=mutation["task_id"],
                    payload=body,
                )
            except DomainError as exc:
                outcome = {"status": "rejected", "detail": str(exc)}
            outcome["idempotency_key"] = mutation["idempotency_key"]
            results.append(outcome)
        return Response({"results": results})


# --- Labor & integrations ---------------------------------------------------


class OnDutySlotSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    provider = serializers.CharField()
    external_id = serializers.CharField()
    employee_name = serializers.CharField()
    employee_email = serializers.EmailField(allow_blank=True)
    role = serializers.CharField(allow_blank=True)
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    synced_at = serializers.DateTimeField()


class LaborSyncSerializer(serializers.Serializer):
    location_id = serializers.IntegerField()
    provider = serializers.ChoiceField(
        choices=[
            ("seven_shifts", "7shifts"),
            ("hotschedules", "HotSchedules"),
            ("sling", "Sling"),
            ("wheniwork", "When I Work"),
            ("fake", "Fake (demo)"),
        ]
    )
    window_hours = serializers.IntegerField(required=False, min_value=1, max_value=48, default=18)


class IntegrationSerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationConnection
        fields = [
            "id",
            "location",
            "provider",
            "status",
            "config",
            "last_error",
            "last_synced_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "status",
            "last_error",
            "last_synced_at",
            "created_at",
            "updated_at",
        ]


class IntegrationUpsertSerializer(serializers.Serializer):
    location_id = serializers.IntegerField()
    provider = serializers.CharField(max_length=80)
    config = serializers.DictField(required=False)
    secrets = serializers.DictField(required=False, child=serializers.CharField(allow_blank=True))


class LaborViewSet(viewsets.ViewSet):
    """Labor providers (7shifts, HotSchedules, Sling, When I Work) + who's-on.

    Shift OS does not schedule employees — it syncs a read-only roster from the
    partner scheduler the venue already uses.
    """

    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.READ_LABOR, "write": ApiScope.WRITE_LABOR}

    @extend_schema(
        responses={200: OpenApiTypes.OBJECT},
        operation_id="labor_providers_list",
    )
    def list(self, request):
        from .labor import list_labor_providers

        return Response({"providers": list_labor_providers()})

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="location",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=True,
            ),
        ],
        responses={200: OnDutySlotSerializer(many=True)},
        operation_id="labor_on_duty",
    )
    @action(detail=False, methods=["get"], url_path="on-duty")
    def on_duty(self, request):
        from .services import on_duty_for

        location_id = request.query_params.get("location")
        if not location_id:
            raise DRFValidationError({"location": "Required."})
        location = get_object_or_404(scoped_locations(request), pk=location_id)
        require_member(request.user, location)
        rows = on_duty_for(location)
        return Response(
            {
                "location_id": location.id,
                "count": len(rows),
                "results": [
                    {
                        "id": r.id,
                        "provider": r.provider,
                        "external_id": r.external_id,
                        "employee_name": r.employee_name,
                        "employee_email": r.employee_email,
                        "role": r.role,
                        "starts_at": r.starts_at,
                        "ends_at": r.ends_at,
                        "synced_at": r.synced_at,
                    }
                    for r in rows
                ],
            }
        )

    @extend_schema(
        request=LaborSyncSerializer,
        responses={200: OpenApiTypes.OBJECT},
        operation_id="labor_sync",
    )
    @action(detail=False, methods=["post"], url_path="sync")
    def sync(self, request):
        from .services import sync_labor_roster

        payload = LaborSyncSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        location = get_object_or_404(
            scoped_locations(request, for_write=True),
            pk=payload.validated_data["location_id"],
        )
        result = sync_labor_roster(
            location=location,
            actor=request.user,
            provider=payload.validated_data["provider"],
            window_hours=payload.validated_data.get("window_hours", 18),
        )
        return Response(result)


class IntegrationViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """Connect / disconnect labor, webhook, and POS integrations per location."""

    serializer_class = IntegrationSerializer
    permission_classes = [HasScope]
    required_scope_map = {
        "read": ApiScope.READ_INTEGRATIONS,
        "write": ApiScope.WRITE_INTEGRATIONS,
    }

    def get_queryset(self):
        for_write = getattr(self, "action", None) in {"create", "destroy", "sync"}
        return (
            IntegrationConnection.objects.filter(
                location__in=scoped_locations(self.request, for_write=for_write)
            )
            .select_related("location")
            .order_by("provider")
        )

    def create(self, request, *args, **kwargs):
        from .services import upsert_integration

        payload = IntegrationUpsertSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        location = get_object_or_404(
            scoped_locations(request, for_write=True),
            pk=payload.validated_data["location_id"],
        )
        conn = upsert_integration(
            location=location,
            actor=request.user,
            provider=payload.validated_data["provider"],
            config=payload.validated_data.get("config"),
            secrets=payload.validated_data.get("secrets"),
        )
        return Response(self.get_serializer(conn).data, status=status.HTTP_201_CREATED)

    def perform_destroy(self, instance):
        from .services import disconnect_integration

        disconnect_integration(
            location=instance.location,
            actor=self.request.user,
            connection=instance,
        )

    @extend_schema(
        request=LaborSyncSerializer,
        responses={200: OpenApiTypes.OBJECT},
        operation_id="integration_sync_labor",
    )
    @action(detail=True, methods=["post"])
    def sync(self, request, pk=None):
        """Trigger a labor roster pull for this connection (labor providers only)."""
        from .labor import LABOR_PROVIDERS
        from .services import sync_labor_roster

        conn = self.get_object()
        if conn.provider not in set(LABOR_PROVIDERS) | {"fake"}:
            raise DRFValidationError({"detail": "Only labor providers support roster sync."})
        raw_hours = request.data.get("window_hours", 18)
        try:
            window_hours = max(1, min(int(raw_hours or 18), 48))
        except (TypeError, ValueError):
            raise DRFValidationError({"window_hours": "Must be an integer between 1 and 48."})
        result = sync_labor_roster(
            location=conn.location,
            actor=request.user,
            provider=conn.provider,
            window_hours=window_hours,
        )
        return Response(result)
