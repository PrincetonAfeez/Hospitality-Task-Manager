# Shift OS

Hospitality Task Manager built from `Hospitality Task Manager.md`: a Django + HTMX shift operating system for independent restaurants and bars.

- Multi-tenant organization, location, membership, station, shift, template, task, evidence, manager log, handoff, notification, 86 board, incident, service-standard, escalation, import/export, integration, support, retention, audit, domain-event, outbox, API-token, and offline-conflict models.
- Guarded shift and task transition methods with audit/domain/outbox side effects.
- Transactional services shared by web, API, and Celery tasks.
- Mobile-first HTMX dashboard for opening/running/closing work, station tasks, evidence, manager log, 86 board, incidents, and handoff.
- DRF `/api/v1/` endpoints for locations, dashboards, tasks, task transitions, manager-log entries, notifications, corrective actions, analytics, CSV exports, offline replay, **labor** (providers / who’s-on / sync), and **integrations** (connect / disconnect / sync), with a machine-readable OpenAPI schema at `/api/v1/schema/` (drf-spectacular).
- **Corrective actions (CAPA):** incidents and standard misses auto-raise a tracked fix that is owned, due, resolved with a root cause, and independently verified (separation of duties). Overdue actions escalate. This closes the loop that left incidents and misses as terminal records.
- **Compliance analytics & scorecards:** a per-location scorecard (task completion, on-time rate, evidence pass rate, standard misses, CAPA aging, override frequency, a directional 0–100 compliance score) over a trailing window, plus a worst-first rollup across a viewer's locations (score-then-cap: up to 500 sites scored, worst 50 returned — web and API share `ROLLUP_SCORE_LIMIT` / `ROLLUP_RESULT_LIMIT`). Read-only aggregation in `shifts/analytics.py`; task windows use the venue's business date. `GET /api/v1/analytics/` (rollup) and `/api/v1/analytics/<location>/`; manager web page at `/locations/<id>/scorecard/`; multi-unit home at `/regions/`.
- **Region/District hierarchy:** an org tier above Location. A `RegionMembership` (area manager) or `OrganizationMembership` (multi-region owner) grants a capability tier across every location in the region/org, without a row per site. Additive to the per-location `Membership` model, which is untouched; effective access at a location is the highest tier any source grants (see `shifts/policies.py::effective_tier`). The scorecard rollup automatically spans a regional manager's locations.
- **Labor schedulers:** read-only “who’s on” adapters for **7shifts**, **HotSchedules**, **Sling**, and **When I Work** (`shifts/labor.py`). Credentials live on `IntegrationConnection` (Fernet-sealed); roster rows are `RosterAssignment`. Managers connect/sync/disconnect at `/integrations/`; the dashboard shows an on-duty strip plus covers/sales from the latest POS/reservation import. `FakeLaborGateway` / `LABOR_USE_FAKE` for local and CI (production refuses fake labor unless `LABOR_ALLOW_FAKE=1`). HotSchedules uses settings-only `HOTSCHEDULES_API_BASE` (tenant `api_base` ignored); labor HTTP is SSRF-pinned like webhooks.
- **Industry packs:** signup can seed full-service / bar / QSR / café opening+closing checklists (`shifts/industry_packs.py`).
- **Notifications beyond email:** opt-in SMS (`SMS_BACKEND=fake|twilio`) and Web Push (`PushSubscription` + VAPID); endpoints are allowlisted to known push hosts. Install `requirements-notify.txt` for real `pywebpush` delivery. Weekly owner email (scorecard + CAPAs + cert gaps) runs on Celery beat Mondays.
- **PWA:** service worker at `/sw.js` precaches static assets; install prompt for Add to Home Screen.
- **Template rollout governance:** publish a `LibraryTemplateVersion` across every location in a region or organization, tracking per-location `applied`/`diverged`/`failed` (a location that locally edited an imported item is preserved, not overwritten). Authorisation is by target — the caller must hold MANAGER+ at every location the rollout touches, so an area manager clears only their region. Queued to a worker (`run_template_rollout`) like exports, so it needs a running broker in production. `POST /api/v1/rollouts/`; manager web pages at `/governance/` and `/rollouts/<id>/`.
- **PDF compliance reports:** a dated, printable compliance record for a location over a window — scorecard metrics, corrective-action log, incidents, evidence summary, override counts — that a manager can hand to a health inspector. Pure-Python (`reportlab`, no system libraries) in `shifts/reports.py`. Instant inline download at `/locations/<id>/compliance.pdf`; also available async through the export pipeline (`ExportKind.COMPLIANCE_REPORT`).
- **Training & certifications:** attach SOPs / videos / links (`TrainingResource`) to checklist items so staff see *how* to do a task on the card, not just that it's due. Track staff credentials (`CertificationType` / `Certification`) with expiry that defaults from the type; a twice-daily sweep warns holders and their managers before a card lapses, and required-cert *gaps* surface on the dashboard and a per-location certifications page. `GET/POST /api/v1/certifications/`; web at `/locations/<id>/certifications/`.
- **AI shift summaries:** a manager can generate a plain-language handoff briefing from a frozen packet at the click of a button — it leads with anything blocking or unresolved and is grounded in the packet's structured snapshot (tasks, blockers, carry-forward, 86'd items, incidents), so it can never drift from what was frozen. Runs on an LLM adapter (`shifts/ai.py`): a deterministic, offline `FakeLLM` by default (no key, fully testable) and a real `AnthropicLLM` (Claude) when `AI_PROVIDER=anthropic`. Cached on the packet and regenerated only on demand.
- **Operability baseline:** unauthenticated `GET /healthz` (liveness — dependency-free, so a slow database never triggers a restart loop) and `GET /readyz` (readiness — round-trips the database, returns 503 when it can't so a load balancer stops routing). Optional Sentry error tracking, wired only when `SENTRY_DSN` is set and `sentry-sdk` is installed (a no-op otherwise, PII off). A DB-agnostic `manage.py backup` snapshot (gzipped `dumpdata`, restorable with `loaddata`). And GDPR/CCPA offboarding: `export_tenant` (a portable JSON download of an org's records, self-serve at `/settings/export/` for owners, or `manage.py export_tenant <id>`) and `manage.py delete_tenant <id> --reason …` for erasure — which purges file blobs, clears the append-only audit trail through its sanctioned escape hatch, drops the PROTECT edges, cascades every tenant row, and removes users whose only tie was that restaurant.
- **Team onboarding & guided setup:** an owner or manager invites teammates by email from `/team/`; each invite is a single-use, time-boxed `prefix.secret` link (`Invitation` stores only a SHA-256 digest, same shape as API tokens). Accepting at `/invite/<token>/` creates the account (a new user sets a password; an existing one is just granted the membership) and signs them in — no admin account-provisioning. A guided-setup checklist at `/setup/` computes its steps from live data (checklist built, team invited, a certification tracked, a service standard defined, a card on file), so a step ticks off the moment the underlying thing exists rather than tracking a separate flag. Owners cannot be minted by invitation, and inviting an existing member is refused.
- **Notification delivery:** notifications no longer die in the database. A daily digest (`send_daily_digests`) emails each user a morning briefing of unread notifications, overdue corrective actions, open incidents, and — for managers — certification gaps. A **weekly owner email** summarizes scorecard / CAPAs / cert gaps. Urgent verbs can also email, SMS, or push immediately when opted in (`NotificationPreference`); defaults keep existing tenants quiet. Per-user preferences at `/settings/notifications/`.
- **Billing & monetization:** a priced plan catalog (`Plan` — a flat base plus per-seat metering over an included allotment; seeded Starter $29 + $3/seat and flat Pro $49), seats metered from active memberships, and per-period `Invoice`/`Payment` records. A **simulated** card form (`/billing/pay/`) collects payment through the gateway adapter with no real money and no PAN stored — only brand + last four are kept, and specific test tails decline to exercise the failure path. **Dunning** runs the past-due queue on a beat: retry collection, email the owner, and cancel once `BILLING_DUNNING_MAX_ATTEMPTS` is spent; `close_billing_periods` charges lapsed periods and advances them. Everything runs on `FakeGateway` locally; Stripe remains the production boundary (real card collection goes through hosted checkout, never this form).
- **Self-serve onboarding & billing:** a public `/signup/` stands up a whole independent restaurant in one step — user, organization, location, owner membership, an industry-pack checklist + today's shift, and a trialing subscription — then signs the owner in. Billing runs against a gateway adapter (`shifts/billing.py`): `FakeGateway` drives the entire trial → checkout → cancel → webhook flow locally (dev/tests), `StripeGateway` for production (`BILLING_GATEWAY=stripe`). A soft, opt-in paywall gates only orgs that actually have a `Subscription` (canceled or expired trial → paywall; trialing → banner), so subscription-less internal tenants are never locked out. Web at `/billing/`; webhook at `/billing/webhook/`.
- **Terms & privacy** at `/terms/` and `/privacy/` (linked from signup); GDPR export/erase from **Settings → Export** (`/settings/export/`).
- Session and `Bearer` API-token authentication with per-token scopes (including `labor:*` and `integrations:*`).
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

