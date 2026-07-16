# ADR 0002: Offline Evidence Provenance

## Status

Accepted.

## Decision

Evidence records carry `captured_at`, `received_at`, `captured_offline`, validation status, and client idempotency key. Stale-and-illegal offline replay is represented by `OfflineReplayConflict`, which preserves captured evidence identifiers for manager adjudication.

## Consequences

Compliance exports can distinguish server receipt from client-attested offline capture. Captured offline work is never silently dropped when replay fails.
