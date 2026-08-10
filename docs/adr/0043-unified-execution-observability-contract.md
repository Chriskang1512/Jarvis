# ADR 0043: Unified Execution Observability Contract

Status: Accepted

Date: 2026-08-05

## Context

Jarvis has multiple valid execution paths. Native Graph execution provides a
rich session, node, verification, retry, and artifact lifecycle, while Direct
Execution and legacy `RuntimeTask` execution intentionally retain shorter
paths. Future Plugin execution will add another execution boundary.

When each path publishes different terminal records or Dashboard events,
successful work can become invisible to Timeline, System Health, Provider and
Ability metrics. Fixing that only in the Dashboard would duplicate execution
semantics in a read model and make Analytics dependent on the selected
executor.

## Decision

Every execution path converges on one immutable observability contract:

```text
Native Graph -----------\
Direct Execution --------+-> ExecutionSummary -> Projection Events
Legacy RuntimeTask ------+          |                  |
Future Plugin Execution -/          v                  v
                                  Analytics       Session / Node Read Model
```

The executors remain distinct. Adapters at their terminal and lifecycle
boundaries normalize observations into the shared contract.

### Canonical execution summary

All completed or terminal executions produce the common `ExecutionSummary`
shape. It contains stable execution identity, source, outcome, timestamps,
duration, observed node or operation records, Provider and Ability calls,
permission and verification outcomes, retry counts, and Memory or Artifact
references when those observations exist.

The summary must preserve the execution source. Native Graph, Direct,
Legacy RuntimeTask, and Plugin execution are never made indistinguishable for
diagnostics or audit merely because they share a schema.

The common source fields are `executionMode`, `graphOrigin`, and
`projectionSource`. Direct execution records `DIRECT`, `NONE`, and
`LEGACY_TASK_ADAPTER`; it does not synthesize a Graph ID or Snapshot ID.

Absent observations remain absent. An adapter must not invent synthetic node
success, verification evidence, Provider calls, latency, or retries to make a
short execution path resemble a Native Graph.

### Canonical projection events

All paths publish the same immutable Session and Node projection vocabulary
where applicable. Events carry stable session or execution identity, source,
correlation identity, timestamp, and monotonic sequence information. Adapters
may omit events that did not occur; they may not fabricate lifecycle phases.

Dashboard Projection consumes only this common event contract and exposes a
common Session/Node read model. It does not inspect executor-specific runtime
objects or infer missing terminal state from UI timers.

### Analytics boundary

Analytics consumes the canonical immutable `ExecutionSummary` only. It must
not branch on GraphExecutor, Direct, RuntimeTask, or Plugin implementation
details. Source may be used as a reporting dimension, but not as an alternate
calculation contract.

Scores and grades are evidence-backed:

- no observed executions means no Runtime Score or Grade;
- no observed Provider call means Provider health is `Not observed`;
- missing verification data is not a verification success;
- unknown timing is not zero latency;
- adapters must never turn missing data into perfect health.

### Failure isolation

Observability adapters, projection publishing, and Analytics persistence are
fail-open relative to the user operation. Their failure must not change a
successful Runtime result or repeat an external mutation.

Failures remain observable through a structured event, log, or metric that
contains privacy-safe execution identity, adapter name, source, and error
category. Raw user input, message bodies, calendar titles, contact values,
Provider responses, tokens, and file contents are excluded.

### Idempotency and replay

Execution identity plus summary version is the idempotency boundary for
terminal summaries. Event sequence and event identity protect Projection from
duplicate delivery. Replaying the same journal must reconstruct the same
Session/Node read model and must not increment Analytics twice.

## Consequences

- Simple requests keep the Direct fast path without becoming invisible.
- Native Graph retains its richer lifecycle and audit information.
- Dashboard and Analytics evolve independently of executor implementations.
- Future Plugin SDK executions integrate through an adapter instead of adding
  another Dashboard or Analytics branch.
- Adapter maintenance becomes a required part of introducing a new execution
  path or changing the canonical contract.
- Sparse Direct or legacy observations may produce incomplete metrics, which
  are shown as unknown rather than replaced with misleading values.

## Non-goals

This decision does not merge executors, require Direct requests to create a
Native TaskGraph, let Dashboard control Runtime, or authorize Analytics to
change planning and execution policy.

## Verification

Contract and integration tests must prove that:

1. Native, Direct, and Legacy terminal paths emit the shared summary contract.
2. Their source identities remain distinguishable.
3. Dashboard reconstructs common Session/Node views without runtime-object
   access.
4. replay and duplicate delivery are idempotent.
5. adapter failure does not change the execution outcome.
6. executions with insufficient evidence display `Not observed` and do not
   produce a Runtime Score or Grade.
7. sensitive values never cross the observability allowlist.
