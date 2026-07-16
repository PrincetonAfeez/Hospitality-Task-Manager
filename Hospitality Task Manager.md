# Capstone Project Scope v5 — Hospitality Shift OS

**Supersedes v4.** This is a full-product scope, not an MVP plan. The delivery phases below are build order only; every phase is required for the finished application. v4 preserved the open → run → close → handoff core and expanded the operating-intelligence layer: first-class 86 board, incident/guest recovery, service standards, onboarding, checklist-library versioning, owner analytics, notification policies, support tooling, data retention, concrete API routes, performance targets, domain-event/outbox separation, and floor-use UX requirements.

> **What is new in v5 (offline & time correctness pass).** Scope is *not* reduced. v4's first-order architecture — governed state machines, OVERDUE-as-swept-state, occurrence identity on generation, contextual authz, the hospitality time model, projection-then-snapshot handoff, library versioning — is right and untouched. v5 closes the second-order holes concentrated in the two hardest systems problems the product's own choices create: offline resilience and time/materialization.
> - **Offline conflict taxonomy (§13):** "deterministic conflict handling" is now defined — idempotent-replay / stale-but-legal (derived facts recomputed on the server clock) / stale-and-illegal (409). New mirror rule to "never claim completion on failed evidence": **never silently drop offline-captured work** — a stale-and-illegal write preserves its captured evidence as a pending artifact for manager adjudication. (ADR)
> - **Compliance-evidence timestamp provenance (§5, §11):** offline-captured evidence records **both** client-attested capture time and server-receipt time, flagged as captured-offline, so temperature/health-inspection records are honest and not silently spoofable or silently wrong. (ADR)
> - **Template version vs already-materialized shifts (§6, §9):** pinned at materialization; a running (OPEN/CLOSING) shift is **never** re-synced; template updates apply to future unstarted shifts via an explicit audited action, with a stated horizon. (ADR)
> - **Consistent-read handoff snapshot (§12):** the frozen packet is assembled in a single transaction as a point-in-time read across task/log/86/incidents, and CLOSED freeze semantics for the operating-intelligence models are explicit.
> - **Carry-forward as projection over one record (§10):** an unresolved item is a single entry surfaced into each relevant shift by query, never copied per shift.
> - **Escalation occurrence identity (§12A) and two-phase evidence completion (§6, §11):** escalations fire once per `(target, threshold)` crossing; evidence-required completion is contingent until the binary lands and validates.

**Working name:** Shift OS  
**Product:** Hospitality Task Manager: a shift operating system for independent bars and restaurants  
**Stack:** Python · Django · HTMX · PostgreSQL · DRF · Celery + Celery Beat + Redis  
**Primary goal:** a production-ready go-to-market product for independent hospitality operators, implemented as a capstone-quality demonstration of Python, Django, relational modeling, distributed job processing, state machines, authorization, and operational architecture.

---

## 1. Locked Decisions

| # | Area | Decision |
|---|---|---|
| 1 | Interface | **Web application only.** Server-rendered Django + HTMX; no SPA framework. Minimal JavaScript is allowed only where browser APIs require it: HTMX hooks, PWA service worker, media capture, and sync status UI. |
| 2 | User-facing CLI | **No user-facing CLI.** Django management commands are allowed for operations, seeds, imports, backfills, and development. |
| 3 | Scheduler | **Celery + Celery Beat + Redis.** Beat owns the clock; workers execute; Redis brokers. |
| 4 | Task lifecycle | **Governed state machine** with guards, evidence requirements, transition permissions, and automatic time-driven `OVERDUE` transition. FSM dependency is pinned by ADR before implementation, defaulting to `django-fsm-2` behind a local domain wrapper. |
| 5 | Shift lifecycle | **State machine** over the four operating verbs: open · run · close · handoff. |
| 6 | Overdue | **Stored state**, flipped by a Beat sweep because it has side effects: flagging, audit events, notification candidates, and handoff content. Not computed-on-read. |
| 7 | Tenancy | **Organization → Location**, multi-tenant from day one. All business records carry tenant scope through `organization` and/or `location` FKs. |
| 8 | Authorization | **Two-axis, contextual authorization.** `(user, location) → stations + capability tier`, enforced identically on web and API, with no tenant leakage. |
| 9 | API | **First-class DRF API** for floor/mobile clients and future integrations. Cursor pagination, identical authorization, consistent error contract, versioned routes. |
| 10 | API tokens | **Revocable, scoped, hashed tokens.** No plaintext token storage. Tokens have owner, location scope, capability scope, expiration, last-used metadata, and revocation audit events. |
| 11 | Near-real-time | **HTMX short-polling** for dashboard fragments, manager log, handoff preview, and notification count. No WebSockets/Channels in this version. |
| 12 | Notifications | **In-app notifications are synchronous** for assignment, mention, verification request, skipped task, and handoff-ready events. External delivery is async via Celery. |
| 13 | Offline | **Locked: offline-resilient PWA.** Cache today's location view, queued writes with idempotency keys, visible sync state, retry/backoff, and deterministic conflict handling. Full multi-device offline collaboration is explicitly out. |
| 14 | Delivery bar | **Fully built application.** No MVP carve-out. The app is complete when the full operating loop works in production: open, run, close, handoff, audit, notify, export, import, monitor, back up, and recover. |
| 15 | Offline conflict resolution | Replay is resolved by an explicit taxonomy: **idempotent-replay / stale-but-legal / stale-and-illegal.** Derived facts (overdue/late) are recomputed on the server clock, never the client's. A stale-and-illegal write returns 409 and **preserves its captured evidence for manager adjudication — captured work is never silently dropped.** |
| 16 | Evidence time provenance | Offline-captured evidence records **both** client-attested capture time and server-receipt time, flagged captured-offline. Compliance exports distinguish server-verified from client-attested-offline evidence. |
| 17 | Template/materialization | A materialized shift is **pinned to the template version it was generated from.** OPEN/CLOSING shifts are never re-synced. Template updates apply to future unstarted shifts only, via an explicit audited action, within a stated materialization horizon. |
| 18 | Handoff snapshot | The frozen packet is a **single-transaction, point-in-time consistent read** across task/log/86/incidents. CLOSED freezes the operating-intelligence sub-aggregates so the snapshot cannot capture an inconsistent picture. |
| 19 | Carry-forward | An unresolved item is **one record surfaced by projection** into each relevant shift's handoff, never copied per shift; resolution and carry-count live on the single entry. |
| 20 | Escalation identity | Escalations fire **once per `(target, threshold)` crossing**, not once per sweep cycle — occurrence identity, the concrete defense against notification fatigue. |
| 21 | Evidence completion | Evidence-required completion is **contingent (completion-pending-evidence)** until the binary lands and passes validation; a failed/corrupt upload cannot leave a task falsely COMPLETED. |

