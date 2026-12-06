# ADR 0051 — External Automation Provider Boundary

## Status

Accepted for Jarvis v1.6 Sprint 6.

## Decision

Jarvis Core remains the decision, permission, verification, memory, and session authority. External automation runtimes such as n8n are replaceable providers behind the `AutomationProvider` contract and the provider-neutral `automation.*` capability namespace.

The Planner selects `automation.workflow.run`; it never constructs n8n URLs or workflow IDs. A Plugin resolves a user-visible workflow name against a provider-supplied canonical catalog. Zero matches fail as `NOT_FOUND`; multiple matches fail as `AMBIGUOUS`. No arbitrary workflow ID may be invented.

`automation.workflow.run` is always an external write. Core policy owns the `ASK` decision, and provider dispatch before approval is forbidden. Installation, enablement, manifest declarations, or Plugin trust do not constitute action approval.

Credentials are available only through the permission-aware Plugin SDK secrets facade. Endpoint configuration is available through settings. Neither credentials nor provider raw payloads enter Planner prompts, artifacts, events, or memory.

Execution is verified using a provider execution identity and terminal status. HTTP acceptance alone is insufficient. Side-effecting run requests are not blindly retried; an idempotency/correlation key is sent and ambiguous transport outcomes remain failures requiring reconciliation.

Plugin/provider failures degrade the Automation Plugin without terminating Core. Provider-specific payloads remain inside the adapter; Core receives typed workflow and execution results.

## Consequences

- n8n can be replaced by Make, Power Automate, or a local engine without changing Planner capability IDs.
- n8n workflow authoring and autonomous background automation remain out of scope.
- OS process isolation and provider signing remain future hardening work.
