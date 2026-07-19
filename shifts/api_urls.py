from django.urls import path
from rest_framework.routers import DefaultRouter

from .api import (
    AnalyticsViewSet,
    CorrectiveActionViewSet,
    ExportViewSet,
    LocationViewSet,
    ManagerLogViewSet,
    NotificationViewSet,
    OfflineReplayView,
    TaskViewSet,
    TemplateRolloutViewSet,
)

router = DefaultRouter()
router.register("locations", LocationViewSet, basename="api-locations")
router.register("analytics", AnalyticsViewSet, basename="api-analytics")
router.register("tasks", TaskViewSet, basename="api-tasks")
router.register("manager-log", ManagerLogViewSet, basename="api-manager-log")
router.register("notifications", NotificationViewSet, basename="api-notifications")
router.register("exports", ExportViewSet, basename="api-exports")
router.register("corrective-actions", CorrectiveActionViewSet, basename="api-corrective-actions")
router.register("rollouts", TemplateRolloutViewSet, basename="api-rollouts")

urlpatterns = router.urls + [
    path("offline/replay/", OfflineReplayView.as_view(), name="api-offline-replay"),
]
