# ADR 0048 — Plugin Packaging, Installation & Update Semantics

Status: Accepted

## Decision

Jarvis Plugin API v1 packages are local directories containing `manifest.json`
and the declared Python entry point. README, requirements, assets, schemas, and
tests are optional. Plugin version is SemVer and independent from API version.

Installation uses inspect → validate → isolated smoke load → commit. Candidate
files remain in a hidden same-filesystem staging directory until validation
succeeds. Discovery ignores hidden staging and rollback directories. Dependency
inspection is read-only and never invokes pip.

Updates smoke-test the candidate before disabling the current Plugin. Commit
uses a directory switch. If candidate registration fails, the previous directory
and enabled state are restored. Metadata records source, SHA-256 package hash,
timestamps, enabled state, and the last-known-good version.

Uninstall shuts down and unregisters capabilities/providers before deleting only
the Plugin package. Execution Memory, Artifacts, and audit events remain intact.

Capability conflicts fail closed. Installation acceptance does not grant action
permission: runtime execution remains Planner → Validator → Permission →
Dispatcher → Plugin. Manifest declarations are not authority.

## Deferred

Marketplace, remote arbitrary install, automatic dependency installation,
signing/PKI, publisher trust, per-Plugin venv, process sandbox, and automatic
updates remain out of scope.