---

## 2. Product Definition

A **shift operating system** for independent, single-location or small multi-location, full-service bars and restaurants with roughly 15-50 employees per location. The product is built around four operating verbs: **open · run · close · handoff**.

The killer feature is the **manager log**: a structured, searchable, carry-forward replacement for the paper notebook by the pass. Evidence-based completion, including photo, temperature, count, and manager sign-off, makes checklist work trustworthy instead of pencil-whipped.

The product must feel operational, not decorative. Staff should be able to open the web app on a phone during service, see only the tasks relevant to their station, complete work quickly, capture evidence when required, and leave a clean handoff for the next manager.

**Refusals: do not build**

- Employee scheduling as a system of record. Integrate or import read-only schedule data.
- Inventory management.
- Payroll, tips, or time clock.
- Deep POS integration.
- LMS/training platform.
- Chain-level enterprise administration beyond simple organization/location tenancy.
- Full offline-first conflict-free collaborative editing.

---

## 3. Product Completeness Contract

This project is not considered complete until all required product surfaces exist and are production-hardened:

- Organization, location, user, membership, station, and capability management.
- Opening, running, closing, cancellation, force-open, force-close, and handoff workflows.
- Role-aware checklist templates and generated task instances.
- Evidence capture for photo, temperature, numeric value, text note, and manager sign-off.
- Manager log with structured entries, search, attachments, carry-forward, unresolved items, and handoff inclusion.
- Handoff generation, snapshotting, dispatch, resend, delivery tracking, and audit trail.
- In-app notifications, unread state, mention parsing, and async external delivery.
- DRF API with identical authorization and token discipline.
- Offline-resilient PWA behavior for today's shift view and queued writes.
- First-class 86 board, service incident/recovery workflow, and service-standard/timing checks.
- Guided onboarding/setup wizard and versioned checklist-template library.
- Owner/GM analytics dashboards, notification policy controls, escalation rules, and support diagnostics.
- Read-only schedule import, seeded checklist library, CSV import/export, and PDF exports.
- Production deployment footprint, backups, observability, health checks, retention/privacy controls, and CI.
- Test coverage for state machines, authorization, tenant isolation, scheduler idempotency, timezones, evidence rules, API behavior, and critical HTMX workflows.
- Offline conflict taxonomy (idempotent / stale-but-legal / stale-and-illegal), the never-drop-captured-work rule, and compliance-evidence timestamp provenance are implemented and tested.
- Template-version pinning (never re-syncing a running shift), consistent-read handoff snapshots, carry-forward-as-single-record, escalation occurrence identity, and two-phase evidence completion are implemented and tested.

---

## 4. Core Domain Model

| Model | Purpose | Required invariants |
|---|---|---|
| `Organization` | Tenant owner. | Owns locations, users through memberships, billing metadata placeholder. |
| `Location` | Restaurant/bar operating unit. | Has timezone, business-day cutoff, address, active flag, and belongs to one organization. |
| `User` | Authenticated human. | Global identity only; no global business permissions. |
| `Membership` | User's relationship to a location. | Unique `(user, location)`. Stores capability tier and active status. |
| `Station` | Configurable work area: bar, floor, host, kitchen, expo, prep, dish, manager, etc. | Location-scoped, many-to-many with memberships and template items. Replaces hard-coded operational roles. |
| `ShiftTemplate` | Reusable definition for an opening, service, closing, or custom shift. | Location-scoped, versioned, auditable. |
| `Shift` | Concrete operating period. | Has business date, local starts/ends, UTC starts/ends, state, manager, location. |
| `ChecklistTemplate` | Group of template items attached to a shift template or operating phase. | Versioned and location-scoped. |
| `TemplateItem` | Reusable task definition. | Defines station scope, due offset/window, evidence requirements, verification requirement, priority, sort order. |
| `RecurringRule` | Materialization rule for shifts and tasks. | Timezone-aware and horizon-bounded. |
| `TaskInstance` | Concrete task generated for a shift. | Unique `(shift, template_item)` when generated from a template. Carries state, assignee, due window, evidence status, and the **pinned template version** it was materialized from. |
| `EvidenceArtifact` | Proof attached to a task or log entry. | Tenant-scoped, validated file type/size, signed access, immutable after verification except by audited manager action. Records **both** `captured_at` (client-attested) and `received_at` (server) with a `captured_offline` flag; a required binary must land and validate before its task can leave `COMPLETION_PENDING_EVIDENCE`. |
| `ManagerLogEntry` | Structured operational note. | Location + shift scoped, category, severity, visibility, carry-forward flag, resolution state. An unresolved carry-forward item is **one record** surfaced by projection into each relevant shift's handoff (never copied per shift); resolution and carry-count live on the single entry. |
| `HandoffPacket` | Snapshot of what the next manager receives. | Projection until dispatch; **assembled in a single transaction as a point-in-time consistent read** across task/log/86/incidents; immutable rendered snapshot after dispatch. |
| `HandoffDispatch` | Delivery attempt record. | Idempotency key, channel, recipient, status, provider response, retry metadata. |
| `Notification` | In-app alert. | Recipient scoped, read/unread, actor, verb, object reference, location. |
| `AuditEvent` | Append-only domain event. | Immutable, actor/system, event type, object reference, before/after metadata, request id, IP/user agent when available. |
| `ApiToken` | API credential. | Hashed secret, scopes, location scope, expiration, revocation, last-used fields. |
| `IntegrationConnection` | External system connection placeholder. | Location-scoped, encrypted secrets, provider, status. |
| `ImportRun` | Read-only schedule/checklist import execution. | Idempotent, auditable, raw source snapshot where legally safe. |
| `ExportRun` | PDF/CSV export execution. | Auditable, location-scoped, generated artifact metadata. |