## Deploy (production)

`runserver` is dev-only. Production runs the WSGI app under gunicorn and the
async pipeline under Celery — see the `Procfile`:

```text
web:     gunicorn config.wsgi --bind 0.0.0.0:$PORT --workers 3 --timeout 60
worker:  celery -A config worker -l info
beat:    celery -A config beat -l info
release: python manage.py migrate --noinput
```

Set `DJANGO_ENV=production`, `SECRET_KEY`, `EMAIL_HOST`, `DATABASE_URL`
(PostgreSQL), `REDIS_CACHE_URL`, `FIELD_ENCRYPTION_KEY`, a non-localhost
`CELERY_BROKER_URL`, `BILLING_WEBHOOK_SECRET` (boot fails if it is left at
the dev default), and `MEDIA_DURABLE=1` after mounting durable shared storage
at `MEDIA_ROOT` (or wiring an object-store backend). For real payments set
`BILLING_GATEWAY=stripe` with `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, and
price IDs — or explicitly `BILLING_ALLOW_FAKE=1` for a non-charging deploy.
Leave `LABOR_USE_FAKE` unset in production (or set `LABOR_ALLOW_FAKE=1` only for
demo-only deploys). Static files are served by whitenoise after `collectstatic`.
**`MEDIA_ROOT` (evidence photos) must not be served from a public path** — the
app streams evidence only through the access-controlled `/evidence/<id>/`
view; a permissive `/media/` mount would bypass that.

## Configuration

Settings are environment-driven (`django-environ`), and **production is the default posture**:

| Variable | Default | Notes |
| --- | --- | --- |
| `DJANGO_ENV` | `production` | `development` is the only value that permits `DEBUG=True` and relaxes cookie/HSTS/SSL settings. |
| `SECRET_KEY` | *(required)* | Mandatory unless `DJANGO_ENV=development`. There is no insecure fallback in production. |
| `DEBUG` | `False` | Booting with `DEBUG=True` outside development raises `ImproperlyConfigured`. |
| `DATABASE_URL` | *(SQLite)* | **PostgreSQL required in production.** Use for anything concurrent — see below. |
| `CELERY_BROKER_URL` | `redis://localhost:6379/0` | **Required non-localhost in production.** |
| `EVIDENCE_MAX_BYTES` | `10485760` | Upload cap for photo evidence. Enforced by size-limited upload handlers and Content-Length pre-check; still cap the body at the reverse proxy. |
| `REDIS_CACHE_URL` | — | **Required in production.** Shared cache for rate limits across gunicorn workers. |
| `FIELD_ENCRYPTION_KEY` | — | **Required in production.** Fernet key for `IntegrationConnection` secrets (`Fernet.generate_key()`). |
| `BILLING_GATEWAY` | `fake` | Production refuses `fake` unless `BILLING_ALLOW_FAKE=1`. Stripe needs secret, webhook secret, and price IDs. |
| `LABOR_USE_FAKE` | `true` in dev/tests | Forces `FakeLaborGateway` for all labor providers. Production refuses unless `LABOR_ALLOW_FAKE=1`. |
| `HOTSCHEDULES_API_BASE` | HotSchedules partner HTTPS URL | Settings-only labor egress base (tenant `config.api_base` is ignored). |
| `SMS_BACKEND` | `fake` | `twilio` requires `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`. |
| `WEB_PUSH_VAPID_*` | empty | Set private/public/subject for real browser push; install `requirements-notify.txt`. |
| `WEB_PUSH_ALLOWED_HOST_SUFFIXES` | FCM/Mozilla/Apple/WNS | Comma-separated host suffixes accepted for push subscriptions. |
| `AI_PROVIDER` | `fake` | `anthropic` needs `ANTHROPIC_API_KEY` + `requirements-ai.txt`. |
| `SENTRY_DSN` | — | Optional; install `requirements-observability.txt`. Production fails closed if DSN set without the package. |
| `PUBLIC_BASE_URL` | localhost | **Required non-localhost in production.** Used for invitation / ops email links. |
| `MEDIA_DURABLE` | `false` (dev/tests) | **`1` required in production** after durable `MEDIA_ROOT` / object-store is mounted. Boot fails closed without it. |
| `OPS_ALERT_EMAIL` | — | Inbox for GDPR erasure requests (falls back to `DEFAULT_FROM_EMAIL`). |
| `NUM_PROXIES` | `0` | Trusted reverse-proxy hop count for client IP. Fail closed to `REMOTE_ADDR` if the XFF chain is too short. |
| `EVIDENCE_MAX_PIXELS` | `50000000` | Decompression-bomb ceiling: a small file can declare a huge canvas. |
| `WEBHOOK_TIMEOUT_SECONDS` | `5.0` | Outbox delivery timeout; `drain_outbox` runs every 30s. |
| `EMAIL_HOST` | *(required in production)* | Handoff dispatch sends mail; boot fails without it unless `EMAIL_BACKEND` is set explicitly. Dev prints to the console. |
| `CSRF_TRUSTED_ORIGINS` | *(derived from `ALLOWED_HOSTS`)* | Needed once TLS terminates at a proxy, or every form POST 403s. |

