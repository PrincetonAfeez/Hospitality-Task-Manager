"""Shared choices for the Shift OS domain."""
from django.db import models


class CapabilityTier(models.IntegerChoices):
    STAFF = 10, "Staff"
    MANAGER = 20, "Manager"
    OWNER = 30, "Owner"
    SUPPORT = 40, "Support"


class ShiftKind(models.TextChoices):
    OPENING = "opening", "Opening"
    SERVICE = "service", "Service"
    CLOSING = "closing", "Closing"
    CUSTOM = "custom", "Custom"


class ShiftState(models.TextChoices):
    SCHEDULED = "scheduled", "Scheduled"
    OPENING = "opening", "Opening"
    OPEN = "open", "Open"
    CLOSING = "closing", "Closing"
    CLOSED = "closed", "Closed"
    HANDED_OFF = "handed_off", "Handed off"
    CANCELLED = "cancelled", "Cancelled"


#: Shift states that are finished; excluded from "what is happening now".
TERMINAL_SHIFT_STATES = (
    ShiftState.CLOSED,
    ShiftState.HANDED_OFF,
    ShiftState.CANCELLED,
)

#: Shift states whose tasks are still actionable, so the overdue sweep and
#: escalations should consider them.
ACTIVE_SHIFT_STATES = (
    ShiftState.SCHEDULED,
    ShiftState.OPENING,
    ShiftState.OPEN,
    ShiftState.CLOSING,
)

#: Actions callable through the shift transition endpoint, mapped to whether
#: they require an operator-supplied reason. Anything absent is not dispatchable.
SHIFT_TRANSITIONS = {
    "start_opening": False,
    "open_service": False,
    "force_open": True,
    "start_closing": False,
    "close_out": False,
    "force_close": True,
    "hand_off": False,
    "cancel": True,
}


class TaskPhase(models.TextChoices):
    """The shift phases a checklist item can belong to.

    Deliberately narrower than ShiftState: "scheduled", "cancelled" and
    "handed_off" are lifecycle states, not phases work can be filed under.
    """

    OPENING = "opening", "Opening"
    OPEN = "open", "Service"
    CLOSING = "closing", "Closing"


class TaskState(models.TextChoices):
    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In progress"
    COMPLETION_PENDING_EVIDENCE = (
        "completion_pending_evidence",
        "Completion pending evidence",
    )
    EVIDENCE_REJECTED = "evidence_rejected", "Evidence rejected"
    COMPLETED = "completed", "Completed"
    VERIFIED = "verified", "Verified"
    OVERDUE = "overdue", "Overdue"
    SKIPPED = "skipped", "Skipped"
    REOPENED = "reopened", "Reopened"


#: States that count as "resolved" for progress display. Skipping resolves a
#: task for reporting purposes but deliberately does NOT satisfy a phase gate.
DONE_TASK_STATES = (
    TaskState.COMPLETED,
    TaskState.VERIFIED,
    TaskState.SKIPPED,
)

#: States a task may still move out of; used to scope the overdue sweep.
LIVE_TASK_STATES = (
    TaskState.PENDING,
    TaskState.IN_PROGRESS,
    TaskState.OVERDUE,
    TaskState.REOPENED,
    TaskState.COMPLETION_PENDING_EVIDENCE,
    TaskState.EVIDENCE_REJECTED,
)


class EvidenceKind(models.TextChoices):
    PHOTO = "photo", "Photo"
    TEMPERATURE = "temperature", "Temperature"
    NUMERIC = "numeric", "Numeric value"
    TEXT = "text", "Text note"
    SIGN_OFF = "sign_off", "Manager sign-off"


class EvidenceStatus(models.TextChoices):
    PENDING_BINARY = "pending_binary", "Pending binary"
    VALIDATED = "validated", "Validated"
    FAILED = "failed", "Failed validation"
    PENDING_ADJUDICATION = "pending_adjudication", "Pending adjudication"


