from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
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
    CorrectiveAction,
    DomainError,
    ExportRun,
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
from .policies import InsufficientTier, NotAMember, accessible_locations, require_member, require_tier
from .selectors import current_shift_for, dashboard_context, visible_tasks_for
from .services import (
    assign_corrective_action,
    cancel_corrective_action,
    complete_task,
    create_log_entry,
    mark_notifications_read,
    raise_corrective_action,
    reopen_task,
    replay_offline_mutation,
    request_export,
    request_template_rollout,
    resolve_corrective_action,
    resolve_log_entry,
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
    if isinstance(exc, NotAMember):
        exc = NotFound()
    elif isinstance(exc, (InsufficientTier, PermissionDenied)):
        exc = DRFPermissionDenied(str(exc) or None)
    elif isinstance(exc, DomainError):
        exc = DRFValidationError({"detail": str(exc)})
    elif isinstance(exc, DjangoValidationError):
        exc = DRFValidationError({"detail": list(exc.messages)})
    return exception_handler(exc, context)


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


# --- ViewSets ---------------------------------------------------------------


class LocationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LocationSerializer
    permission_classes = [HasScope]
    # Its own scope: gating locations behind tasks:read conflated two things.
    required_scope_map = {"read": ApiScope.READ_LOCATIONS}

    def get_queryset(self):
        return accessible_locations(self.request.user).order_by("-created_at")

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

    def get_queryset(self):
        qs = (
            TaskInstance.objects.filter(location__in=accessible_locations(self.request.user))
            .select_related("shift", "location")
            .prefetch_related("stations")
        )
        shift_id = self.request.query_params.get("shift")
        if shift_id:
            # Scoped lookup: Shift.objects.get() here raised DoesNotExist (500)
            # for any id outside the caller's tenant.
            shift = get_object_or_404(
                Shift.objects.filter(location__in=accessible_locations(self.request.user)),
                pk=shift_id,
            )
            require_member(self.request.user, shift.location)
            return visible_tasks_for(self.request.user, shift)
        return qs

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
        return (
            ManagerLogEntry.objects.filter(location__in=accessible_locations(self.request.user))
            .select_related("author", "location")
            .order_by("-created_at")
        )

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shift = serializer.validated_data["shift"]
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
        return Notification.objects.filter(recipient=self.request.user).order_by("-created_at")

    @action(detail=False, methods=["post"])
    def read(self, request):
        ids = request.data.get("ids")
        count = mark_notifications_read(request.user, ids=ids)
        return Response({"marked_read": count})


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
    required_scope_map = {"read": ApiScope.READ_EXPORTS, "write": ApiScope.READ_EXPORTS}

    def get_queryset(self):
        return (
            ExportRun.objects.filter(location__in=accessible_locations(self.request.user))
            .select_related("location")
            .order_by("-created_at")
        )

    def create(self, request, *args, **kwargs):
        location = get_object_or_404(
            accessible_locations(request.user), pk=request.data.get("location")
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
            "id", "source", "source_type", "source_id", "state", "raised_by",
            "root_cause", "resolution_notes", "resolved_by", "resolved_at",
            "verified_by", "verified_at", "is_overdue", "created_at",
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

    def get_queryset(self):
        qs = CorrectiveAction.objects.filter(
            location__in=accessible_locations(self.request.user)
        ).select_related("location", "assigned_to", "raised_by", "resolved_by", "verified_by")
        if self.request.query_params.get("open") == "true":
            qs = qs.filter(state__in=OPEN_CAPA_STATES)
        return qs.order_by("-created_at")

    def create(self, request, *args, **kwargs):
        location = get_object_or_404(
            accessible_locations(request.user), pk=request.data.get("location")
        )
        require_tier(request.user, location, CapabilityTier.MANAGER)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        capa = raise_corrective_action(
            location=location,
            actor=request.user,
            title=data["title"],
            kind=data.get("kind", CorrectiveActionKind.GENERAL),
            severity=data.get("severity", Priority.MEDIUM),
            description=data.get("description", ""),
            assigned_to=data.get("assigned_to"),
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
    targets = RolloutTargetSerializer(many=True, read_only=True)

    class Meta:
        model = TemplateRollout
        fields = [
            "id", "source_version", "scope", "region", "state", "initiated_by",
            "total", "applied", "diverged", "failed", "started_at", "finished_at",
            "created_at", "targets",
        ]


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

    def _accessible_org_ids(self):
        return accessible_locations(self.request.user).values_list("organization_id", flat=True)

    def get_queryset(self):
        return (
            TemplateRollout.objects.filter(organization_id__in=self._accessible_org_ids())
            .select_related("source_version", "region", "initiated_by")
            .prefetch_related("targets__location")
            .order_by("-created_at")
        )

    def create(self, request, *args, **kwargs):
        payload = TemplateRolloutCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        org_ids = self._accessible_org_ids()
        version = get_object_or_404(
            LibraryTemplateVersion.objects.filter(library__organization_id__in=org_ids),
            pk=payload.validated_data["source_version"],
        )
        region = None
        if payload.validated_data["scope"] == RolloutScope.REGION:
            region = get_object_or_404(
                Region.objects.filter(organization_id__in=org_ids),
                pk=payload.validated_data.get("region"),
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


class AnalyticsViewSet(viewsets.ViewSet):
    """Location compliance & operations scorecards.

    ``list`` returns a rollup across every location the caller can see, worst
    compliance first (the multi-unit view). ``retrieve`` returns one location's
    scorecard. Both accept ?days=N or ?since=&until= ISO timestamps.
    """

    permission_classes = [HasScope]
    required_scope_map = {"read": ApiScope.READ_ANALYTICS}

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
        window = self._window(request)
        cards = rollup(accessible_locations(request.user), window=window)
        return Response({"count": len(cards), "results": cards})

    def retrieve(self, request, pk=None):
        location = get_object_or_404(accessible_locations(request.user), pk=pk)
        require_member(request.user, location)
        return Response(location_scorecard(location, window=self._window(request)))


class OfflineReplaySerializer(serializers.Serializer):
    mutations = OfflineMutationSerializer(many=True, allow_empty=False)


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

    def post(self, request):
        payload = OfflineReplaySerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        results = []
        for mutation in payload.validated_data["mutations"]:
            location = get_object_or_404(
                accessible_locations(request.user), pk=mutation["location_id"]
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
