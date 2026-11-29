from django.urls import path

from . import views

urlpatterns = [
    path("signup/", views.signup, name="signup"),
    path("invite/<str:token>/", views.accept_invite, name="accept_invite"),
    path("terms/", views.terms, name="terms"),
    path("privacy/", views.privacy, name="privacy"),
    path("evidence/<int:evidence_id>/", views.evidence_file, name="evidence_file"),
    path("billing/", views.billing, name="billing"),
    path("billing/pay/", views.billing_payment, name="billing_payment"),
    path("billing/plan/", views.billing_change_plan, name="billing_change_plan"),
    path("billing/checkout/", views.billing_checkout, name="billing_checkout"),
    path("billing/success/", views.billing_success, name="billing_success"),
    path("billing/cancel/", views.billing_cancel, name="billing_cancel"),
    path("billing/webhook/", views.billing_webhook, name="billing_webhook"),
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
    path("shifts/<int:shift_id>/handoff/summary/", views.handoff_summary, name="handoff_summary"),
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
    path(
        "locations/<int:location_id>/certifications/",
        views.certifications,
        name="certifications",
    ),
    path(
        "locations/<int:location_id>/certifications/record/",
        views.certification_record,
        name="certification_record",
    ),
    path("settings/notifications/", views.notification_settings, name="notification_settings"),
    path("settings/export/", views.tenant_export, name="tenant_export"),
    path("settings/erase/", views.tenant_erase_request, name="tenant_erase_request"),
    path("integrations/", views.integrations, name="integrations"),
    path(
        "locations/<int:location_id>/integrations/",
        views.integrations,
        name="integrations_location",
    ),
    path(
        "locations/<int:location_id>/integrations/<str:provider>/sync/",
        views.integrations_sync,
        name="integrations_sync",
    ),
    path(
        "locations/<int:location_id>/integrations/<int:connection_id>/disconnect/",
        views.integrations_disconnect,
        name="integrations_disconnect",
    ),
    path("regions/", views.region_rollup, name="region_rollup"),
    path("team/", views.team, name="team"),
    path("locations/<int:location_id>/team/", views.team, name="team_location"),
    path("locations/<int:location_id>/team/invite/", views.team_invite, name="team_invite"),
    path("members/<int:membership_id>/offboard/", views.team_offboard, name="team_offboard"),
    path("invites/<int:invite_id>/revoke/", views.invite_revoke, name="invite_revoke"),
    path("setup/", views.setup, name="setup"),
    path("locations/<int:location_id>/setup/", views.setup, name="setup_location"),
    path("governance/", views.governance, name="governance"),
    path("rollouts/launch/", views.rollout_launch, name="rollout_launch"),
    path("rollouts/<int:rollout_id>/", views.rollout_detail, name="rollout_detail"),
    path("tasks/<int:task_id>/<str:action>/", views.task_action, name="task_action"),
    # Must stay last: <str:action> matches "log", "86", "incidents" and
    # "handoff" too, and previously sat above those literal routes -- so every
    # one of them dispatched into shift_action instead of its own view.
    path("shifts/<int:shift_id>/<str:action>/", views.shift_action, name="shift_action"),
]