### Python dependencies

```powershell
pip install -r requirements.txt                 # core runtime
pip install -r requirements-dev.txt             # pytest, ruff, coverage (local/CI)
pip install -r requirements-ai.txt              # optional Anthropic summaries
pip install -r requirements-observability.txt   # optional Sentry
pip install -r requirements-notify.txt          # optional real Web Push (pywebpush)
```

### PostgreSQL and row locking

SQLite has no row-level locking, so `select_for_update()` is a **silent no-op** there.
`shifts.services.locked()` applies locking only where the backend supports it, and
`settings.DB_SUPPORTS_ROW_LOCKING` reflects this. Concurrent shift and task writes are
only serialised on PostgreSQL; SQLite is for local development only.

## Background jobs

Celery beat drives the scheduled jobs (`config/settings.py::CELERY_BEAT_SCHEDULE`):

| Job | Interval | Purpose |
| --- | --- | --- |
| `sweep_overdue` | 5 min | Mark due tasks overdue on live shifts. |
| `materialize_upcoming` | 15 min | Fill tasks into scheduled shifts. |
| `expand_recurring_rules` | 1 hr | Turn `RecurringRule` rows into concrete `Shift` rows across the horizon. |
| `drain_outbox` | 30 s | Publish `OutboxEvent` rows with backoff. |
| `sweep_escalations` | 2 min | Fire `EscalationRule` crossings, honouring quiet hours. |
| `apply_retention_policies` | daily | Purge data past its `DataRetentionPolicy` window. |
| `sweep_certification_expiry` | 12 hr | Warn holders and managers before certs lapse. |
| `send_daily_digests` | daily (`DIGEST_HOUR`) | Email each user their operational briefing. |
| `send_weekly_owner_emails` | weekly Mon | Owner scorecard / CAPA / cert-gap brief. |
| `close_billing_periods` | daily | Charge active subscriptions whose period has ended. |
| `run_dunning` | daily | Retry past-due collections; notify and eventually cancel. |
| `reconcile_pending_jobs` | 2 min | Re-run PENDING exports/rollouts/dispatches after broker blips. |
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
python -m pytest                      # full suite, coverage gate at 80%
DATABASE_URL=postgres://... python -m pytest   # and again on the real database
python manage.py migrate
python manage.py backup --output-dir backups   # CI also smokes the portable backup artifact
DJANGO_ENV=production SECRET_KEY=... EMAIL_HOST=... DATABASE_URL=postgres://... REDIS_CACHE_URL=redis://... CELERY_BROKER_URL=redis://broker:6379/0 FIELD_ENCRYPTION_KEY=... BILLING_ALLOW_FAKE=1 MEDIA_DURABLE=1 python manage.py check --deploy --fail-level WARNING
DJANGO_ENV=production SECRET_KEY=... EMAIL_HOST=... DATABASE_URL=postgres://... REDIS_CACHE_URL=redis://... CELERY_BROKER_URL=redis://broker:6379/0 FIELD_ENCRYPTION_KEY=... BILLING_ALLOW_FAKE=1 MEDIA_DURABLE=1 python manage.py collectstatic --noinput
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
- **Integration secrets.** `IntegrationConnection.encrypted_secrets` is Fernet-sealed
  at rest (`shifts/crypto.py`). Set `FIELD_ENCRYPTION_KEY` in production; a wrong or
  rotated key fails closed rather than wiping ciphertext.