Modeling rule: business permissions are never inferred from `User`. They are always resolved through active contextual membership for a specific location.

### 4A. Expanded Operating Intelligence Models

The following models are first-class in the finished product, not optional add-ons. They turn Shift OS from task execution into a restaurant operating-memory system.

| Model | Purpose | Required invariants |
|---|---|---|
| `EightySixItem` | Tracks item availability during a shift: low, 86'd, restored. | Location + shift scoped; status changes are auditable; restoration requires actor/timestamp; active 86 items appear in dashboard and handoff. |
| `AvailabilityEvent` | Timeline of 86/low/restored changes. | Append-only; records actor, reason, station, visibility, expected return, and before/after status. |
| `Incident` | Structured service, guest, safety, equipment, or staff issue. | Location + shift scoped; severity, category, owner, resolution state, and handoff visibility are explicit. |
| `GuestRecoveryAction` | Records how the team recovered a service failure. | Linked to an incident; includes action type, notes, optional comp/void reference, follow-up owner, and audit metadata. |
| `ServiceStandard` | Configurable operating standard: greet time, bathroom check cadence, drink target, table-touch rule, etc. | Location-scoped, active/versioned, measurable where applicable, and linked to task templates or timing checks. |
| `TimingCheck` | Evidence that a service standard was met/missed during a shift. | Shift scoped; records observed value, expected threshold, actor/source, and whether the standard was missed. |
| `StandardMiss` | Materialized miss for reporting and handoff. | Created by domain service or sweep when a standard fails; auditable and reportable by station/shift/date. |
| `ChecklistLibrary` | Curated checklist/template packs for hospitality use cases. | Versioned; imported templates become local editable copies, never mutable shared references. |
| `LibraryTemplateVersion` | Specific version of a template pack. | Immutable after publication; import history records source version. |
| `TemplateImport` | Local import/customization record. | Location-scoped; records selected pack/version, actor, created templates, and whether local changes diverged. |
| `NotificationPolicy` | Rules controlling when notifications and escalations fire. | Location-scoped; versioned/audited; evaluated by notification services, not scattered conditionals. |
| `EscalationRule` | Escalates critical overdue tasks, unsent handoffs, unresolved incidents, or stale handoff items. | Has threshold, target recipients, quiet-hour behavior, and idempotency guard. |
| `SupportAction` | Internal/operator support action record. | All support access or mutation is permission-gated and audited; silent support mutation is forbidden. |
| `DataRetentionPolicy` | Governs evidence, log, audit, export, and temperature-log retention. | Location/organization scoped; deletes use tombstones where audit integrity requires history. |

### 4B. First-Class 86 Board

The 86 board is a live operational surface, not just a manager-log category.

Required behavior:

- Staff/Managers can mark menu or prep items as `low`, `86ed`, or `back_available`.
- Fields include item name, station, reason, expected return, visibility to FOH/BOH, shift affected, actor, timestamp, and optional notes.
- Active 86 items appear on the shift dashboard, manager dashboard, handoff preview, and relevant department views.
- Restoring an item creates a `ReinstatementEvent`/`AvailabilityEvent` and removes it from active 86 lists while preserving history.
- Repeated 86s by item/station are reportable for owner/GM analytics.
- API and HTMX flows share the same state-transition service and authorization policy.

### 4C. Incident And Guest Recovery Workflow

Incidents are structured operating records, not free-text notes only.

Incident categories include delayed drinks, delayed food, wrong order, food quality, reservation issue, seating issue, guest complaint, staff conflict, safety issue, equipment failure, comp/void, manager table touch, and general service issue.

Recovery actions include manager apology, refire, comped item, discount, gift card, follow-up call, owner escalation, training note, and other manager-defined actions.

Rules:

- Incidents can be linked to manager-log entries, handoff packets, evidence artifacts, and follow-up tasks.
- High-severity unresolved incidents must appear in close review and handoff preview.
- Recovery actions are auditable and searchable.
- Guest names or sensitive notes require visibility controls and retention awareness.

### 4D. Service Standards And Timing Checks

The product tracks standards, not just checklist completion.

Examples:

- Greet table within 2 minutes.
- First drinks within 7 minutes.
- Food check-back within 2 minutes of delivery.
- Bathroom check every 30 minutes.
- Patio check every 20 minutes.
- Pre-shift meeting completed before service.
- Manager touch required for delayed table or high-severity issue.

Service standards may generate tasks, timing checks, standard-miss records, notifications, and report metrics. Misses should be visible in close review when they matter operationally.


---

## 5. Hospitality Time Model

Hospitality operations do not map cleanly to calendar days. The app must model time explicitly:

- Store absolute instants in UTC.
- Store each location's IANA timezone.
- Store local display times and business date derived from the location timezone.
- Support a configurable business-day cutoff, such as 5:00 AM, so a closing shift ending after midnight belongs to the previous service day.
- Support overnight shifts where local start and local end cross calendar dates.
- Define task due windows relative to shift start, shift end, phase start, or explicit local time.
- Define how DST gaps and repeats are handled. Ambiguous local times require deterministic normalization and tests.
- Celery Beat materialization and overdue sweeps operate on UTC instants but compute horizons in restaurant-local time.
- **Offline capture time vs. server receipt time.** Work completed offline is timestamped twice: `captured_at` (client-attested, when the staffer actually did it) and `received_at` (server, when it synced). Derived facts (overdue/late, business-date assignment) are computed on the **server clock** to prevent spoofing, while compliance records display the operational `captured_at` — flagged as client-attested-offline so temperature/health-inspection logs are honest rather than silently wrong or silently forgeable.
- Never use naive datetimes in domain code.

Required tests include DST start, DST end, close-after-midnight, late completion, skipped overdue task, and horizon materialization around timezone boundaries.

---

## 6. State Machines

### `Shift`

Primary path:

