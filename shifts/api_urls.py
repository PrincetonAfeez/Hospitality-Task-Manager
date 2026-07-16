from django.urls import path
from rest_framework.routers import DefaultRouter

from .api import (
    LocationViewSet,
    ManagerLogViewSet,
    NotificationViewSet,
    OfflineReplayView,
    TaskViewSet,
)

router = DefaultRouter()
router.register("locations", LocationViewSet, basename="api-locations")
router.register("tasks", TaskViewSet, basename="api-tasks")
router.register("manager-log", ManagerLogViewSet, basename="api-manager-log")
router.register("notifications", NotificationViewSet, basename="api-notifications")

urlpatterns = router.urls + [
    path("offline/replay/", OfflineReplayView.as_view(), name="api-offline-replay"),
]
