# ADR 0002: Offline Evidence Provenance

## Status

Accepted. Implemented (see "History" — this ADR described an unbuilt design for some time).

## Context

Floor tablets lose connectivity mid-service. Work completed during an outage must not be
lost, must not be silently replayed over someone else's later decision, and must not be
able to launder client-attested claims into the compliance record.

## Decision

Evidence records carry `captured_at`, `received_at`, `captured_offline`, validation
status, and a client idempotency key.

- **`received_at` is the only trusted timestamp.** It is the server's own clock.
  `captured_at` and `captured_offline` are client-supplied and therefore untrusted
  attestations; they are recorded and exported *as claims*, never used to make an
  authorization or gating decision.
- **The client queues mutations in IndexedDB** (`shifts/static/shifts/app.js`) keyed by a
  UUID idempotency key, and replays them to `POST /api/v1/offline/replay/`.
- **Replay is idempotent.** `TaskInstance.idempotency_key` records the applied key, so a
  duplicate replay is a no-op rather than a second transition.
- **Stale-and-illegal replay is preserved, not dropped.** When a queued mutation is no
  longer a legal transition (a manager already closed the shift), the attempt is written
  to `OfflineReplayConflict` with the payload and the ids of any captured evidence, for
  manager adjudication.
- **Evidence is validated on arrival, not on assertion.** `shifts/evidence.py` decodes the
  bytes of a photo rather than trusting the declared kind or content type.

## Consequences

Compliance exports can distinguish server receipt from client-attested offline capture.
Captured offline work is never silently dropped when replay fails. The cost is that a
conflict requires a human decision — the system deliberately does not guess.

## History

This ADR was written before the mechanism existed. `captured_offline`,
`client_idempotency_key`, `TaskInstance.idempotency_key`, `OfflineReplayConflict` and
`preserve_offline_conflict()` were all present in the codebase but unreachable: there was
no queue, no replay endpoint, and no caller. The client only toggled an "Online"/"Offline"
label. The remediation pass built the queue, the replay endpoint, and the conflict path
described above.
