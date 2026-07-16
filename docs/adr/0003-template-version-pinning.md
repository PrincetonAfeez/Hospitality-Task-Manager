# ADR 0003: Template Version Pinning

## Status

Accepted.

## Decision

`Shift.template_version` and `TaskInstance.pinned_template_version` are copied at materialization. Running shifts are not resynced when templates change.

## Consequences

Historical shift work remains explainable. Future template-update workflows can target only unstarted shifts inside a declared materialization horizon.
