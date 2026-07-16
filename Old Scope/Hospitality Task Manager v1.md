# Capstone Project Scope — Hospitality Shift OS

**Working name:** Shift OS (a shift operating system for independent bars & restaurants)
**Stack:** Python · Django · HTMX · PostgreSQL · Celery/Redis
**Dual purpose:** (1) a portfolio capstone that demonstrates Python + system-architecture mastery, and (2) a go-to-market product for independent LA hospitality operators.

---

## 1. The thesis

The six uploaded files pull in two directions. This scope reconciles them into one build.

- The **product files** define a real, defensible product: a shift operating system for independent, single-location bars and restaurants, organized around four verbs — *open, run, close, handoff* — with the manager log as the anchor feature and a hard list of refusals (no scheduling, inventory, payroll, deep POS, multi-location).
- The **architecture files** are a learning scaffold: a generic CLI to-do with enums, filtering, sorting, search, and CSV persistence — plus an explicit note that the *scheduler* (cron-like recurring work, concurrency, background processing) is where the real systems learning lives.

The resolution: **the hospitality shift OS is the capstone.** It is the vehicle that exercises every concept the scaffold was reaching for, applied correctly in a real domain, and it forces the genuinely hard system-architecture work (the scheduler) that a generic to-do never would.

This means the generic CLI to-do is superseded, not extended. Two corrections carry forward:

1. **`Task` does not inherit from `Account`.** That is an *is-a* error. A task is not a kind of account. The correct relationship is ownership: a task belongs to a shift → location → organization (tenant). Inheritance in this domain is rare; composition and foreign keys are the rule.
2. **Java idioms become Python idioms.** No manual getter/setter pairs (use attributes, `@property`, and Django fields). `String`/`LocalDate` become `str`/`datetime`/`date` with timezone awareness. CSV persistence becomes a relational database with migrations.

---

## 2. Product definition (condensed from the product files)

**Target user.** General managers of independent, single-location, full-service bars and restaurants, 15–50 employees. Not chains, not quick-service, not enterprise fine-dining. The operator who writes the schedule *and* calls the plumber.

**The pain.** The shift lives in the GM's head, a group text, three whiteboards, a checklist taped to a door, and a stale Google Sheet. Things fall through the cracks: ice-machine filter, 86'd items, closing side-work, temp logs three days behind when the inspector shows up.

**The product.** A shift operating system built on four verbs:

| Verb | What it covers |
|---|---|
| **Open** | Role- and area-scoped opening checklists with completion windows |
| **Run** | Live dashboard of outstanding/flagged tasks across the shift |
| **Close** | Closing checklists with evidence (photo, temperature, sign-off) |
| **Handoff** | Auto-generated summary from completed work + open log items, sent to the next manager |

**Killer feature:** the **manager log** — the digital replacement for the paper notebook by the pass. Structured entries (incident, call-out, VIP, equipment, follow-up), full-text search across shifts, and *carry-forward*: an unresolved Tuesday note about a broken ice maker stays visible until someone resolves it.

**Refusals (scope discipline — do not build).** Employee scheduling (integrate 7shifts/Homebase/Deputy, read-only), inventory, payroll/tips/time clock, deep POS integration, multi-location hierarchy and chain admin, LMS/training. These are restated in §9 as explicit out-of-scope. Saying no here is the product.

---

## 3. What "mastery" means here — concept-to-feature map

Every concept the scaffold wanted to teach maps to a real production feature. This is how the capstone proves competence without a contrived demo.