`SCHEDULED → OPENING → OPEN → CLOSING → CLOSED → HANDED_OFF`

Additional transitions:

- `SCHEDULED → CANCELLED`
- `OPENING → OPEN` through `force_open`
- `OPEN → CLOSING` through manager action or scheduled close trigger
- `CLOSING → CLOSED` through required close tasks complete or `force_close`
- `CLOSED → HANDED_OFF` after handoff packet snapshot and dispatch enqueue

Rules:

- `HANDED_OFF` and `CANCELLED` are terminal.
- `force_open` and `force_close` require manager tier or owner tier, reason text, audit event, and manager log entry.
- `OPENING → OPEN` is guarded by required opening tasks complete or a logged override.
- `CLOSING → CLOSED` is guarded by required closing tasks complete or a logged override.
- A shift is **pinned to the template version** it was materialized from; an OPEN or CLOSING shift is never re-synced to a newer template version (§9).
- `CLOSED` **freezes the operating-intelligence sub-aggregates** (task state, 86 board, incidents, timing checks) so the handoff snapshot is a consistent point-in-time read; post-close corrections require an audited manager action, not silent mutation.
- State transitions are the only way to change shift state.

### `TaskInstance`

Primary path:

`PENDING → IN_PROGRESS → COMPLETED → VERIFIED`

Additional transitions:

- `PENDING → COMPLETED` one-tap shortcut when evidence rules allow it.
- `PENDING/IN_PROGRESS → COMPLETION_PENDING_EVIDENCE → COMPLETED` for evidence-required tasks: completion is **contingent** until the required binary lands and passes type/size/validation; a failed or corrupt upload holds the task in `COMPLETION_PENDING_EVIDENCE` and never reaches `COMPLETED`. This is the state-machine form of "never silently claim completion when evidence upload failed," and it makes the decoupled offline metadata-then-binary path safe.
- `PENDING/IN_PROGRESS → OVERDUE` through Beat sweep.
- `OVERDUE → COMPLETED` late completion, flagged.
- `PENDING/IN_PROGRESS/OVERDUE → SKIPPED` manager action with reason.
- `COMPLETED → VERIFIED` manager verification.
- `COMPLETED → PENDING` manager reopen with reason.

Rules:

- `SKIPPED` and `VERIFIED` are terminal unless a manager reopens through an audited transition.
- `complete()` is guarded by required evidence; evidence-required completion resolves through `COMPLETION_PENDING_EVIDENCE` until the binary validates.
- `verify()` requires manager tier or owner tier.
- Completion after overdue stays auditable and visible in handoff.
- Overdue/late is computed on the **server clock**, including for offline replays (§5).
- State transitions emit `AuditEvent` and may emit `Notification`.

The two machines couple through one query boundary: shift guards ask whether the required task set is done. Tasks never mutate shift state directly; shifts never mutate task state directly outside defined domain services.

---

## 7. Authorization Model

Hospitality authorization asks two independent questions:

1. **Where and what does this person operate?**  
   `Membership` plus many-to-many `Station` assignment determines which checklist tasks and log scopes the person sees.

2. **What is this person allowed to do?**  
   `CapabilityTier` determines whether they are Staff, Manager, or Owner.

The authorization question is always contextual:

`(user, location) → active membership + station scope + capability tier`

There is no global role lookup for business actions. Non-members receive 404 or 403 according to the endpoint leakage policy, and the API enforces the identical rules as the HTMX web views.

### Action Matrix

| Action | Staff | Manager | Owner |
|---|---:|---:|---:|
| View assigned station tasks | Yes | Yes | Yes |
| View all station tasks in location | No | Yes | Yes |
| Start assigned task | Yes | Yes | Yes |
| Complete assigned task with required evidence | Yes | Yes | Yes |
| Complete unassigned task in same station | Yes | Yes | Yes |
| Complete task outside station | No | Yes | Yes |
| Verify task | No | Yes | Yes |
| Skip task with reason | No | Yes | Yes |
| Reopen completed task | No | Yes | Yes |
| Force open/close shift | No | Yes | Yes |
| Create manager log entry | Yes | Yes | Yes |
| Mark log entry resolved | Own entry only | Yes | Yes |
| Carry log entry forward | No | Yes | Yes |
| Dispatch handoff | No | Yes | Yes |
| Edit checklist templates | No | Yes | Yes |
| Manage stations | No | No | Yes |
| Manage members | No | No | Yes |
| Create/revoke API tokens | No | No | Yes |
| Configure integrations | No | No | Yes |
| Export PDFs/CSV | No | Yes | Yes |

All authorization checks must be implemented in reusable policy functions or service methods, not scattered through templates.

---

## 8. Web And API Architecture

The web layer is Django templates plus HTMX fragments. The page shell is server-rendered; interactive regions are small server-rendered partials.

Expected Django app boundaries:

- `accounts`: authentication, password reset, user profile.
- `tenancy`: organizations, locations, memberships, stations, policy resolution.
- `shifts`: shift templates, concrete shifts, shift FSM.
- `tasks`: checklist templates, task instances, evidence rules, task FSM.
- `logbook`: manager log, categories, carry-forward, search.
- `handoffs`: packet assembly, snapshots, dispatch records.
- `notifications`: in-app notifications and unread counts.
- `api`: DRF serializers, viewsets, auth, versioning, error contract.
- `integrations`: schedule import and future external connectors.
- `exports`: PDF/CSV export jobs and artifacts.
- `operations`: health checks, admin tools, seed data, diagnostics.

HTMX surfaces:

- Shift dashboard grouped by phase and station.
- Task row/card partial with optimistic-feeling server confirmation.
- Evidence capture modal.
- Manager log timeline, filters, and carry-forward panel.
- Handoff preview and dispatch state.
- Notification count and menu.
- Member/station/template admin panels.

API surfaces:

- Versioned under `/api/v1/`.
- Cursor pagination for list endpoints.
- Consistent error envelope.
- Idempotency key support for write endpoints used by queued offline writes.
- Same policy layer as the web views.
- Token scopes for read, write, manager actions, and owner/admin actions.

Concrete route groups required in the public contract:

