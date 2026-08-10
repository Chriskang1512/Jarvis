# ADR 0042: Runtime Analytics Architecture

Status: Accepted

## Context

Jarvis needs operational insight without coupling planning or execution to a
metrics subsystem. Raw logs explain individual events, but they do not provide
stable success, reliability, latency, retry, Provider, Ability, or failure
trends suitable for operating the platform.

## Decision

Runtime Analytics is an independent read model whose only domain input is the
immutable `ExecutionSummary`:

```text
ExecutionSummary
-> SafeRuntimeAnalyticsHandler
-> RuntimeAnalyticsAggregator
-> Metrics Repository
-> REST / Dashboard
```

- Runtime and GraphExecutor do not query Analytics or depend on its outcome.
- Direct Execution remains a supported fast path. Its terminal `RuntimeTask`
  transition is adapted into the same privacy-safe `ExecutionSummary` contract,
  so Direct and Native executions share Analytics without sharing executors.
- Aggregation is fail-open and emits an observable failure when persistence or
  calculation fails.
- A Session ID is an idempotency key, preventing replayed completion events
  from incrementing metrics twice.
- Aggregation is incremental. It persists Daily, ISO Weekly, and Monthly
  snapshots instead of scanning raw execution history for every request.
- SQLite uses a component schema-version table and ordered migration runner.
- Provider and Ability metrics contain only operational identifiers, counts,
  duration, outcome, and classified error categories.
- Failure categories are Planner, Provider, Permission, Timeout, Verification,
  Memory Persist, and Unknown. Unprovable categories remain Unknown.
- Reliability combines Goal success, Verification success, Retry load, and
  Timeout rate. It is an operational score, not a correctness guarantee.
- Runtime Score is the operator-facing composite: Goal success 40%, latency
  budget compliance 20%, Retry health 15%, Verification health 15%, and
  Provider success 10%.
- Seven-day trend signals compare earlier and recent Daily snapshots. They are
  deterministic observations with sample counts, not AI forecasts or promises
  about future behavior.
- Runtime Grade is derived from Runtime Score: `A+ / Excellent` at 97 or above,
  `A / Healthy` at 90, `B / Watch` at 80, `C / Warning` at 70, and
  `D / Critical` below 70.
- `DailyRuntimeReport` is an immutable projection of the persisted Daily
  snapshot. It is regenerated automatically as completed executions update the
  snapshot, avoiding a second source of truth.
- Weekly and Monthly Reviews are projections of their corresponding aggregate
  snapshots. Weekly improvement compares phase averages with the prior week;
  Monthly Best/Worst Day is selected from Daily Runtime Scores in that month.
  Reviews never rescan raw Provider responses or Runtime logs.
- Runtime Achievements use stable IDs and are deterministically reconstructed
  from Daily Snapshots. Each badge exposes its target, progress, unlock state,
  and first qualifying date; replay cannot create duplicate achievements.
- Performance budgets generate warnings; they never change execution policy.
- The bottleneck detector identifies the phase with the largest accumulated
  duration. It does not automatically optimize Runtime behavior.

## Privacy

ExecutionSummary analytics fields are allowlisted. User input, mail content,
calendar titles, contacts, Provider raw responses, tokens, and file contents
are not stored in Analytics snapshots.

## Consequences

Dashboard operators can inspect Runtime health, trends, Provider/Ability use,
failure composition, and bottlenecks without granting Dashboard control over
Runtime. Future optimization may consume these metrics through a separate
validated policy boundary; automatic optimization is out of scope here.
