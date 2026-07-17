from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler

from .enums import ApiScope, CapabilityTier, RunState
from .models import (
    ApiToken,
    DomainError,
    ExportRun,
    Location,
    ManagerLogEntry,
    Notification,
    Shift,
    TaskInstance,
)
from .policies import InsufficientTier, NotAMember, accessible_locations, require_member, require_tier
from .selectors import current_shift_for, dashboard_context, visible_tasks_for
from .services import (
    complete_task,
    create_log_entry,
    mark_notifications_read,
    reopen_task,
    replay_offline_mutation,
    request_export,
    resolve_log_entry,
    skip_task,
    start_task,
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
