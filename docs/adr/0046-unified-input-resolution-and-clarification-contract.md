# ADR 0046 — Unified Input Resolution and Clarification Contract

## Status

Accepted and implemented by Jarvis v1.6 Sprint 1. The v1.5 contract remains
the authority for Runtime behavior.

## Context

Jarvis accepts inputs whose entities, times, recipients, or requested actions
can be incomplete or ambiguous. Treating an unclear request as a Permission
question is unsafe: the user cannot meaningfully authorize an action that
Jarvis has not resolved.

Clarification and Permission represent different decisions:

- Clarification: does Jarvis understand exactly what action is requested?
- Permission: may Jarvis execute that already-understood action?

## Decision

All execution routes converge on an `InputResolution` contract before a Goal
is planned or submitted for Permission review.

```text
Explicit Input
  -> Conversation Context
  -> Input Resolution
  -> Goal Specification
  -> Planner Memory
  -> Planner
  -> Validator
  -> Permission
  -> Execution
```

The conceptual contract is:

```text
InputResolution
  status: RESOLVED | NEEDS_CLARIFICATION | INVALID | UNSUPPORTED
  reason: MissingInput | AmbiguousEntity | InvalidTemporalExpression |
          LowConfidenceTranscript | ConflictingContext | ExpiredReference |
          UnsupportedGoal
  field: string?
  candidates: Candidate[]
  confidence: number
  provenance: ValueProvenance?
  suggestedQuestion: string?
  recoverable: boolean
```

`WAITING_FOR_CLARIFICATION` is an official non-terminal execution/goal state.
A follow-up answer fills the unresolved field in the existing Goal/Session and
resumes resolution. It is not automatically interpreted as an unrelated new
Goal. Short responses such as a time, ordinal, name, “yes”, or “no” are valid
follow-up inputs while this state is active and must not be discarded as
noise.

Context values retain the established precedence:

```text
Explicit Input
> Explicit Control Command
> Current Turn Entity
> Conversation Context
> User Preference
> System Default
```

For destructive or externally mutating operations, Jarvis must not infer a
core target, recipient, amount, file, calendar event, or execution time from a
System Default or low-confidence context. Such requests remain
`NEEDS_CLARIFICATION`. Multiple viable candidates are never selected
arbitrarily.

Read-only requests with unresolved material fields require clarification.
Externally mutating requests with unresolved material fields must never reach
Permission review or execution. Only a `RESOLVED` Goal can be planned,
validated, presented for Permission, and executed.

Permission rejection remains a separate terminal outcome (`PermissionDenied`)
after resolution. Clarification failure, expiration, cancellation, and
unsupported input do not imply Permission denial.

## Safety invariants

- Uncertain reads clarify; uncertain external changes never execute.
- Permission cannot substitute for Input Resolution.
- PreviousResult, ArtifactRef, Memory, and Conversation Context are evidence,
  not authority to guess a mutation target.
- Promoted Memory and previous Permission history cannot bypass resolution,
  revalidation, or current Permission.
- Resolution provenance and confidence remain observable without storing raw
  sensitive input in Diagnostics.
- Resume must preserve Goal/Session lineage and avoid duplicate side effects.

## Consequences

- Voice and Text follow-ups can share one clarification contract.
- Planner, Validator, Permission, Dashboard, and Analytics receive explicit
  reasons for pauses instead of interpreting ad-hoc strings.
- Existing v1.5 behavior and RC results are unchanged because this ADR adds no
  Runtime feature.
- A future implementation must add contract, serialization, resume, privacy,
  and E2E tests before enabling the state in production.

## v1.6 Sprint 1 implementation

- `jarvis.input_resolution` owns the typed contract, deterministic resolver
  chain, clarification store, resume semantics, and resolution analytics.
- `NativePlanningCoordinator` enforces the Planner hard gate.
- Runtime observability exposes resolution lifecycle events and the Dashboard
  Input Resolution projection.
- Permission remains downstream and is not represented by `InputResolution`.

## Out of scope for v1.5

- A new Input Resolution engine
- New entity extraction or temporal parsing algorithms
- Automatic candidate selection
- Permission policy changes
- Planner behavior changes
