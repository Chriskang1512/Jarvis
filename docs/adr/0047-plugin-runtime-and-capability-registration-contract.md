# ADR 0047 — Plugin Runtime and Capability Registration Contract

## Status

Accepted and implemented by Jarvis v1.6 Sprint 2.

## Context

Jarvis already owns stable Capability, Planner, TaskGraph validation,
Permission, execution, EventBus, Memory, and Artifact contracts. Extensions
must reuse those contracts without gaining authority over Core policy or
direct access to internal persistence and execution objects.

## Decision

An installed Plugin is a local directory containing a validated
`manifest.json` and a relative Python entry point. The manifest declares
identity, semantic version, Plugin API version, capabilities, providers, and
requested permissions. Secrets are forbidden in manifests.

Lifecycle is authoritative in `PluginRegistry`:

```text
DISCOVERED -> LOADED -> ENABLED -> DISABLED
                    \-> FAILED
DISCOVERED -> INCOMPATIBLE
```

Only `ENABLED` Plugins expose executable handlers. Disable and failure remove
their Capability operations and Provider routes. Duplicate Plugin,
Capability, and Provider identifiers are rejected. Entry points must remain
inside their Plugin directory. Unsupported `apiVersion` values are never
imported.

Plugin capabilities register as existing `CapabilityOperationMetadata` and
therefore enter the standard Planner snapshot alongside Native capabilities.
The Planner receives no Plugin-specific execution path.

```text
Input Resolution -> Planner -> Capability Registry
 -> TaskGraph Validator -> Permission -> GraphExecutor -> Plugin Adapter
```

A Plugin declares risk and permission requirements but cannot authorize its
own execution. Write capabilities cannot declare `safe`. Direct execution is
guarded by Registry status, while production execution remains routed through
validated TaskGraphs and the standard Permission gate.

Plugin API v1 exposes only `PluginContext` facades for logging, events,
artifacts, HTTP, read-only settings, and scoped secrets. Planner internals,
Memory databases, Permission state, Session databases, TaskGraph executor
internals, and secret storage are not provided.

Plugin exceptions transition only that Plugin to `FAILED`, unregister its
routes, emit lifecycle events, and propagate a normalized capability failure.
Other Plugins and Native capabilities remain available.

## Compatibility

Core supports Plugin API version `1`. A mismatched Plugin becomes
`INCOMPATIBLE`; forced loading is prohibited. Per-Plugin environments,
dependency installation, signing, process isolation, marketplaces, updates,
and remote downloads are intentionally deferred.

## Consequences

- New local capabilities can be installed without editing Planner rules or
  Core execution code.
- Plugin lifecycle and Capability registration are observable through EventBus
  traces and Dashboard projections.
- Plugin code runs in the Jarvis Python process for this MVP and is therefore
  not a security sandbox. Trust is constrained by contracts and routing, not
  OS-level isolation.
