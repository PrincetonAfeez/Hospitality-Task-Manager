# ADR 0001: Explicit Domain Transition Methods

## Status

Accepted for the first runnable build.

## Context

The product scope calls for governed state machines and names `django-fsm-2` as the default dependency after an ADR. The current workstation does not have that dependency installed, and the immediate goal is a runnable capstone foundation.

## Decision

Shift and task state transitions are implemented as explicit guarded model methods. Write workflows call those methods inside transactional service functions. Each transition records audit events and, where appropriate, domain/outbox events.

## Consequences

The app runs without an extra FSM dependency. The transition surface is still centralized and testable, so introducing `django-fsm-2` later is a mechanical refactor rather than a domain rewrite.