```text
/api/v1/locations/
/api/v1/shifts/
/api/v1/shifts/{id}/open/
/api/v1/shifts/{id}/force-open/
/api/v1/shifts/{id}/close/
/api/v1/shifts/{id}/force-close/
/api/v1/shifts/{id}/handoff/
/api/v1/tasks/
/api/v1/tasks/{id}/start/
/api/v1/tasks/{id}/complete/
/api/v1/tasks/{id}/verify/
/api/v1/tasks/{id}/skip/
/api/v1/tasks/{id}/reopen/
/api/v1/evidence/
/api/v1/manager-log/
/api/v1/handoffs/
/api/v1/notifications/
/api/v1/86-items/
/api/v1/86-items/{id}/restore/
/api/v1/incidents/
/api/v1/incidents/{id}/recoveries/
/api/v1/service-standards/
/api/v1/timing-checks/
/api/v1/templates/
/api/v1/checklist-library/
/api/v1/import-runs/
/api/v1/export-runs/
/api/v1/reports/shift-summary/
/api/v1/reports/missed-tasks/
```

API contract rules:

- Every response includes or propagates an `X-Request-ID`.
- Replayable writes require `Idempotency-Key`.
- Stale FSM/offline replay conflicts return `409 conflict` with a machine-readable reason.
- Authorization denial returns `403`; tenant-safe missing resources return `404` where leakage policy requires it.
- OpenAPI schema generation and API contract tests are required.


---

## 9. Scheduler, Async Work, And Idempotency

Celery is required infrastructure, not an optimization. The app has several classes of asynchronous work:

1. **Shift and task materialization**  
   Beat enqueues horizon-bounded jobs that create upcoming `Shift` and `TaskInstance` records from templates and recurrence rules. Jobs are idempotent through unique constraints and natural keys. **Materialized shifts are pinned to the template version in effect at materialization.** Editing a template does not retroactively alter already-materialized shifts; the change applies to future unstarted shifts via an explicit, audited "apply template update" action, and never to an OPEN/CLOSING shift. The materialization horizon is a stated, bounded value (far enough ahead for offline reliability, short enough that template edits take effect within an operator-reasonable window).

2. **Overdue sweep**  
   Beat finds `PENDING` and `IN_PROGRESS` tasks past their due window and transitions them to `OVERDUE`. The sweep uses row locking, source-state filtering, and FSM concurrency protection.

3. **Handoff dispatch**  
   Closing a shift assembles a live projection, freezes a snapshot, and enqueues external delivery. Dispatch workers are at-least-once with `HandoffDispatch` idempotency guards.

4. **External notifications**  
   Email/SMS/push-style deliveries run async with retry/backoff and dead-letter visibility.

5. **Imports and exports**  
   Schedule imports, CSV exports, and PDF generation run async and record `ImportRun`/`ExportRun` status.

Transaction rules:

- Use `transaction.atomic()` around state transitions that write domain objects and audit events.
- Use `transaction.on_commit()` before enqueueing Celery tasks that depend on committed database state.
- External effects must be represented by durable records before delivery.
- Write endpoints accepting offline replay must require idempotency keys.
- Retried jobs must be safe to execute more than once.

---

## 10. Manager Log

The manager log is a first-class domain surface, not a notes add-on.

Required capabilities:

- Structured categories: guest issue, staff note, maintenance, 86'd item, vendor, cash, incident, reservation, facilities, general.
- Severity and visibility controls.
- Attachments and evidence artifacts.
- Mentions with in-app notifications.
- Search over title/body/category/tags, using PostgreSQL search or trigram indexes where appropriate.
- Carry-forward entries that appear in the next relevant shift until resolved.
- Resolution workflow with assignee, resolved timestamp, and audit event.
- Handoff inclusion controls.
- PDF export by shift, business date, or date range.

The dashboard and handoff should treat log entries as operational facts. A serious unresolved log entry should be visible during close and handoff.

---

## 11. Evidence And Media

Evidence requirements are configured on `TemplateItem` and enforced during task completion.

Evidence types:

- Photo.
- Temperature reading.
- Numeric value.
- Text note.
- Checkbox attestation.
- Manager sign-off.

Media/security rules:

- Tenant-scoped storage paths.
- Signed URLs for private media.
- File type and file size validation.
- Image dimension limits and thumbnail generation where useful.
- Immutable evidence after verification, except through audited manager reopen/replacement flow.
- Evidence deletion is soft-delete or tombstoned when needed for audit integrity.

Temperature logs must be exportable as PDF and CSV.

---

## 12. Notifications And Handoff

In-app notifications fire synchronously for local app events:

- Assignment.
- Mention.
- Verification request.
- Task skipped.
- Force open/close.
- Handoff ready.
- Import/export complete.

External delivery is always async:

- Handoff email/text/push placeholder.
- Export-ready notification.
- Integration failure alert.

Handoff follows **projection-then-snapshot**:

- Before dispatch, the handoff preview is a live projection over task state, manager log entries, overdue work, skipped tasks, forced transitions, and unresolved carry-forward items.
- At dispatch, rendered content is frozen into `HandoffPacket`. The freeze is a **single-transaction, point-in-time consistent read** across task state, manager log, 86 board, incidents, and timing checks — assembled after `CLOSED` freezes those sub-aggregates (§6), so the packet cannot capture task A as complete while missing a concurrent 86 restore.
- Delivery attempts are recorded in `HandoffDispatch`.
- Resend uses the frozen packet unless a manager explicitly regenerates a new audited packet.

### 12A. Notification Policies And Escalation

Notifications must be configurable enough to be useful during service rather than noisy.

Required policy controls:

- Critical overdue task escalation after configurable delay.
- Owner/GM escalation if closing handoff is not dispatched by a configured local time.
- Mention notifications with station/location scoping.
- Quiet hours and service-rush suppression for non-critical alerts.
- Daily digest and next-day manager recap options.
- Escalation for unresolved carry-forward items after N shifts.
- Per-channel delivery preference and fallback behavior.

Policy decisions are auditable. External deliveries are idempotent and retryable through durable dispatch records. **Escalations carry occurrence identity: each fires exactly once per `(target, threshold)` crossing**, not once per sweep cycle — so a task sitting overdue, or a handoff still undispatched, is escalated once when it crosses the threshold rather than re-notified every time the escalation job wakes. This is the concrete defense against the notification-fatigue risk.