| Scaffold concept | Where it lives in the real product | What it demonstrates |
|---|---|---|
| Enums | `TaskStatus`, `Priority`, `ShiftType`, `Role`, `LogCategory`, verification states | Domain modeling with constrained value sets |
| State machine | `TaskInstance` lifecycle + `Shift` lifecycle (the four verbs) | Explicit transitions, guards, side effects, auditability |
| Filtering / sorting / search | Dashboard task views; full-text search across the manager log | ORM query design, indexing, full-text search |
| CRUD | Templates, tasks, log entries, verifications | Django views, forms, REST endpoints |
| Persistence | PostgreSQL + migrations (not CSV) | Relational modeling, schema evolution, data integrity |
| **The scheduler** | Recurring-rule → task materialization; overdue sweep; handoff dispatch | **Concurrency, background work, idempotency, timezones, retries** |
| Command-line args | Management commands (`seed_checklists`, `materialize --horizon 48h`, `backfill`) | Operational tooling |
| Validation | Form/serializer validation, transition guards, completion-window enforcement | Defensive design, invariants |

The scheduler row is the centerpiece. A generic to-do never makes you confront idempotent materialization, recurrence horizons, restaurant-local timezones, or at-least-once delivery. This product does — see §6.

---

## 4. Corrected domain model

Core entities and their relationships (ownership, not inheritance):

- **Organization** — tenant root. Single org for V1, but every tenant-scoped row carries the FK from day one. Adding the column now is cheap; retrofitting multi-tenancy later is expensive and dangerous.
- **Location** — the restaurant. (`Area`: back bar, front bar, patio — for location-aware task scoping.)
- **User** — staff or manager, belongs to an Organization.
- **Role** — bartender, server, manager, GM. Drives both RBAC *and* checklist scoping.
- **Membership** — User ↔ Location with Role (a user can hold multiple roles).
- **Shift** — one service instance; owns a lifecycle (§5). Has type (lunch/dinner), date, assigned manager.
- **ChecklistTemplate** / **ChecklistItemTemplate** — reusable, role-/area-/shift-scoped definitions. Seeded library for 30-minute time-to-value. Item flags: `requires_photo`, `requires_temp`, `completion_window`.
- **TaskInstance** — the corrected "Task." A materialized item for a specific shift, carrying the status state machine. This is what `Task` should have been.
- **Verification** — evidence attached to completion: photo, temperature reading, or signature.
- **ManagerLogEntry** — structured, searchable, carry-forward, with `OPEN → RESOLVED`.
- **Handoff** — auto-generated summary (completed checklist + open log items), delivered to the next manager.
- **TemperatureLog** — a verification specialization, exportable to PDF for health-department visits.
- **RecurringRule** — cron/RRULE-style definition that generates TaskInstances or whole checklists on a cadence (§6).
- **AuditEvent** — append-only record of every mutation (who, what, when, before/after).

**Naming discipline — two different "tasks".** The scaffold conflates them; the product must not.
- A **domain Task** (`TaskInstance`) is a checklist item a human completes during a shift.
- A **background job** is a unit of asynchronous work the scheduler runs (materialize tasks, send a handoff, sweep overdue items).
  Keep the vocabulary separate in code and docs (`TaskInstance` vs `job`/`task` in Celery terms is unavoidable, so prefer `job` in prose). This single clarification prevents a class of confusion.

---

## 5. State machines (the system-architecture proof)

**`TaskInstance` status.**

```
PENDING ──start──▶ IN_PROGRESS ──complete──▶ COMPLETED ──verify──▶ VERIFIED
   │                    │                         │
   └────skip────────────┴──────skip───────────────┘──▶ SKIPPED
   │
   └─(window closes, automatic)──▶ OVERDUE
```

Design rules that make this a real state machine, not an enum with `if`s:
- Transitions are **data** (an explicit allowed-transition table), not scattered conditionals.
- Transitions have **guards**: e.g. cannot reach `COMPLETED` if `requires_photo` and no `Verification` exists; cannot reach `VERIFIED` except by a manager role.
- Transitions have **side effects**: write an `AuditEvent`, possibly notify, possibly contribute to a handoff.
- `OVERDUE` is an **automatic** transition driven by the scheduler when `completion_window` passes — it is not user-initiated.
- Consider `django-fsm` (or a small hand-rolled transition module) so the rules are testable in isolation. The unit tests on this module are the strongest single signal of engineering maturity.

**`Shift` lifecycle (the four verbs).**

```
SCHEDULED ─▶ OPENING ─▶ OPEN ─▶ CLOSING ─▶ CLOSED ─▶ HANDED_OFF
```

