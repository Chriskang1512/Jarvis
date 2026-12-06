# ADR 0050 — Plugin Trust, Permission Scope & SDK Access Policy

- Status: Accepted
- Date: 2026-08-10

## Decision

Jarvis Core remains the sole permission authority for Plugin execution. A Manifest declares requested scopes; installation, enablement, or a Plugin-declared risk never grants them.

Trust is typed as `BUILT_IN`, `VERIFIED`, `LOCAL_TRUSTED`, `UNTRUSTED`, or `BLOCKED`. Scope state is persisted per Plugin as `GRANTED`, `ASK`, or `DENIED`; runtime decisions are `ALLOW`, `ASK`, `DENY`, or `BLOCK`.

Core capability policy is evaluated after planning and validation and before Plugin dispatch. Core risk and the Manifest risk are combined fail-closed: the stronger risk wins. Known external writes such as `calendar.create_event` and `mail.send` require confirmation even if a Plugin declares them read-only or safe.

`PluginContext` is constructed from declared scopes plus persisted grants. Secrets, network, settings, artifacts, and filesystem access are represented by permission-aware facades. Plugin filesystem writes are confined to `data/plugins/<pluginId>`; paths outside that root and cross-Plugin access are denied. Direct Core database, permission store, session store, executor internals, and other Plugin internals remain outside the SDK contract.

Updates that add permission scopes are rejected before activation until the added scopes are reviewed. Blocking a Plugin unregisters its capabilities and persists a non-enabled state. Uninstall removes active grants while audit events remain append-only.

## Policy precedence

1. Core security policy
2. User permission policy
3. Plugin declaration

Trust does not replace per-action approval. Install approval does not replace runtime approval.

## Compatibility exception

The Sprint 4 Google Workspace Plugin currently reuses existing Google Providers whose HTTP and credential-file access predates the SDK facades. Its requested scopes and action permission gates are enforced by Core, and this exception is explicitly temporary; new SDK Plugins must use the context facades.

## Out of scope

OS/process isolation, signing PKI, publisher verification, malware scanning, dependency installation, marketplace trust scoring, and remote execution are deferred.