class Priority(models.IntegerChoices):
    LOW = 10, "Low"
    MEDIUM = 20, "Medium"
    HIGH = 30, "High"
    CRITICAL = 40, "Critical"


class Visibility(models.TextChoices):
    STAFF = "staff", "Staff"
    MANAGER = "manager", "Manager"
    OWNER = "owner", "Owner"
    SUPPORT = "support", "Support"


class LogCategory(models.TextChoices):
    NOTE = "note", "Note"
    INCIDENT = "incident", "Incident"
    CALL_OUT = "call_out", "Call-out"
    VIP = "vip", "VIP"
    EQUIPMENT = "equipment", "Equipment"
    FOLLOW_UP = "follow_up", "Follow-up"
    GUEST = "guest", "Guest"


class ResolutionState(models.TextChoices):
    OPEN = "open", "Open"
    RESOLVED = "resolved", "Resolved"
    CANCELLED = "cancelled", "Cancelled"


class AvailabilityState(models.TextChoices):
    LOW = "low", "Low"
    EIGHTY_SIXED = "86ed", "86'd"
    BACK_AVAILABLE = "back_available", "Back available"


class IncidentCategory(models.TextChoices):
    DELAYED_DRINKS = "delayed_drinks", "Delayed drinks"
    DELAYED_FOOD = "delayed_food", "Delayed food"
    WRONG_ORDER = "wrong_order", "Wrong order"
    FOOD_QUALITY = "food_quality", "Food quality"
    RESERVATION = "reservation", "Reservation issue"
    SEATING = "seating", "Seating issue"
    GUEST_COMPLAINT = "guest_complaint", "Guest complaint"
    STAFF_CONFLICT = "staff_conflict", "Staff conflict"
    SAFETY = "safety", "Safety issue"
    EQUIPMENT = "equipment", "Equipment failure"
    COMP_VOID = "comp_void", "Comp/void"
    MANAGER_TOUCH = "manager_touch", "Manager table touch"
    GENERAL = "general", "General service issue"


class RecoveryActionKind(models.TextChoices):
    APOLOGY = "apology", "Manager apology"
    REFIRE = "refire", "Refire"
    COMP = "comp", "Comped item"
    DISCOUNT = "discount", "Discount"
    GIFT_CARD = "gift_card", "Gift card"
    FOLLOW_UP_CALL = "follow_up_call", "Follow-up call"
    OWNER_ESCALATION = "owner_escalation", "Owner escalation"
    TRAINING_NOTE = "training_note", "Training note"
    OTHER = "other", "Other"


class NotificationVerb(models.TextChoices):
    ASSIGNED = "assigned", "Assigned"
    MENTIONED = "mentioned", "Mentioned"
    VERIFICATION_REQUESTED = "verification_requested", "Verification requested"
    TASK_SKIPPED = "task_skipped", "Task skipped"
    HANDOFF_READY = "handoff_ready", "Handoff ready"
    ESCALATED = "escalated", "Escalated"
    CERT_EXPIRING = "cert_expiring", "Certification expiring"