- **Service worker.** Rendered by a view at `/sw.js`, not served from `/static/`: a
  worker's scope is capped by its own path, and the precache list must resolve to the
  same hashed URLs the pages request. Caches static assets only, never navigations. Do
  not add credentialed responses — a shared floor tablet would serve one user's dashboard
  to the next.
- **Backup & restore.** `manage.py backup` writes a gzipped `dumpdata`
  snapshot plus a sibling `*.media.tar.gz` when `MEDIA_ROOT` has files; it
  snapshots `auth.User` too (password hashes, emails), so the files must be
  written to an access-controlled path and encrypted before they leave the
  host. **Restore** into an empty database is `gunzip -c backup.json.gz |
  python manage.py loaddata --format=json -` after `migrate`, then
  `tar -xzf backup.media.tar.gz -C /` (or extract `media/` over `MEDIA_ROOT`).
  This portable snapshot is a floor; for point-in-time recovery rely on the
  database provider's physical backups. CI smokes the backup artifact; dated
  drill notes live in `docs/RESTORE_DRILL.md`. RTO/RPO: `docs/DISASTER_RECOVERY.md`.
  SLOs: `docs/SLOS.md`. Internal security review: `docs/SECURITY_REVIEW.md`.
- **Incident response.** `/readyz` is the readiness signal to wire a monitor to;
  page a human on sustained failure. Errors surface in Sentry when `SENTRY_DSN`
  is set (and `sentry-sdk` is installed — production fails closed if the DSN is
  set without the package), and every log line carries an `X-Request-ID` for
  correlation. On-call ownership and status communications: see
  `docs/INCIDENT_RESPONSE.md`.
