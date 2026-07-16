from rest_framework.routers import DefaultRouter

from .api import LocationViewSet, ManagerLogViewSet, TaskViewSet

router = DefaultRouter()
router.register("locations", LocationViewSet, basename="api-locations")
router.register("tasks", TaskViewSet, basename="api-tasks")
router.register("manager-log", ManagerLogViewSet, basename="api-manager-log")

urlpatterns = router.urls