class AuditVerb(models.TextChoices):
    SHIFT_OPENING = "shift.opening", "Shift opening started"
    SHIFT_OPENED = "shift.opened", "Shift opened"
    SHIFT_FORCE_OPENED = "shift.force_opened", "Shift force-opened"
    SHIFT_CLOSING = "shift.closing", "Shift closing started"
    SHIFT_CLOSED = "shift.closed", "Shift closed"
    SHIFT_FORCE_CLOSED = "shift.force_closed", "Shift force-closed"
    SHIFT_HANDED_OFF = "shift.handed_off", "Shift handed off"
    SHIFT_CANCELLED = "shift.cancelled", "Shift cancelled"
    HANDOFF_SNAPSHOT = "handoff.snapshot", "Handoff snapshot created"
    TASK_GENERATED = "task.generated", "Task generated"
    TASK_STARTED = "task.started", "Task started"
    TASK_COMPLETED = "task.completed", "Task completed"
    TASK_PENDING_EVIDENCE = "task.pending_evidence", "Task pending evidence"
    TASK_OVERDUE = "task.overdue", "Task overdue"
    TASK_SKIPPED = "task.skipped", "Task skipped"
    TASK_VERIFIED = "task.verified", "Task verified"
    TASK_REOPENED = "task.reopened", "Task reopened"
    EVIDENCE_UPLOADED = "evidence.uploaded", "Evidence uploaded"
    EVIDENCE_REJECTED = "evidence.rejected", "Evidence rejected"
    LOG_CREATED = "log.created", "Manager log created"
    LOG_UPDATED = "log.updated", "Manager log updated"
    LOG_RESOLVED = "log.resolved", "Manager log resolved"
    EIGHTY_SIX_UPDATED = "86.updated", "86 board updated"
    INCIDENT_LOGGED = "incident.logged", "Incident logged"
    INCIDENT_RESOLVED = "incident.resolved", "Incident resolved"
    RECOVERY_RECORDED = "recovery.recorded", "Recovery recorded"
    STANDARD_MISSED = "standard.missed", "Service standard missed"
    TIMING_RECORDED = "timing.recorded", "Timing check recorded"
    SHIFT_SCHEDULED = "shift.scheduled", "Shift scheduled from rule"
    HANDOFF_DISPATCHED = "handoff.dispatched", "Handoff dispatched"
    NOTIFICATION_READ = "notification.read", "Notification read"
    ESCALATION_FIRED = "escalation.fired", "Escalation fired"
    TOKEN_ISSUED = "token.issued", "API token issued"
    TOKEN_REVOKED = "token.revoked", "API token revoked"
    TOKEN_USED = "token.used", "API token used"
    IMPORT_RUN = "import.run", "Import run"
    EXPORT_RUN = "export.run", "Export run"
    TEMPLATE_IMPORTED = "template.imported", "Library template imported"
    ROLLOUT_STARTED = "rollout.started", "Template rollout started"
    ROLLOUT_FINISHED = "rollout.finished", "Template rollout finished"
    RESOURCE_ADDED = "resource.added", "Training resource added"
    CERT_RECORDED = "cert.recorded", "Certification recorded"
    CERT_REVOKED = "cert.revoked", "Certification revoked"
    CERT_EXPIRY_WARNED = "cert.expiry_warned", "Certification expiry warned"
    SIGNUP_COMPLETED = "signup.completed", "Self-serve signup completed"
    AI_SUMMARY_GENERATED = "ai.summary_generated", "AI shift summary generated"
    INVITE_SENT = "invite.sent", "Team invitation sent"
    INVITE_ACCEPTED = "invite.accepted", "Team invitation accepted"
    INVITE_REVOKED = "invite.revoked", "Team invitation revoked"
    MEMBER_OFFBOARDED = "member.offboarded", "Team member offboarded"
    SUBSCRIPTION_STARTED = "subscription.started", "Subscription trial started"
    SUBSCRIPTION_ACTIVATED = "subscription.activated", "Subscription activated"
    SUBSCRIPTION_PAST_DUE = "subscription.past_due", "Subscription past due"
    SUBSCRIPTION_CANCELED = "subscription.canceled", "Subscription canceled"
    PLAN_CHANGED = "subscription.plan_changed", "Subscription plan changed"
    PAYMENT_METHOD_ATTACHED = "billing.payment_method_attached", "Payment method attached"
    INVOICE_ISSUED = "billing.invoice_issued", "Invoice issued"
    PAYMENT_SUCCEEDED = "billing.payment_succeeded", "Payment succeeded"
    PAYMENT_FAILED = "billing.payment_failed", "Payment failed"
    DUNNING_NOTICE = "billing.dunning_notice", "Dunning notice sent"
    INTEGRATION_CONFIGURED = "integration.configured", "Integration configured"
    RETENTION_APPLIED = "retention.applied", "Retention policy applied"
    SUPPORT_ACTION = "support.action", "Support action taken"
    OFFLINE_CONFLICT = "offline.conflict", "Offline replay conflict recorded"
    OFFLINE_CONFLICT_RESOLVED = "offline.conflict_resolved", "Offline replay conflict resolved"
    CAPA_RAISED = "capa.raised", "Corrective action raised"
    CAPA_ASSIGNED = "capa.assigned", "Corrective action assigned"
    CAPA_STARTED = "capa.started", "Corrective action started"
    CAPA_RESOLVED = "capa.resolved", "Corrective action resolved"
    CAPA_VERIFIED = "capa.verified", "Corrective action verified"
    CAPA_CANCELLED = "capa.cancelled", "Corrective action cancelled"


