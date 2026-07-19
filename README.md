# Shift OS

Hospitality Task Manager built from `Hospitality Task Manager.md`: a Django + HTMX shift operating system for independent restaurants and bars.

- Multi-tenant organization, location, membership, station, shift, template, task, evidence, manager log, handoff, notification, 86 board, incident, service-standard, escalation, import/export, integration, support, retention, audit, domain-event, outbox, API-token, and offline-conflict models.
- Guarded shift and task transition methods with audit/domain/outbox side effects.
- Transactional services shared by web, API, and Celery tasks.
- Mobile-first HTMX dashboard for opening/running/closing work, station tasks, evidence, manager log, 86 board, incidents, and handoff.
- DRF `/api/v1/` endpoints for locations, dashboards, tasks, task transitions, manager-log entries, notifications, corrective actions, CSV exports, and offline replay.
- **Corrective actions (CAPA):** incidents and standard misses auto-raise a tracked fix that is owned, due, resolved with a root cause, and independently verified (separation of duties). Overdue actions escalate. This closes the loop that left incidents and misses as terminal records.
- **Compliance analytics & scorecards:** a per-location scorecard (task completion, on-time rate, evidence pass rate, standard misses, CAPA aging, override frequency, a directional 0–100 compliance score) over a trailing window, plus a worst-first rollup across a viewer's locations. Read-only aggregation in `shifts/analytics.py`; task windows use the venue's business date. `GET /api/v1/analytics/` (rollup) and `/api/v1/analytics/<location>/`; manager web page at `/locations/<id>/scorecard/`.
- **Region/District hierarchy:** an org tier above Location. A `RegionMembership` (area manager) or `OrganizationMembership` (multi-region owner) grants a capability tier across every location in the region/org, without a row per site. Additive to the per-location `Membership` model, which is untouched; effective access at a location is the highest tier any source grants (see `shifts/policies.py::effective_tier`). The scorecard rollup automatically spans a regional manager's locations.
- **Template rollout governance:** publish a `LibraryTemplateVersion` across every location in a region or organization, tracking per-location `applied`/`diverged`/`failed` (a location that locally edited an imported item is preserved, not overwritten). Authorisation is by target — the caller must hold MANAGER+ at every location the rollout touches, so an area manager clears only their region. Queued to a worker (`run_template_rollout`) like exports, so it needs a running broker in production. `POST /api/v1/rollouts/`; manager web pages at `/governance/` and `/rollouts/<id>/`.
- **PDF compliance reports:** a dated, printable compliance record for a location over a window — scorecard metrics, corrective-action log, incidents, evidence summary, override counts — that a manager can hand to a health inspector. Pure-Python (`reportlab`, no system libraries) in `shifts/reports.py`. Instant inline download at `/locations/<id>/compliance.pdf`; also available async through the export pipeline (`ExportKind.COMPLIANCE_REPORT`).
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
| `EVIDENCE_MAX_BYTES` | `10485760` | Upload cap for photo evidence. Also cap the body at the reverse proxy: the app-level check trusts Content-Length. |
| `EVIDENCE_MAX_PIXELS` | `50000000` | Decompression-bomb ceiling: a small file can declare a huge canvas. |
| `WEBHOOK_TIMEOUT_SECONDS` | `5.0` | Outbox delivery timeout; `drain_outbox` runs every 30s. |
| `EMAIL_HOST` | *(required in production)* | Handoff dispatch sends mail; boot fails without it unless `EMAIL_BACKEND` is set explicitly. Dev prints to the console. |
| `CSRF_TRUSTED_ORIGINS` | *(derived from `ALLOWED_HOSTS`)* | Needed once TLS terminates at a proxy, or every form POST 403s. |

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
| `build_export` | on demand | Render a queued `ExportRun` off the request path. |

```powershell
celery -A config worker -l info
celery -A config beat -l info
```

## Verification

CI (`.github/workflows/ci.yml`) runs all of this on every push, **against both SQLite and PostgreSQL**:

```powershell
python -m ruff check .
python manage.py makemigrations --check --dry-run
python -m pytest                      # 202 tests, coverage gate at 80%
DATABASE_URL=postgres://... python -m pytest   # and again on the real database
DJANGO_ENV=production SECRET_KEY=... EMAIL_HOST=... python manage.py check --deploy --fail-level WARNING
DJANGO_ENV=production SECRET_KEY=... EMAIL_HOST=... python manage.py collectstatic --noinput
```

Two CI choices are deliberate, and both exist because a green suite lied:

- **The PostgreSQL matrix leg.** SQLite accepted an over-length column value that Postgres
  rejects with `DataError`, and `FOR UPDATE` over a nullable join is legal on one and not the
  other. A SQLite-only suite hid two guaranteed production crashes through two review rounds.
  Never let the matrix drop to one backend.
- **`collectstatic`.** The service worker's precache list is rendered through `{% static %}`,
  and hashed-asset wiring only breaks under production storage.

## Operational notes

- **Audit trail.** `AuditEvent` is append-only at the application layer (instance and
  queryset `delete`/`update` both raise). This is a safety net, not a security boundary:
  withhold `DELETE` on that table from the application's database role. The only
  sanctioned removal path is `AuditEvent.objects.purge_for_retention()`, used by the
  retention job.
- **Integration secrets.** `IntegrationConnection.encrypted_secrets` is only encrypted if
  a KMS-backed field is configured. Until then, treat that table as sensitive at rest.
- **Service worker.** Rendered by a view at `/sw.js`, not served from `/static/`: a
  worker's scope is capped by its own path, and the precache list must resolve to the
  same hashed URLs the pages request. Caches static assets only, never navigations. Do
  not add credentialed responses — a shared floor tablet would serve one user's dashboard
  to the next.
- **Retention deletes blobs, not just rows.** `FileField` never removes the underlying
  file on delete, so `apply_retention_policy` purges storage explicitly. Any new
  `FileField` must be added to that sweep or its files will outlive their retention
  window.
- **Exports run on a worker.** `request_export` queues; `build_export` renders. A year of
  audit trail is millions of rows -- never render one inline, and never buffer the whole
  CSV in memory (`_render_export` streams to a spooled temp file).
- **Offline replay is scope-gated like the online path.** It performs the same writes, so
  it carries the same `required_scope_map`. Anything `/tasks/<id>/<action>/` refuses,
  `/api/v1/offline/replay/` must refuse too — there is a parity test for this.
- **Webhook delivery is SSRF-guarded.** The destination is tenant config posted to
  server-side, so `shifts.webhooks.validate_webhook_url` runs at delivery time (the
  authoritative check, because `objects.create()` skips `clean()`): http(s) only, no
  embedded credentials, and the host must not resolve to a private/loopback/link-local/
  reserved address. The opener refuses redirects (a public URL that 302s to an internal
  one is the classic bypass). Residual risk: a webhook domain the attacker controls could
  DNS-rebind between check and connect — closing that fully needs socket-level IP pinning,
  noted in `webhooks.py`.

## Scope Notes

The current build is a complete foundation and working operating-floor slice. Exports are
CSV only (no PDF rendering) and are written to the configured file storage; the outbox
posts signed JSON to connected webhook integrations, and events with no connected
subscriber land in `NO_SUBSCRIBER` rather than `SENT`. POS/reservation imports are
recorded verbatim without projection onto domain objects.

Photo evidence is online-only: it needs a live multipart upload, so the client refuses to
queue a completion carrying a file rather than silently losing the image. Text and numeric
readings queue normally. See ADR 0002.