The four product verbs map directly onto these phases. Entering `CLOSING`/`CLOSED` triggers handoff assembly; `HANDED_OFF` requires the handoff to have been dispatched.

**`ManagerLogEntry`.** `OPEN → RESOLVED`. Unresolved (`OPEN`) entries are the carry-forward set surfaced on subsequent shifts — implemented as a query, not a copy.

---

## 6. The scheduler (concurrency / background work)

This is the part the scaffold flagged and a generic to-do can't teach. Recommended tooling: **Celery + Celery Beat** with **Redis** as broker (alternative: `django-q2` or APScheduler — document the choice in an ADR).

Three recurring jobs:

1. **Materialization.** A periodic job (e.g. every 15 min) reads active `RecurringRule`s and creates `TaskInstance`s for upcoming shifts within a **horizon window** (e.g. next 24–48h) that don't already exist.
   - **Idempotent** — keyed on `(rule_id, target_date, scope)` with a unique constraint, so re-runs and overlapping workers never duplicate.
   - **Horizon-bounded** — never materialize infinite recurrence; only the near-future window.
   - **Timezone-correct** — restaurant-local time, not server UTC. A "5pm pre-shift" task means 5pm where the bar is.
2. **Overdue sweep.** Transitions `IN_PROGRESS`/`PENDING` tasks to `OVERDUE` once their completion window closes.
3. **Handoff dispatch.** On shift close, assemble the summary (completed items + open log entries) and send it to the next scheduled manager via email (SMS/push later) as an **at-least-once** job with retry/backoff and a dedup key.

Teaching payload: idempotency, materialization horizon, timezone correctness, at-least-once delivery + dedup, retry/backoff, and the clean separation between *scheduling* (when work runs) and the *domain task* (what the user completes).

---

## 7. Web layer — Django + HTMX, and the offline tension

**Manager web app (online).** Django + HTMX is an excellent fit. Server-rendered partials for: live-ish dashboard (polling or SSE), inline status toggles, log-entry forms, template editing. No SPA framework. Django admin gives near-free enterprise CRUD for back-office. DRF provides the JSON API for the floor app.

**The honest tension: HTMX is server-driven; the product doc calls offline "mandatory."** Flaky bar wifi is real. These two facts conflict and the resolution is an architecture decision you should make deliberately (ADR-worthy):

| Option | What it is | Trade-off |
|---|---|---|
| **A. PWA + offline-first floor app** | Web admin in HTMX (online); staff app is a PWA with IndexedDB cache + outbox sync to the same Django API | True offline; meaningfully more engineering; partly leaves the "all HTMX" constraint |
| **B. Offline-lite (recommended for the capstone)** | Service worker caches the shell + today's checklist; writes queue locally and replay on reconnect; optimistic UI | Covers the common case (short drops at the back of the bar); not full offline-first; stays close to HTMX |
| **C. Defer offline** | V1 assumes connectivity; offline is a later phase | Simplest; contradicts "mandatory," acceptable for an MVP milestone |

**Recommendation:** build to **B** for the capstone (cached today-view + queued writes), name **A** as the production target, and write the ADR so the reasoning is on record. Don't paper over this — surfacing it *is* the system-architecture maturity.

---

## 8. "Enterprise-grade / production-ready" — an honest definition

Your own product file already notes that SOC 2, SSO, SLAs, and dedicated support are not solo-buildable (SOC 2 alone is $30–80K and 6+ months). So for the capstone, "enterprise-grade" means **the engineering practices**, not the certifications:

