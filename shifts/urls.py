from django.urls import path

from . import views

urlpatterns = [
    path("", views.shift_dashboard, name="shift_dashboard"),
    path("locations/<int:location_id>/", views.shift_dashboard, name="shift_dashboard_location"),
    path("shifts/<int:shift_id>/<str:action>/", views.shift_action, name="shift_action"),
    path("tasks/<int:task_id>/<str:action>/", views.task_action, name="task_action"),
    path("shifts/<int:shift_id>/log/", views.create_log, name="create_log"),
    path("logs/<int:entry_id>/resolve/", views.resolve_log, name="resolve_log"),
    path("shifts/<int:shift_id>/86/", views.update_86, name="update_86"),
    path("shifts/<int:shift_id>/incidents/", views.create_incident, name="create_incident"),
    path("shifts/<int:shift_id>/handoff/", views.handoff_preview, name="handoff_preview"),
]
