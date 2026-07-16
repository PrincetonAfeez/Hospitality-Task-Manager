"""Domain enumerations for Shift OS.

Every constrained value set in the domain lives here as a Django choices type,
so the database, forms, serializers, and the state machines all share one
definition. IntegerChoices are used where ordering matters (capability tiers,
priority) so comparisons like `tier >= MANAGER` are meaningful.
"""
from django.db import models


class ShiftType(models.TextChoices):
    BRUNCH = "brunch", "Brunch"
    LUNCH = "lunch", "Lunch"
    DINNER = "dinner", "Dinner"
    LATE = "late", "Late night"


class OperationalRole(models.TextChoices):
    """What kind of work a person does. Scopes WHICH checklist tasks they see."""
    BARTENDER = "bartender", "Bartender"
    SERVER = "server", "Server"
    HOST = "host", "Host"
    KITCHEN = "kitchen", "Kitchen"
    MANAGER = "manager", "Manager"


class CapabilityTier(models.IntegerChoices):
    """What a person is ALLOWED to do. Orthogonal to operational role.

    Integer-backed and ordered so authorization reads as `tier >= MANAGER`.
    """
    STAFF = 10, "Staff"
    MANAGER = 20, "Manager"
    OWNER = 30, "Owner"


class ShiftState(models.TextChoices):
    SCHEDULED = "scheduled", "Scheduled"
    OPENING = "opening", "Opening"
    OPEN = "open", "Open"
    CLOSING = "closing", "Closing"
    CLOSED = "closed", "Closed"
    HANDED_OFF = "handed_off", "Handed off"
    CANCELLED = "cancelled", "Cancelled"


class TaskStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In progress"
    COMPLETED = "completed", "Completed"
    VERIFIED = "verified", "Verified"
    OVERDUE = "overdue", "Overdue"
    SKIPPED = "skipped", "Skipped"


# Task states that count as "done enough" to no longer block a phase exit.
TERMINAL_OR_DONE = (TaskStatus.COMPLETED, TaskStatus.VERIFIED, TaskStatus.SKIPPED)


class Priority(models.IntegerChoices):
    LOW = 10, "Low"
    MEDIUM = 20, "Medium"
    HIGH = 30, "High"
    CRITICAL = 40, "Critical"


class VerificationKind(models.TextChoices):
    PHOTO = "photo", "Photo"
    TEMPERATURE = "temperature", "Temperature"
    SIGNATURE = "signature", "Signature"


class LogCategory(models.TextChoices):
    INCIDENT = "incident", "Incident"
    CALL_OUT = "call_out", "Call-out"
    VIP = "vip", "VIP"
    EQUIPMENT = "equipment", "Equipment"
    FOLLOW_UP = "follow_up", "Follow-up"
    NOTE = "note", "Note"


class LogStatus(models.TextChoices):
    OPEN = "open", "Open"
    RESOLVED = "resolved", "Resolved"


class AuditVerb(models.TextChoices):
    """Past-tense domain events. Written as a side effect of every transition,
    which is exactly what makes the activity feed a free byproduct."""
    SHIFT_OPENING = "shift.opening", "Shift opening started"
    SHIFT_OPENED = "shift.opened", "Shift opened"
    SHIFT_FORCE_OPENED = "shift.force_opened", "Shift force-opened"
    SHIFT_CLOSING = "shift.closing", "Shift closing started"
    SHIFT_CLOSED = "shift.closed", "Shift closed"
    SHIFT_HANDED_OFF = "shift.handed_off", "Shift handed off"
    SHIFT_CANCELLED = "shift.cancelled", "Shift cancelled"
    TASK_CLAIMED = "task.claimed", "Task claimed"
    TASK_COMPLETED = "task.completed", "Task completed"
    TASK_VERIFIED = "task.verified", "Task verified"
    TASK_OVERDUE = "task.overdue", "Task marked overdue"
    TASK_SKIPPED = "task.skipped", "Task skipped"
    LOG_CREATED = "log.created", "Manager log entry created"
    LOG_RESOLVED = "log.resolved", "Manager log entry resolved"