class ConflictKind(models.TextChoices):
    IDEMPOTENT_REPLAY = "idempotent_replay", "Idempotent replay"
    STALE_BUT_LEGAL = "stale_but_legal", "Stale but legal"
    STALE_AND_ILLEGAL = "stale_and_illegal", "Stale and illegal"


class OutboxState(models.TextChoices):
    PENDING = "pending", "Pending"
    PROCESSING = "processing", "Processing"
    SENT = "sent", "Sent"
    #: Published successfully, but nothing was subscribed. Distinct from SENT so
    #: "delivered" cannot be confused with "dropped on the floor".
    NO_SUBSCRIBER = "no_subscriber", "No subscriber"
    FAILED = "failed", "Failed"


class RunState(models.TextChoices):
    """Lifecycle shared by import, export and dispatch runs."""

    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"


class RolloutScope(models.TextChoices):
    ORGANIZATION = "organization", "Whole organization"
    REGION = "region", "Region"


class TrainingResourceKind(models.TextChoices):
    DOCUMENT = "document", "Document"
    VIDEO = "video", "Video"
    LINK = "link", "Link"
    TEXT = "text", "Written SOP"


class CertificationState(models.TextChoices):
    VALID = "valid", "Valid"
    EXPIRING = "expiring", "Expiring soon"
    EXPIRED = "expired", "Expired"
    REVOKED = "revoked", "Revoked"


class SubscriptionStatus(models.TextChoices):
    TRIALING = "trialing", "Trialing"
    ACTIVE = "active", "Active"
    PAST_DUE = "past_due", "Past due"
    CANCELED = "canceled", "Canceled"


class InvoiceStatus(models.TextChoices):
    OPEN = "open", "Open"
    PAID = "paid", "Paid"
    FAILED = "failed", "Failed"
    VOID = "void", "Void"


