from celery import shared_task

from .enums import ShiftState
from .models import HandoffDispatch, Shift
from .services import materialize_shift_tasks, sweep_overdue_tasks


@shared_task
def sweep_overdue():
    return {"swept": sweep_overdue_tasks()}


@shared_task
def materialize_upcoming():
    shifts = Shift.objects.filter(state=ShiftState.SCHEDULED).select_related("template", "location")
    created = 0
    for shift in shifts:
        created += materialize_shift_tasks(shift)
    return {"created": created}


@shared_task
def dispatch_handoff(dispatch_id: int):
    dispatch = HandoffDispatch.objects.select_related("packet").get(pk=dispatch_id)
    if dispatch.dispatched_at:
        return {"already_dispatched": dispatch_id}
    dispatch.status = "sent"
    dispatch.save(update_fields=["status", "updated_at"])
    return {"dispatched": dispatch_id}
