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


class TaskState(models.TextChoices):
    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In progress"
    COMPLETION_PENDING_EVIDENCE = (
        "completion_pending_evidence",
        "Completion pending evidence",
    )
    COMPLETED = "completed", "Completed"
    VERIFIED = "verified", "Verified"
    OVERDUE = "overdue", "Overdue"
    SKIPPED = "skipped", "Skipped"
    REOPENED = "reopened", "Reopened"


DONE_TASK_STATES = (
    TaskState.COMPLETED,
    TaskState.VERIFIED,
    TaskState.SKIPPED,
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


class AuditVerb(models.TextChoices):
    SHIFT_OPENING = "shift.opening", "Shift opening started"
    SHIFT_OPENED = "shift.opened", "Shift opened"
    SHIFT_FORCE_OPENED = "shift.force_opened", "Shift force-opened"
    SHIFT_CLOSING = "shift.closing", "Shift closing started"
    SHIFT_CLOSED = "shift.closed", "Shift closed"
    SHIFT_FORCE_CLOSED = "shift.force_closed", "Shift force-closed"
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
    LOG_CREATED = "log.created", "Manager log created"
    LOG_RESOLVED = "log.resolved", "Manager log resolved"
    EIGHTY_SIX_UPDATED = "86.updated", "86 board updated"
    INCIDENT_LOGGED = "incident.logged", "Incident logged"
    RECOVERY_RECORDED = "recovery.recorded", "Recovery recorded"
    STANDARD_MISSED = "standard.missed", "Service standard missed"
    TOKEN_REVOKED = "token.revoked", "API token revoked"


class ConflictKind(models.TextChoices):
    IDEMPOTENT_REPLAY = "idempotent_replay", "Idempotent replay"
    STALE_BUT_LEGAL = "stale_but_legal", "Stale but legal"
    STALE_AND_ILLEGAL = "stale_and_illegal", "Stale and illegal"


class OutboxState(models.TextChoices):
    PENDING = "pending", "Pending"
    PROCESSING = "processing", "Processing"
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"