- **Durable media.** Production requires `MEDIA_DURABLE=1` after mounting a
  shared/persistent volume at `MEDIA_ROOT` (or wiring an object-store backend
  into `STORAGES['default']`). Ephemeral container disks lose evidence on
  redeploy.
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
- **Web-surface hardening.** DRF endpoints are throttled (`1000/h` user,
  `20/h` anon); the session-auth web views (login, signup, invite-accept,
  payment, AI generation) are rate-limited via `shifts.ratelimit` against the
  configured cache — **set `REDIS_CACHE_URL` in production** so the limit is
  shared across workers (LocMem is per-process). A CSP (`script-src 'self'`,
  `frame-ancestors 'none'`) and `Referrer-Policy`/`nosniff` are added by
  `shifts.middleware.SecurityHeadersMiddleware`. Self-serve password reset is at
  `/accounts/password_reset/`. Evidence photos are served only through the
  membership-checked `/evidence/<id>/` view.
- **Webhook delivery is SSRF-guarded and signed.** The destination is tenant config
  posted server-side, so `shifts.webhooks.validate_webhook_url` runs at delivery
  time (the authoritative check, because `objects.create()` skips `clean()`):
  http(s) only, no embedded credentials, and the host must not resolve to a
  private/loopback/link-local/reserved address. Delivery dials the validated IP
  with the original Host header (and TLS SNI) so a DNS rebind between check and
  connect cannot retarget the socket. A `signing_secret` on the integration is
  **required** before any payload is sent (`X-ShiftOS-Signature`).
  Labor HTTP and Web Push subscribe/send reuse the same public-IP / allowlist
  posture (`upsert_integration` calls `full_clean()` before save).