---

## 13. Offline-Resilient PWA

The app is server-rendered, but it must tolerate real restaurant connectivity.

Required behavior:

- Installable PWA shell.
- Cache today's dashboard, assigned tasks, manager log summary, and handoff preview for the current location.
- Queue writes for task start, task completion, evidence metadata, log entry creation, mention, and notification read state.
- Attach idempotency keys to queued writes.
- Show sync state clearly: online, offline, syncing, failed, conflict.
- Retry with backoff.
- **Resolve conflicts by an explicit taxonomy, not a vague "deterministic" promise.** On replay of a queued write:
  - **Idempotent replay** — the write's idempotency key was already applied: no-op, return the prior result.
  - **Stale-but-legal** — the target is still in a state where the transition is valid: apply it, but recompute all **derived facts (overdue/late, business-date) on the server clock** (§5), never the client's, so an offline completion after the due window lands correctly as late.
  - **Stale-and-illegal** — the target moved to a state where the transition can no longer legally happen (e.g. a manager skipped/verified the task while the device was offline): return `409` with a machine-readable reason, surface a conflict state, and **preserve the offline-captured evidence as a pending artifact for manager adjudication.**
- **Never silently drop offline-captured work.** This is the mirror of "never silently claim completion when evidence upload failed": a staffer who did the work and captured the photo offline must never lose it because the row moved underneath them — the artifact surfaces for a manager to accept or reject.
- Never silently claim completion when evidence upload failed.

Out of scope: full offline-first collaborative editing, CRDTs, and indefinite multi-day offline operation.

---

## 14. Integrations, Imports, And Exports

Required integrations and data movement:

- Read-only schedule import, with 7shifts as the named target integration and CSV import as fallback.
- Seeded checklist library for common bar, floor, host, kitchen, and closing workflows.
- CSV exports for tasks, logs, temperature readings, audit events, and member lists.
- PDF exports for temperature logs, shift summaries, handoff packets, and incident-oriented manager log ranges.
- Admin-visible import/export run history.

Integration secrets must be encrypted at rest. Imports must be idempotent and auditable.

### 14A. Guided Onboarding And Setup Wizard

Independent restaurants need fast setup even though the product is fully featured.

Required onboarding flow:

1. Create organization.
2. Create first location.
3. Set timezone, business-day cutoff, and service-day assumptions.
4. Choose restaurant profile: bar, full-service, cafe, lounge, hybrid, or custom.
5. Select stations and departments.
6. Import or select checklist-library packs.
7. Configure opening, service, and closing shift templates.
8. Invite Owner/Manager/Staff users.
9. Configure notification policies and escalation defaults.
10. Run a seeded demo shift or first live shift.

The onboarding wizard must create real domain records, not demo-only placeholders.

### 14B. Checklist Library And Versioning

The seeded checklist library is a product surface.

Required template packs include bar opening, bar closing, FOH opening, FOH closing, kitchen opening, kitchen closing, host stand, expo, bathrooms, patio setup, temperature logs, health-inspection prep, and private-event/service setup.

Rules:

- Library templates are versioned and immutable once published.
- Importing a library template creates a local editable copy.
- Local edits never mutate the shared library version.
- Operators can see whether their local template was imported from a library version.
- Future library updates can be compared to local customized templates without auto-overwriting them.

### 14C. Owner And GM Analytics

The product must surface operating intelligence, not just raw task history.

Required dashboards/report metrics:

- Task completion rate by shift, station, daypart, and location.
- Late completion rate and missed task rate.
- Manager override and force-open/force-close rate.
- Handoff dispatch rate and late handoff count.
- Unresolved manager-log and carry-forward counts.
- Recurring incident categories.
- 86 frequency by item/station/date range.
- Temperature-log compliance.
- Manager verification rate.
- Station completion score.
- Shift close quality score.
- Service-standard miss trends.
- Evidence compliance rate.

Analytics jobs may run asynchronously, but dashboards should use stored aggregates or efficient selectors where query cost requires it.


---

## 15. Enterprise-Grade Definition

Enterprise-grade means production practices, not fake certifications.

Required:

- Multi-tenant isolation with tests.
- Contextual RBAC with action-level policy tests.
- Append-only audit log for state transitions, membership changes, template edits, imports, exports, API token lifecycle, evidence changes, handoff dispatches, and manager-log actions.
- Database migrations and constraints that enforce domain invariants.
- CI running ruff, formatting check, mypy or pyright-equivalent type checking, pytest, coverage threshold, and migration check.
- Structured logging with request id, user id, organization id, location id, and task id where relevant.
- Sentry or equivalent error reporting.
- `/healthz` and readiness checks covering database, Redis, and worker liveness expectations.
- 12-factor configuration.
- Docker development and production deployment assets.
- HTTPS-only production settings: SSL redirect, HSTS, secure cookies, CSRF, CSP baseline, trusted hosts, and rate limits on auth and write endpoints.
- Backups, restore drill documentation, and retention policy.
- Tenant-scoped media handling and signed private access.

Explicitly out for this capstone: SOC 2, SSO/SAML, contractual SLAs, advanced chain administration, and billing.

### 15A. Domain Events, Audit Events, And Outbox

Separate three concepts clearly:

- `AuditEvent`: immutable evidence of what happened.
- `DomainEvent`: business event emitted by a domain workflow.
- `OutboxEvent`: durable post-commit side effect to deliver or process asynchronously.

Representative domain events:

```text
ShiftOpened
ShiftForceOpened
ShiftClosed
ShiftForceClosed
TaskGenerated
TaskStarted
TaskCompleted
TaskOverdue
TaskSkipped
TaskVerified
TaskReopened
EvidenceUploaded
ManagerLogEntryCreated
MentionCreated
HandoffPacketCreated
HandoffDispatched
EightySixItemCreated
EightySixItemRestored
IncidentLogged
GuestRecoveryRecorded
ServiceStandardMissed
NotificationRequested
ExportGenerated
ImportCompleted
```

