# ADR Index

This index records the current architecture decision documents for Jarvis.

Note: early ADRs contain duplicate numeric prefixes from older parallel
architecture tracks. New v0.4 orchestration ADRs continue from 0014 onward.

## v0.4 Orchestration ADRs

- 0014 - Intent Planner Contract
- 0015 - Planner Layer Rule
- 0016 - Execution Runner Rule
- 0017 - Execution Context Rule
- 0018 - Result Merge Architecture
- 0019 - Voice Integration Architecture
- 0020 - Scheduler Foundation Architecture
- 0021 - Agent Runtime Architecture
- 0022 - AI Intent Parser Boundary
- 0023 - Google Workspace Cross-Ability Context
- 0024 - Agent Core Integration
- 0025 - Capability Lifecycle Status (Proposed)
- 0034 - Goal and Semantic Context Architecture
- 0035 - Native TaskGraph Domain Architecture
- 0036 - Capability-aware Planning Architecture
- 0037 - Sequential GraphExecutor Runtime
- 0038 - Reliable Graph Execution Architecture
- 0039 - Execution Memory Architecture
- 0040 - Provider-neutral Artifact Manager Architecture
- 0041 - Dashboard Runtime Projection Architecture
- 0042 - Runtime Analytics Architecture
- 0043 - Unified Execution Observability Contract

## Sprint 18 Agent Core

ADR 0024 defines the integration direction for the existing Planner,
Ability Registry, Permission Layer, RuntimeTask, conversation state, checkpoint
resume contract, and Execution Journal.

ADR 0025 records the proposed `Experimental -> Stable -> Deprecated -> Sunset`
capability lifecycle and its privacy-safe Telemetry boundary. It does not
change runtime behavior yet.

- [ADR 0046 — Unified Input Resolution and Clarification Contract](0046-unified-input-resolution-and-clarification-contract.md)

- [ADR 0048 — Plugin Packaging, Installation & Update Semantics](0048-plugin-packaging-installation-and-update-semantics.md)
- [ADR 0049 — External Integration Plugin Ownership](0049-external-integration-plugin-ownership.md)

## Release Candidate Review

- [ADR 0047 — Plugin Runtime and Capability Registration Contract](0047-plugin-runtime-and-capability-registration-contract.md)

ADR 0018 through ADR 0021 are accepted and align with v0.4.0-rc.1:

- Result Merge returns `UnifiedResult`.
- Voice consumes `UnifiedResult.summary`.
- Scheduler models task lifecycle and calls the Execution Kernel.
- Agent Runtime coordinates Scheduler and Execution Kernel lifecycle.
| [0044](0044-memory-assisted-planning-safety-contract.md) | Memory-Assisted Planning Safety Contract | Accepted |
- [ADR 0045 — Memory Lifecycle and Retention Policy](0045-memory-lifecycle-and-retention-policy.md)
| [0050](0050-plugin-trust-permission-scope-and-sdk-access-policy.md) | Plugin Trust, Permission Scope & SDK Access Policy | Accepted |
| [0051](0051-external-automation-provider-boundary.md) | External Automation Provider Boundary | Accepted |
