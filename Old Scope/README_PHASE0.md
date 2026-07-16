# Phase 0 — Domain Layer

This is the heart of Shift OS: the domain model with both state machines, the
two-axis membership/authorization, and the append-only audit substrate the
activity feed rides on. It's written to drop into a standard Django project as
an app named `shifts`.

## Files

| File | What it is |
|---|---|
| `shifts/enums.py` | All constrained value sets (Django choices). Integer-backed where ordering matters (capability tier, priority). |
| `shifts/models.py` | The domain. `Shift` and `TaskInstance` are `django-fsm` state machines; every transition writes an `AuditEvent`. |
| `shifts/permissions.py` | The single contextual-authorization module. `(user, location) -> roles + tier`. Web and API both call this. |
| `shifts/tasks.py` | Celery job skeletons (`sweep_overdue`, `materialize_upcoming`, `dispatch_handoff`) showing the idempotency/locking/dedup patterns. |

## How it maps to the architecture

- **Two state machines, one seam.** `Shift.required_open_tasks_done()` queries `TaskInstance` states — the only coupling. The shift decides which task set is live; tasks report their own completion.
- **`protected=True` FSM fields.** State can't be assigned directly anywhere; the only path through a machine is its transition methods, so guards and audit writes can't be bypassed.
- **The feed is a byproduct.** Every transition calls `AuditEvent.record(...)`. The activity feed is just `AuditEvent.objects.filter(location=...)` — nothing to emit by hand, nothing to forget.
- **Two-axis roles.** `Membership` carries `operational_role` (which tasks you see) and `capability_tier` (what you may do), independently.
- **Idempotent materialization.** The unique `(shift, template_item)` constraint means re-running the scheduler can't duplicate tasks.
- **Projection-then-snapshot.** `Shift.hand_off()` freezes `build_handoff_payload()` into the `Handoff.content` JSON at dispatch.

## One thing to internalize

Always call a transition inside a transaction so the state change and its audit
row commit together:

```python
from django.db import transaction

with transaction.atomic():
    task.complete(by=request.user)
    task.save()
```

`tasks.py` already does this; do the same in views and the API.

## Dependencies

```
django
django-fsm
psycopg[binary]      # PostgreSQL
celery
redis
Pillow               # Verification.photo ImageField
```

## To make it runnable (the rest of Phase 0)

1. `django-admin startproject config .` and add `"shifts"` to `INSTALLED_APPS`.
2. Point `DATABASES` at PostgreSQL; env-driven settings (`django-environ`).
3. `python manage.py makemigrations shifts && migrate`.
4. Register the models in `shifts/admin.py` (free CRUD to exercise the domain).
5. Add a `seed_checklists` management command for the starter library.
6. Tests on the machines — the highest-value coverage in the whole project:
   - guard blocks: `complete()` refuses without evidence when required;
     `open_service()` refuses with a blocking opening task incomplete.
   - side effects fire: each transition writes the expected `AuditEvent`;
     `force_open()` creates the flagged log entry; `hand_off()` snapshots.
   - automatic edge: a task past `due_at` flips to `OVERDUE` on `sweep_overdue`,
     and a concurrent `complete()` wins cleanly (no corrupt dual state).

## Celery Beat schedule (Phase 1 — drop into settings once Celery is wired)

```python
from celery.schedules import crontab

CELERY_BEAT_SCHEDULE = {
    "sweep-overdue": {
        "task": "shifts.tasks.sweep_overdue",
        "schedule": crontab(minute="*/5"),
    },
    "materialize-upcoming": {
        "task": "shifts.tasks.materialize_upcoming",
        "schedule": crontab(minute="*/15"),
    },
}
```
