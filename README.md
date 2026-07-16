# Shift OS

Hospitality Task Manager built from `Hospitality Task Manager.md`: a Django + HTMX shift operating system for independent restaurants and bars.

- Multi-tenant organization, location, membership, station, shift, template, task, evidence, manager log, handoff, notification, 86 board, incident, service-standard, escalation, import/export, integration, support, retention, audit, domain-event, outbox, API-token, and offline-conflict models.
- Guarded shift and task transition methods with audit/domain/outbox side effects.
- Transactional services shared by web, API, and Celery tasks.
- Mobile-first HTMX dashboard for opening/running/closing work, station tasks, evidence, manager log, 86 board, incidents, and handoff.
- DRF `/api/v1/` endpoints for locations, dashboards, tasks, task transitions, manager-log entries, notifications, and offline replay.
- Session and `Bearer` API-token authentication with per-token scopes.
- Demo seed data for a realistic dinner service.

## Run Locally

```powershell
copy .env.example .env     # DJANGO_ENV=development, DEBUG=True
python manage.py migrate
python manage.py seed_demo
python manage.py runserver 127.0.0.1:8000
```

Demo login:

```text
owner@example.com
shiftos-demo
```

## Configuration

Settings are environment-driven (`django-environ`), and **production is the default posture**:

| Variable | Default | Notes |
| --- | --- | --- |
| `DJANGO_ENV` | `production` | `development` is the only value that permits `DEBUG=True` and relaxes cookie/HSTS/SSL settings. |
| `SECRET_KEY` | *(required)* | Mandatory unless `DJANGO_ENV=development`. There is no insecure fallback in production. |
| `DEBUG` | `False` | Booting with `DEBUG=True` outside development raises `ImproperlyConfigured`. |
| `DATABASE_URL` | *(SQLite)* | **Use PostgreSQL for anything concurrent** — see below. |
| `CELERY_BROKER_URL` | `redis://localhost:6379/0` | |
| `EVIDENCE_MAX_BYTES` | `10485760` | Upload cap for photo evidence. |

### PostgreSQL and row locking

SQLite has no row-level locking, so `select_for_update()` is a **silent no-op** there.
`shifts.services.locked()` applies locking only where the backend supports it, and
`settings.DB_SUPPORTS_ROW_LOCKING` reflects this. Concurrent shift and task writes are
only serialised on PostgreSQL; SQLite is for local development only.

## Background jobs

Celery beat drives six jobs (`config/settings.py::CELERY_BEAT_SCHEDULE`):

| Job | Interval | Purpose |
| --- | --- | --- |
| `sweep_overdue` | 5 min | Mark due tasks overdue on live shifts. |
| `materialize_upcoming` | 15 min | Fill tasks into scheduled shifts. |
| `expand_recurring_rules` | 1 hr | Turn `RecurringRule` rows into concrete `Shift` rows across the horizon. |
| `drain_outbox` | 30 s | Publish `OutboxEvent` rows with backoff. |
| `sweep_escalations` | 2 min | Fire `EscalationRule` crossings, honouring quiet hours. |
| `apply_retention_policies` | daily | Purge data past its `DataRetentionPolicy` window. |

```powershell
celery -A config worker -l info
celery -A config beat -l info
```

## Verification

```powershell
python manage.py check
python -m ruff check .
python -m pytest
DJANGO_ENV=production SECRET_KEY=... python manage.py check --deploy
```

## Operational notes

- **Audit trail.** `AuditEvent` is append-only at the application layer (instance and
  queryset `delete`/`update` both raise). This is a safety net, not a security boundary:
  withhold `DELETE` on that table from the application's database role. The only
  sanctioned removal path is `AuditEvent.objects.purge_for_retention()`, used by the
  retention job.
- **Integration secrets.** `IntegrationConnection.encrypted_secrets` is only encrypted if
  a KMS-backed field is configured. Until then, treat that table as sensitive at rest.
- **Service worker.** Caches static assets only, never navigations. Do not add
  credentialed responses to `sw.js` — a shared floor tablet would serve one user's
  dashboard to the next.

## Scope Notes

The current build is a complete foundation and working operating-floor slice. Exports
are generated as CSV synchronously (PDF rendering and object-storage offload are not yet
implemented), the webhook outbox transport logs rather than posts, and POS/reservation
imports are recorded verbatim without projection onto domain objects.
