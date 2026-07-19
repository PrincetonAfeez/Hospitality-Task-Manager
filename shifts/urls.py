from django.urls import path

from . import views

urlpatterns = [
    path("", views.shift_dashboard, name="shift_dashboard"),
    path("locations/<int:location_id>/", views.shift_dashboard, name="shift_dashboard_location"),
    path(
        "locations/<int:location_id>/notifications/read/",
        views.read_notifications,
        name="read_notifications",
    ),
    path("shifts/<int:shift_id>/log/", views.create_log, name="create_log"),
    path("shifts/<int:shift_id>/86/", views.update_86, name="update_86"),
    path("shifts/<int:shift_id>/incidents/", views.create_incident, name="create_incident"),
    path("shifts/<int:shift_id>/handoff/", views.handoff_preview, name="handoff_preview"),
    path("shifts/<int:shift_id>/handoff/freeze/", views.freeze_handoff, name="freeze_handoff"),
    path("shifts/<int:shift_id>/handoff/send/", views.send_handoff, name="send_handoff"),
    path("logs/<int:entry_id>/resolve/", views.resolve_log, name="resolve_log"),
    path(
        "conflicts/<int:conflict_id>/resolve/",
        views.resolve_conflict,
        name="resolve_conflict",
    ),
    path(
        "shifts/<int:shift_id>/corrective-actions/",
        views.corrective_action_create,
        name="corrective_action_create",
    ),
    path(
        "corrective-actions/<int:capa_id>/resolve/",
        views.corrective_action_resolve,
        name="corrective_action_resolve",
    ),
    path(
        "corrective-actions/<int:capa_id>/verify/",
        views.corrective_action_verify,
        name="corrective_action_verify",
    ),
    path("locations/<int:location_id>/scorecard/", views.scorecard, name="scorecard"),
    path(
        "locations/<int:location_id>/compliance.pdf",
        views.compliance_report_pdf,
        name="compliance_report_pdf",
    ),
    path("governance/", views.governance, name="governance"),
    path("rollouts/launch/", views.rollout_launch, name="rollout_launch"),
    path("rollouts/<int:rollout_id>/", views.rollout_detail, name="rollout_detail"),
    path("tasks/<int:task_id>/<str:action>/", views.task_action, name="task_action"),
    # Must stay last: <str:action> matches "log", "86", "incidents" and
    # "handoff" too, and previously sat above those literal routes -- so every
    # one of them dispatched into shift_action instead of its own view.
    path("shifts/<int:shift_id>/<str:action>/", views.shift_action, name="shift_action"),
]