- **Deploy rollback.** Prefer expand/contract migrations; destructive removals
  in this repo use `RunPython.noop` reverse deliberately — restore from the
  pre-deploy backup rather than `migrate` backwards across data-dropping steps.
  Platform rollback = redeploy the previous release artifact + restore DB/media
  if the forward migration was destructive (see `docs/DISASTER_RECOVERY.md`).

## Scope Notes

The current build is a complete foundation and working operating-floor slice. Async
operational exports are CSV (and related tabular formats) written to configured file
storage; **compliance PDF reports** are a separate path (`shifts/reports.py`, web
`/locations/<id>/compliance.pdf`, and `ExportKind.COMPLIANCE_REPORT`). The outbox
posts signed JSON to connected webhook integrations, and events with no connected
subscriber land in `NO_SUBSCRIBER` rather than `SENT`. POS/reservation imports are
recorded verbatim without projection onto domain objects. GDPR `export_tenant`
includes roster assignments, notification prefs (email/SMS/push), and push
subscriptions for location, org, and region members.

Photo evidence is online-only: it needs a live multipart upload, so the client refuses to
queue a completion carrying a file rather than silently losing the image. Text and numeric
readings queue normally. See ADR 0002.

**Accepted limitations (not product gaps):** single-region deploy; no SSO/SAML/SCIM
or MFA in this release (password + session/API-token auth only — MFA is an
accepted risk for independent-restaurant deployments); no malware/AV scanner on
uploads (type/size/decompression checks only); no mobile native apps; English UI;
Celery beat is a singleton by ops convention (one `beat` process in the Procfile);
Dependabot watches `requirements.txt` ranges rather than a hashed lockfile;
provider physical DB backups are the PITR path — `manage.py backup` is the
portable floor; platform buildpacks/Procfile deploy (no first-party Dockerfile);
exhausted Celery tasks surface via logs/Sentry plus the PENDING reconcile sweep
rather than a separate DLQ product; APM/slow-query and queue-depth monitors are
wired at the host/provider layer; signup may reveal that an email is already
registered; GDPR JSON export caps very large audit histories and references
evidence by storage path (blobs travel with the media backup); no first-party
WebSocket/realtime channel (PWA + optional Web Push only).
