# ADR 0044 — Memory-Assisted Planning Safety Contract

## Status

Accepted — Jarvis v1.5 Sprint 5

## Decision

Memory is advisory, never authoritative.

The only supported flow is:

```text
Goal
→ Memory Search
→ Hard Filter
→ Ranking
→ PlannerHint
→ Revalidation
→ Planner
→ New NativeTaskGraph
```

A prior graph is never executed or copied as the current plan. The current
Capability Registry Snapshot, planning policy, permission requirement, and
external state remain authoritative.

## Safety boundaries

- At most three hints enter Planner context.
- Redacted, expired, unverifiable, schema-incompatible, or scope-incompatible
  memories are filtered before ranking.
- Permission History is diagnostic history only. It cannot become approval,
  consent, or a permission downgrade.
- Contact identity, calendar event existence, temporal validity, artifact
  availability, provider availability, and external state are explicitly
  represented as revalidation requirements.
- External identifiers from memory cannot bypass search/read-back validation.
- Memory search and semantic-provider failures are fail-open: planning continues
  without hints.
- PlannerMemoryTrace records candidates, ranking, rejection, revalidation, and
  actual hint use without storing user raw input or sensitive values.

## Explainability and observability

The runtime emits privacy-safe events for search start, completion, and failure.
Dashboard Projection exposes candidate, selected-hint, revalidation, and latency
counts. These observations do not assert that Memory caused an improvement.

## Consequences

Jarvis can learn from verified execution patterns while preserving current-state
verification. This intentionally favors reliability over skipping Calendar,
Contacts, Provider, or Permission checks.