Outbox events drive external notifications, digests, handoff dispatches, exports, analytics aggregation, and integration follow-up. Outbox delivery is idempotent and retryable.

### 15B. Support Console And Internal Diagnostics

A production operator needs support tooling for safe diagnosis.

Required support surfaces:

- Organization and location lookup.
- Shift timeline and task lifecycle timeline.
- Audit event viewer.
- Celery job status and failed task inspection.
- Materialization run history and safe re-run action.
- Overdue sweep history.
- Failed notification delivery log.
- Offline replay conflict log.
- Evidence upload failure log.
- Import/export run history.
- API token inspection and revocation status.
- Tenant isolation diagnostic checks.

Support actions require explicit permission, reason capture where mutating, and audit events. Support tooling must not silently edit operational history.

### 15C. Data Retention, Privacy, And Offboarding

Hospitality records may contain staff issues, guest incidents, private photos, and compliance evidence.

Required controls:

- Retention policy for evidence artifacts, manager log entries, audit events, exports, temperature logs, incidents, and notification records.
- Tombstones for deleted evidence or records where audit continuity matters.
- Staff/user deactivation behavior that preserves historical attribution.
- Location and organization offboarding procedure.
- Restricted export permissions for sensitive logs and incidents.
- Support/admin access logging.
- PII-safe structured logging and error reporting.
- Media deletion lifecycle compatible with signed private storage.


---

## 16. Engineering Style

The code should demonstrate mastery through clarity, constraints, and testability:

- Domain transitions live in model methods or domain services, not ad hoc view code.
- Authorization lives in policy functions/services shared by web and API.
- Query-heavy reads use selectors or custom querysets.
- Write workflows use command/service functions with explicit transaction boundaries.
- Views stay thin: request parsing, policy call, service call, render/redirect.
- Templates are composed from focused partials.
- Celery tasks delegate to idempotent domain services.
- Type hints are expected in domain services, selectors, policies, and task code.
- Model constraints should backstop application rules wherever possible.
- Comments explain non-obvious business rules, not obvious assignments.

No global mutable state for tenant, location, or current shift. Context must be explicit.

### 16A. Floor-Use UX Requirements

The product succeeds only if it works during service.

Required UX standards:

- Mobile-first and one-thumb friendly.
- Large tap targets and readable typography in low-light environments.
- Compact during-service mode for assigned station tasks.
- Manager scan mode for all stations, overdue tasks, incidents, 86 items, and handoff blockers.
- Evidence capture in under 10 seconds under normal connectivity.
- Clear offline/sync states: online, offline, syncing, failed, conflict.
- Color plus text/icon indicators; never color-only status.
- Handoff packet is both mobile-readable and printable.
- Accessibility baseline: labels, focus states, keyboard operation, semantic headings, reduced-motion respect, and screen-reader coherent HTMX swaps.

### 16B. Performance And Reliability Targets

Correctness comes first, but the floor UI must be fast.

Targets:

```text
Shift dashboard p95 server response: < 300ms.
Task completion HTMX response p95: < 200ms excluding media upload time.
Manager log search p95: < 400ms on realistic seed data.
Notification count partial p95: < 150ms.
Handoff preview p95: < 500ms.
Manager dashboard p95: < 400ms.
Offline replay conflict detection p95: < 300ms per queued write.
Task materialization job: idempotent and safe to rerun.
Overdue sweep lag: < 5 minutes under normal load.
Daily recap/analytics aggregation: completes within scheduled window per location.
API list endpoints: cursor-paginated.
```

Load and query-count tests should cover the shift dashboard, manager log search, notification menu, and handoff preview.


---

## 17. Testing Strategy

Required test layers:

- Unit tests for policy functions, time calculations, evidence rules, and state transition guards.
- Model tests for constraints and FSM transitions.
- Service tests for open/run/close/handoff workflows.
- Scheduler tests for materialization idempotency, overdue sweep idempotency, row locking behavior, and timezone correctness.
- Authorization tests covering non-member leakage, station scope, manager actions, owner actions, and API parity.
- API tests for token scopes, cursor pagination, idempotency keys, and error envelopes.
- HTMX tests for partial rendering and critical form flows.
- Integration tests for Celery tasks in eager mode plus selected real worker tests if practical.
- Export tests validating generated PDF/CSV content.
- 86 board lifecycle tests for mark-low, 86, restore, handoff inclusion, and reporting.
- Incident/recovery workflow tests for creation, resolution, follow-up, and handoff inclusion.
- Service-standard tests for timing checks, standard misses, and reporting.
- Notification policy tests for quiet hours, escalation, digest eligibility, and idempotent dispatch.
- Offline queue tests for replay, duplicate replay, failed evidence upload, and conflict handling — covering all three taxonomy branches (idempotent, stale-but-legal with server-clock recomputation, stale-and-illegal returning 409 and preserving captured evidence), plus the never-drop-captured-work guarantee and capture-time-vs-receipt-time provenance.
- Template-version tests: a materialized shift keeps its pinned version after a template edit; an OPEN/CLOSING shift is never re-synced; apply-to-future action affects only unstarted shifts.
- Handoff consistency tests: the frozen packet is a single-transaction point-in-time read; a concurrent 86 restore during close cannot produce an inconsistent packet.
- Escalation identity tests: an overdue task or undispatched handoff escalates once per `(target, threshold)`, not once per sweep cycle.
- Two-phase evidence tests: a task with a failed/corrupt required upload stays in `COMPLETION_PENDING_EVIDENCE` and never reaches `COMPLETED`.
- Support-console permission tests and support-action audit tests.
- Performance/query-count tests for the floor-critical pages listed in §16B.

Critical flows should have browser-level tests:

- Staff completes an opening task with evidence.
- Manager force-opens with reason.
- Task becomes overdue and is completed late.
- Manager log entry carries forward and is resolved.
- Closing shift generates and dispatches handoff.
- Non-member cannot infer a location exists.

---

## 18. Infrastructure Footprint

The local and production footprint reflects the scheduler and async requirements:

- `web`
- `postgres`
- `redis`
- `celery-worker`
- `celery-beat`
- optional `nginx` or platform router in production
- object/media storage for private evidence artifacts

