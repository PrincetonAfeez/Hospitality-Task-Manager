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
  UUID idempotency key, and replays them to `POST /api/v1/offline/replay/`. `start`,
  `complete` and `skip` are queued.
- **Replay is idempotent by constraint, not by convention.** Each mutation claims a row in
  `AppliedMutation`, unique on `(location, idempotency_key)`, in the same transaction as
  the write. A read-then-write check would let two concurrent deliveries of one key both
  pass; a single column on the task (the first attempt) could only remember the most
  recent key, so an earlier re-delivery resurfaced as a phantom conflict.
- **Replay enforces the same authorization as the online path.** It is scope-gated
  identically to `/tasks/<id>/<action>/`; anything one refuses, the other refuses.
- **Stale-and-illegal replay is preserved, not dropped.** When a queued mutation is no
  longer a legal transition (a manager already closed the shift), the attempt is written
  to `OfflineReplayConflict` with the payload and the ids of any captured evidence, for
  manager adjudication — and the key is still claimed, so re-delivery does not pile up
  duplicate conflicts.
- **Evidence is validated on arrival, not on assertion.** `shifts/evidence.py` decodes the
  bytes of a photo rather than trusting the declared kind or content type.
- **Photo evidence is explicitly online-only.** It needs a live multipart upload, so the
  client refuses to queue a completion carrying a file and tells the operator to resubmit
  when connected. Queueing it without the photo would strand the task in
  `completion_pending_evidence` with the image lost — a silent failure is worse than a
  visible one. Text and numeric readings queue normally.

## Consequences

Compliance exports can distinguish server receipt from client-attested offline capture.
Captured offline work is never silently dropped when replay fails. The cost is that a
conflict requires a human decision — the system deliberately does not guess.

## History

This ADR was written before the mechanism existed. `captured_offline`,
`client_idempotency_key`, `TaskInstance.idempotency_key`, `OfflineReplayConflict` and
`preserve_offline_conflict()` were all present in the codebase but unreachable: there was
no queue, no replay endpoint, and no caller. The client only toggled an "Online"/"Offline"
label.

A first remediation pass built the queue, the replay endpoint and the conflict path, but
shipped three defects that a second review caught: the endpoint used bare
`IsAuthenticated`, so a read-only API token could drive writes it was refused elsewhere;
dedup lived in a single overwritable column on the task, and matched on blanks — a
mutation submitted with an empty key was reported as an already-applied duplicate and
discarded by the client; and only `start` and `skip` were ever queued, so `complete` — the
action the whole feature exists for — simply failed offline. The design above is the
corrected one, and each of those failures has a named regression test in
`tests/test_round2_regressions.py`.