class RolloutState(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    COMPLETED = "completed", "Completed"
    PARTIAL = "partial", "Completed with failures"
    FAILED = "failed", "Failed"


class RolloutTargetState(models.TextChoices):
    PENDING = "pending", "Pending"
    APPLIED = "applied", "Applied"
    DIVERGED = "diverged", "Applied, local edits preserved"
    FAILED = "failed", "Failed"


class EscalationTarget(models.TextChoices):
    OVERDUE_TASK = "overdue_task", "Overdue task"
    OPEN_INCIDENT = "open_incident", "Open incident"
    UNVERIFIED_TASK = "unverified_task", "Task awaiting verification"
    EIGHTY_SIX_ITEM = "eighty_six_item", "86'd item"
    OVERDUE_CORRECTIVE_ACTION = "overdue_corrective_action", "Overdue corrective action"


class CorrectiveActionState(models.TextChoices):
    """Lifecycle of a corrective action.

    OPEN -> IN_PROGRESS -> RESOLVED -> VERIFIED, with CANCELLED as an exit from
    any non-terminal state. Verification is a separate manager step so a
    resolution is not self-attesting.
    """

    OPEN = "open", "Open"
    IN_PROGRESS = "in_progress", "In progress"
    RESOLVED = "resolved", "Resolved"
    VERIFIED = "verified", "Verified"
    CANCELLED = "cancelled", "Cancelled"


#: States a corrective action is still being worked; scopes the overdue sweep
#: and the open-items dashboard surface.
OPEN_CAPA_STATES = (
    CorrectiveActionState.OPEN,
    CorrectiveActionState.IN_PROGRESS,
    CorrectiveActionState.RESOLVED,
)


class CorrectiveActionKind(models.TextChoices):
    FOOD_SAFETY = "food_safety", "Food safety"
    CLEANLINESS = "cleanliness", "Cleanliness / sanitation"
    EQUIPMENT = "equipment", "Equipment"
    SAFETY = "safety", "Safety"
    SERVICE = "service", "Service standard"
    SECURITY = "security", "Security / cash"
    GENERAL = "general", "General"


class CorrectiveActionSource(models.TextChoices):
    INCIDENT = "incident", "Incident"
    STANDARD_MISS = "standard_miss", "Standard miss"
    EVIDENCE = "evidence", "Out-of-range evidence"
    TASK = "task", "Task"
    MANUAL = "manual", "Raised manually"


class IntegrationStatus(models.TextChoices):
    CONFIGURED = "configured", "Configured"
    CONNECTED = "connected", "Connected"
    ERROR = "error", "Error"
    DISABLED = "disabled", "Disabled"


class ImportSource(models.TextChoices):
    POS_SALES = "pos_sales", "POS sales"
    STAFF_ROSTER = "staff_roster", "Staff roster"
    RESERVATIONS = "reservations", "Reservations"
    CHECKLIST_CSV = "checklist_csv", "Checklist CSV"


class ExportKind(models.TextChoices):
    AUDIT_TRAIL = "audit_trail", "Audit trail"
    TEMPERATURE_LOG = "temperature_log", "Temperature log"
    SHIFT_SUMMARY = "shift_summary", "Shift summary"
    INCIDENT_REPORT = "incident_report", "Incident report"
    COMPLIANCE_REPORT = "compliance_report", "Compliance report (PDF)"


class DispatchChannel(models.TextChoices):
    EMAIL = "email", "Email"
    WEBHOOK = "webhook", "Webhook"


class ApiScope(models.TextChoices):
    READ_TASKS = "tasks:read", "Read tasks"
    WRITE_TASKS = "tasks:write", "Write tasks"
    READ_LOG = "log:read", "Read manager log"
    WRITE_LOG = "log:write", "Write manager log"
    READ_EXPORTS = "exports:read", "Read exports"
    WRITE_EXPORTS = "exports:write", "Request exports"
    READ_LOCATIONS = "locations:read", "Read locations"
    READ_NOTIFICATIONS = "notifications:read", "Read notifications"
    WRITE_NOTIFICATIONS = "notifications:write", "Clear notifications"
    READ_CORRECTIVE_ACTIONS = "corrective_actions:read", "Read corrective actions"
    WRITE_CORRECTIVE_ACTIONS = "corrective_actions:write", "Manage corrective actions"
    READ_ANALYTICS = "analytics:read", "Read analytics & scorecards"
    READ_ROLLOUTS = "rollouts:read", "Read template rollouts"
    WRITE_ROLLOUTS = "rollouts:write", "Launch template rollouts"
    READ_CERTIFICATIONS = "certifications:read", "Read certifications"
    WRITE_CERTIFICATIONS = "certifications:write", "Manage certifications"
    READ_LABOR = "labor:read", "Read labor / who's-on roster"
    WRITE_LABOR = "labor:write", "Sync labor integrations"
    READ_INTEGRATIONS = "integrations:read", "Read integrations"
    WRITE_INTEGRATIONS = "integrations:write", "Manage integrations"
