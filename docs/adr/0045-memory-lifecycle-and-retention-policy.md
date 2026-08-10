# ADR 0045 — Memory Lifecycle and Retention Policy

## Status

Accepted for Jarvis v1.5 Sprint 6.

## Decision

Immutable `ExecutionMemoryRecord` remains the audit source. Mutable usage and
retention data is stored separately as `MemoryLifecycleMetadata`, keyed by the
stable memory record ID. The lifecycle states are `ACTIVE`, `PROMOTED`,
`ARCHIVED`, `EXPIRED`, and `DELETED`.

Only `ACTIVE` and `PROMOTED` records participate in normal Planner Memory
Search. Promotion is a deterministic ranking signal; it never bypasses current
Capability, Provider, Permission, identity, temporal, artifact, or external
state revalidation. Prior permission approval is historical evidence only and
is never an authorization source or promotion candidate.

Promotion requires three actual uses, three successful revalidations, and
three successful executions by default. Archive, expiration, and logical
deletion remain distinct. Policies are scope-aware and configurable. External
state receives a short TTL; execution memories and planner hints have separate
defaults; user preferences can use a longer-lived policy.

`MemoryLifecycleService` is explicitly invoked at runtime startup, execution
completion, or by an operator. Sprint 6 does not add a daemon or alter the
Sprint 5 ranking/revalidation algorithm. Lifecycle persistence and projection
failures are observational and must not change an execution outcome.

## Consequences

- Source execution history and Replay remain reproducible.
- Archived, expired, and deleted memories cannot leak into Planner candidates.
- Lifecycle policy remains explainable and testable without ML scoring.
- Promoted-but-stale memory is rejected by the existing revalidation gate.
