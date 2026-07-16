from __future__ import annotations

from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .enums import CapabilityTier
from .models import Location, ManagerLogEntry, Shift, TaskInstance
from .policies import accessible_locations, require_member, require_tier
from .selectors import current_shift_for, dashboard_context, visible_tasks_for
from .services import complete_task, create_log_entry, start_task, verify_task


class LocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Location
        fields = ["id", "name", "timezone", "business_day_cutoff"]


class ShiftSerializer(serializers.ModelSerializer):
    location = LocationSerializer()

    class Meta:
        model = Shift
        fields = ["id", "location", "business_date", "kind", "state", "local_start", "local_end"]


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
        ]


class ManagerLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = ManagerLogEntry
        fields = ["id", "shift", "category", "severity", "body", "carry_forward", "state", "created_at"]
        read_only_fields = ["id", "state", "created_at"]


class LocationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LocationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return accessible_locations(self.request.user)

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
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        shift_id = self.request.query_params.get("shift")
        qs = TaskInstance.objects.select_related("shift", "location").prefetch_related("stations")
        if shift_id:
            shift = Shift.objects.get(pk=shift_id)
            require_member(self.request.user, shift.location)
            return visible_tasks_for(self.request.user, shift)
        return qs.filter(location__in=accessible_locations(self.request.user))

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        task = self.get_object()
        require_member(request.user, task.location)
        start_task(task, actor=request.user)
        return Response(TaskSerializer(TaskInstance.objects.get(pk=task.pk)).data)

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        task = self.get_object()
        require_member(request.user, task.location)
        complete_task(task, actor=request.user)
        return Response(TaskSerializer(TaskInstance.objects.get(pk=task.pk)).data)

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        task = self.get_object()
        require_tier(request.user, task.location, CapabilityTier.MANAGER)
        verify_task(task, actor=request.user)
        return Response(TaskSerializer(TaskInstance.objects.get(pk=task.pk)).data)


class ManagerLogViewSet(viewsets.ModelViewSet):
    serializer_class = ManagerLogSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return ManagerLogEntry.objects.filter(location__in=accessible_locations(self.request.user))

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
            carry_forward=serializer.validated_data["carry_forward"],
        )
        return Response(self.get_serializer(entry).data, status=status.HTTP_201_CREATED)