- **Multi-tenant isolation** — org-scoped querysets enforced centrally and covered by tests that prove tenant A can never read tenant B.
- **AuthN + RBAC** — Django auth/sessions for web, token/JWT for the API; role-checked permissions.
- **Append-only audit log** — every mutation, immutable.
- **Migrations** — no destructive operations; reversible where possible.
- **Tests** — unit tests on the state machines and scheduler idempotency; integration tests on the API; meaningful coverage on the domain core (the place reviewers look).
- **CI** — GitHub Actions: `ruff` (lint), `mypy` (types), `pytest`, migration check.
- **Observability** — structured JSON logging with request IDs, health/readiness endpoints, error tracking (Sentry).
- **12-factor config** — env vars, secrets out of the repo.
- **Deployable** — Dockerized; Postgres + Redis; deploy to Fly.io/Render/Railway; backups + data export (also satisfies the PDF temp-log export).
- **Security basics** — CSRF (Django default), security headers, input validation, rate limiting.
- **ADRs** — record the load-bearing decisions: scheduler tooling, tenancy model, offline strategy, state-machine implementation.

Explicitly **out** of the capstone (and labeled as later-stage): SOC 2, SSO/SAML, SLAs, dedicated support, chain-level admin.

---

## 9. Out of scope — by design

Restating the product's refusals so scope creep has a document to lose to:

- Employee scheduling (consume 7shifts/Homebase/Deputy read-only; do not rebuild).
- Inventory management (its own category and a known trap).
- POS integration beyond read-only schedule/labor (a 6-month-per-POS project).
- Payroll, tip management, time clock (adjacent categories, different buyers).
- Multi-location hierarchies / chain admin (single-location until ~500 paying restaurants).
- Training modules / LMS / onboarding videos.

---

## 10. Phasing — each phase ends in something demonstrable

**Phase 0 — Domain core (the corrected capstone).**
Models + enums; `TaskInstance` state machine; `ChecklistTemplate` → manual materialization; Postgres; Django admin + a basic HTMX manager dashboard; tests on the state machine. Single tenant.
*Milestone: a working, correctly-architected shift task tool that supersedes the CLI scaffold.*

**Phase 1 — The scheduler.**
Celery + Beat (or django-q2); `RecurringRule`; idempotent horizon-bounded materialization; overdue sweep; timezone correctness. ADR: scheduler choice.
*Milestone: tasks appear automatically before each shift; overdue tasks flip on their own. The concurrency showpiece.*

**Phase 2 — Enterprise spine.**
Multi-tenancy enforced + tested; RBAC; append-only audit log; CI; structured logging; health checks. ADR: tenancy model.
*Milestone: defensible isolation and operability — the "production-ready" claim becomes true in practice.*

**Phase 3 — The floor experience.**
DRF API for staff; role/area-scoped task views; evidence-based completion (photo + temperature); the manager log (full-text search + carry-forward); handoff generation + email dispatch. PWA shell + queued-write offline (Option B). ADR: offline strategy.
*Milestone: the killer feature ships; a manager can run and hand off a real shift.*

**Phase 4 — Go-to-market polish.**
Seeded checklist library (30-min time-to-value); PDF temperature-log export; 7shifts read-only schedule import; onboarding flow; deploy + backups; visual-quality pass.
*Milestone: a product you can put in front of a Silver Lake operator.*

---

## 11. Risks

**Product (from the files):**
- **Scope creep** — operators will ask for scheduling/inventory/payroll in week one. The refusal list (§9) is the defense.
- **Industry churn** — restaurant closure rates are a structural headwind on retention.
- **Infrastructure reality** — variable hardware and flaky wifi; the offline decision (§7) is a real engineering constraint, not a nice-to-have.

**Technical (added):**
- **HTMX vs offline** — resolve via the §7 ADR; don't let it stay implicit.
- **Scheduler correctness** — idempotency and timezones are the most likely sources of subtle bugs; test them hardest.
- **Photo/temperature storage** — object storage costs and access control; keep verification media tenant-scoped and signed-URL'd.
- **Solo "enterprise" gap** — be precise (§8) about practices vs certifications so the claim is honest.

---

## 12. Open decisions for you

1. **Offline strategy** — Option B (recommended), A (full offline-first), or C (defer)?
2. **Scheduler tooling** — Celery + Beat (recommended) or django-q2 (lighter footprint)?
3. **Phase to drill into next** — I can expand any single phase into models, migrations, and a build checklist.