PostgreSQL is the source of truth. Redis is a broker/cache only and must not contain unrecoverable business state.

Recommended PostgreSQL features:

- Case-insensitive unique constraints where appropriate.
- Partial indexes for active memberships, open shifts, unread notifications, unresolved log entries, and overdue tasks.
- Full-text or trigram indexes for manager log search.

---

## 19. Required Delivery Sequence

These are not MVP phases. They are the safest order to build the complete product.

### Phase 0 — Foundation And Domain Core

- Django project structure and settings.
- Organization, location, user, membership, station.
- Core 86, incident, service-standard, notification-policy, and retention-policy models.
- Contextual authorization policy layer.
- Shift and task models.
- Shift FSM and task FSM.
- Audit event substrate.
- Business time helpers.
- Seed data for a realistic restaurant.
- Tests for models, policies, time helpers, and state machines.

Acceptance gate: state transitions, authorization, tenant isolation, and business-date behavior are tested before UI work expands.

### Phase 1 — Operating Floor Web App

- HTMX shift dashboard.
- Station-filtered task lists.
- Task start/complete/reopen/verify/skip flows.
- Evidence capture forms.
- Opening and closing shift flows.
- Force open/force close.
- First-class 86 board flows.
- Initial incident/recovery capture.
- Initial manager log creation and display.

Acceptance gate: a seeded restaurant can open, run, and close a shift through the web UI.

### Phase 2 — Scheduler And Async Spine

- Celery worker and beat setup.
- Materialization jobs with template-version pinning and a bounded horizon.
- Overdue sweep.
- Escalation evaluation with `(target, threshold)` occurrence identity.
- Handoff dispatch task skeleton.
- Import/export task skeleton.
- Idempotency and transaction boundaries.
- Health checks for web, database, Redis, worker expectations.

Acceptance gate: generated shifts/tasks and overdue transitions work repeatedly without duplicates or inconsistent state.

### Phase 3 — Manager Log, Handoff, Notifications

- Full manager log: search, carry-forward, resolution, attachments, mentions.
- Handoff preview, packet snapshot, dispatch, resend, delivery state.
- In-app notifications and unread count.
- Notification policy and escalation evaluation.
- External delivery adapter abstraction.
- PDF shift summary and temperature log exports.

Acceptance gate: closing a real seeded shift produces a trustworthy handoff packet and a searchable operational history.

### Phase 4 — API And Offline-Resilient PWA

- DRF `/api/v1/`.
- Scoped hashed API tokens.
- Cursor pagination and error contract.
- Idempotent write endpoints.
- PWA shell.
- Cached today's view.
- Queued writes and sync-state UI.
- Conflict handling via the explicit taxonomy (idempotent / stale-but-legal / stale-and-illegal), with server-clock recomputation, captured-evidence preservation, and capture-vs-receipt time provenance.
- Two-phase (contingent) evidence completion on the decoupled metadata-then-binary path.

Acceptance gate: API and web enforce the same policies, and staff can continue basic task/log work through a connectivity interruption.

### Phase 5 — Integrations, Admin, Exports

- 7shifts read-only import target.
- CSV import fallback.
- Guided onboarding wizard.
- Seeded checklist library management and template versioning.
- Owner/GM analytics dashboards.
- CSV exports.
- PDF exports.
- Member, station, template, token, and integration admin surfaces.
- Import/export run history.

Acceptance gate: an operator can onboard a realistic location, import schedule data, customize checklists, and export compliance records.

### Phase 6 — Production Hardening And Launch Readiness

- CI, linting, type checks, tests, coverage gate.
- Docker production profile.
- 12-factor configuration.
- Security settings and rate limits.
- Structured logging and Sentry.
- Backup and restore documentation.
- Deployment documentation.
- Support console and internal diagnostics.
- Data-retention and offboarding documentation.
- Demo data reset command.
- Final visual and mobile floor-use usability pass.

Acceptance gate: the app can be deployed, monitored, backed up, restored, demoed, and operated without hand-waving.

---

## 20. ADRs To Write

- FSM dependency and transition architecture.
- Tenancy and authorization policy architecture.
- Hospitality time model and business-date semantics.
- Scheduler, idempotency, and retry behavior.
- Offline-resilient PWA behavior.
- Evidence/media storage.
- API token model and scopes.
- Handoff snapshot model.
- Manager log search strategy.
- Deployment and backup strategy.
- 86 board domain model and visibility rules.
- Incident/guest recovery workflow.
- Notification policy and escalation model.
- Domain event, audit event, and outbox separation.
- Checklist library versioning and local customization strategy.
- Data retention and offboarding policy.
- Support console safety boundaries.
- Offline conflict taxonomy (idempotent / stale-but-legal / stale-and-illegal) and the never-drop-captured-work rule.
- Compliance-evidence timestamp provenance (client-attested capture time vs. server receipt time).
- Template version pinning at materialization and the apply-to-future-unstarted-shifts action.
- Consistent-read handoff snapshot and CLOSED freeze semantics.
- Carry-forward as projection over a single record.
- Escalation occurrence identity `(target, threshold)`.
- Two-phase (contingent) evidence-required completion.

---

## 21. Risks

Product risks:

- Scope creep into payroll, scheduling, POS, inventory, or training.
- Independent operators may need faster onboarding than a sophisticated system suggests.
- Staff adoption depends on phone-speed interactions during service.

Technical risks:

- Timezone and business-date bugs around overnight shifts and DST.
- HTMX plus offline queue complexity.
- Scheduler idempotency under retry and concurrent workers.
- Evidence upload reliability on weak networks.
- Tenant leakage through careless querysets.
- Overbuilding generic enterprise features before the hospitality operating loop feels excellent.
- Notification fatigue during service.
- Sensitive guest/staff notes being overexposed without clear visibility and retention controls.
- Analytics becoming vanity metrics instead of operational coaching signals.

Mitigations:

- Keep refusals explicit.
- Test time and tenancy hardest.
- Build vertical operating workflows early, but do not reduce final scope.
- Make policies and services reusable across web, API, Celery, and offline replay.
- Treat the manager log and handoff as core product surfaces from the beginning.
