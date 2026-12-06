# ADR 0049 — External Integration Plugin Ownership

Status: Accepted

## Context

Google Contacts, Calendar, and Gmail were previously instantiated by Core's
default Ability bootstrap. That made Runtime boot and external implementation
ownership inseparable even though semantic Capability contracts were already
provider-neutral.

## Decision

- Core owns semantic Capability IDs, Input Resolution, Planner, Validator,
  Permission, Dispatcher, verification, Artifact, and Memory contracts.
- An Integration Plugin owns external Provider construction, adapter handlers,
  lifecycle, health, and capability registration.
- Planner output never contains Plugin IDs or Provider implementation names.
- Runtime action permission remains Core authority. Manifest installation and
  declared permissions do not authorize an action.
- Plugin configuration is supplied through the read-only Plugin settings facade;
  OAuth tokens and client secrets are never packaged or exposed in Dashboard.
- Provider failures are recoverable Plugin execution failures. They fail the
  execution node and degrade health without terminating Core or unregistering
  unrelated capabilities.
- Disable/uninstall removes dynamic capabilities. Core must boot and retain
  Voice, Memory, Dashboard, and native abilities without the Integration Plugin.

## Google Workspace extraction

`jarvis.plugin.google-workspace` owns Contacts (2), Calendar (5), and Mail (3)
production operations. It reuses the existing `jarvis.providers.google` shared
Provider library and the provider-neutral native Ability/parser/result contracts.

Compatibility factories under `jarvis.abilities.native.*` and direct Provider
unit tests remain temporarily available as shared-library compatibility surfaces;
Core bootstrap no longer calls those factories. Removal can occur separately
after downstream import migration.

Existing `calendar`, `contacts`, and `mail` configuration sections are passed
unchanged through read-only Plugin settings. No destructive configuration
migration occurs.

The production OAuth request uses the least scopes registered for this Plugin:
`calendar.events`, `contacts`, `gmail.readonly`, and `gmail.send`. Gmail is
wrapped by a read/send facade so read operations cannot silently request
`gmail.modify` behavior.
