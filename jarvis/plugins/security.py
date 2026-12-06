"""Core-authoritative Plugin trust, permission and SDK access policy."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from jarvis.debug_trace import trace_event


class PluginTrustLevel(str, Enum):
    BUILT_IN = "BUILT_IN"
    VERIFIED = "VERIFIED"
    LOCAL_TRUSTED = "LOCAL_TRUSTED"
    UNTRUSTED = "UNTRUSTED"
    BLOCKED = "BLOCKED"


class PermissionScope(str, Enum):
    NETWORK_OUTBOUND = "network.outbound"
    SECRETS_READ = "secrets.read"
    SETTINGS_READ = "settings.read"
    FILESYSTEM_READ = "filesystem.read"
    FILESYSTEM_WRITE = "filesystem.write"
    CONTACTS_READ = "contacts.read"
    CALENDAR_READ = "calendar.read"
    CALENDAR_WRITE = "calendar.write"
    MAIL_READ = "mail.read"
    MAIL_SEND = "mail.send"
    ARTIFACTS_READ = "artifacts.read"
    ARTIFACTS_WRITE = "artifacts.write"
    AUTOMATION_READ = "automation.read"
    AUTOMATION_EXECUTE = "automation.execute"


class PluginPermissionState(str, Enum):
    GRANTED = "GRANTED"
    DENIED = "DENIED"
    ASK = "ASK"


class PluginPermissionDecision(str, Enum):
    ALLOW = "ALLOW"
    ASK = "ASK"
    DENY = "DENY"
    BLOCK = "BLOCK"


class CapabilityRisk(str, Enum):
    READ = "READ"
    WRITE = "WRITE"
    DESTRUCTIVE = "DESTRUCTIVE"
    EXTERNAL_WRITE = "EXTERNAL_WRITE"
    SENSITIVE_READ = "SENSITIVE_READ"
    SYSTEM_CONTROL = "SYSTEM_CONTROL"


SCOPE_ALIASES = {
    "network": PermissionScope.NETWORK_OUTBOUND,
    "secrets": PermissionScope.SECRETS_READ,
}

CORE_CAPABILITY_POLICY = {
    "contacts.search": (CapabilityRisk.SENSITIVE_READ, PermissionScope.CONTACTS_READ, PluginPermissionDecision.ALLOW),
    "contacts.get": (CapabilityRisk.SENSITIVE_READ, PermissionScope.CONTACTS_READ, PluginPermissionDecision.ALLOW),
    "calendar.search_events": (CapabilityRisk.SENSITIVE_READ, PermissionScope.CALENDAR_READ, PluginPermissionDecision.ALLOW),
    "calendar.get_event": (CapabilityRisk.SENSITIVE_READ, PermissionScope.CALENDAR_READ, PluginPermissionDecision.ALLOW),
    "calendar.create_event": (CapabilityRisk.EXTERNAL_WRITE, PermissionScope.CALENDAR_WRITE, PluginPermissionDecision.ASK),
    "calendar.update_event": (CapabilityRisk.EXTERNAL_WRITE, PermissionScope.CALENDAR_WRITE, PluginPermissionDecision.ASK),
    "calendar.delete_event": (CapabilityRisk.DESTRUCTIVE, PermissionScope.CALENDAR_WRITE, PluginPermissionDecision.ASK),
    "mail.search": (CapabilityRisk.SENSITIVE_READ, PermissionScope.MAIL_READ, PluginPermissionDecision.ALLOW),
    "mail.get": (CapabilityRisk.SENSITIVE_READ, PermissionScope.MAIL_READ, PluginPermissionDecision.ALLOW),
    "mail.send": (CapabilityRisk.EXTERNAL_WRITE, PermissionScope.MAIL_SEND, PluginPermissionDecision.ASK),
    "automation.workflow.list": (CapabilityRisk.SENSITIVE_READ, PermissionScope.AUTOMATION_READ, PluginPermissionDecision.ALLOW),
    "automation.workflow.get": (CapabilityRisk.SENSITIVE_READ, PermissionScope.AUTOMATION_READ, PluginPermissionDecision.ALLOW),
    "automation.execution.get": (CapabilityRisk.SENSITIVE_READ, PermissionScope.AUTOMATION_READ, PluginPermissionDecision.ALLOW),
    "automation.workflow.run": (CapabilityRisk.EXTERNAL_WRITE, PermissionScope.AUTOMATION_EXECUTE, PluginPermissionDecision.ASK),
    "system.shutdown": (CapabilityRisk.SYSTEM_CONTROL, None, PluginPermissionDecision.BLOCK),
    "file.delete": (CapabilityRisk.DESTRUCTIVE, PermissionScope.FILESYSTEM_WRITE, PluginPermissionDecision.BLOCK),
}


def normalize_scope(value):
    if isinstance(value, PermissionScope):
        return value
    text = str(value).lower()
    if text in SCOPE_ALIASES:
        return SCOPE_ALIASES[text]
    return PermissionScope(text)


@dataclass(frozen=True)
class PluginPermissionEvaluation:
    decision: PluginPermissionDecision
    risk: CapabilityRisk
    scope: PermissionScope | None
    reason: str


class PluginSecurityPolicy:
    """Persistent policy used by both SDK context construction and dispatch."""

    SENSITIVE_UNTRUSTED = frozenset({
        PermissionScope.SECRETS_READ, PermissionScope.FILESYSTEM_WRITE,
        PermissionScope.CALENDAR_WRITE, PermissionScope.MAIL_SEND,
        PermissionScope.AUTOMATION_EXECUTE,
    })

    def __init__(self, path=None, *, event_bus=None):
        self.path = Path(path) if path else None
        self.event_bus = event_bus
        self._trust = {}
        self._grants = {}
        self._load()

    def trust(self, plugin_id, default=PluginTrustLevel.UNTRUSTED):
        return PluginTrustLevel(self._trust.get(str(plugin_id), default.value))

    def set_trust(self, plugin_id, level):
        level = PluginTrustLevel(level)
        self._trust[str(plugin_id)] = level.value
        self._save()
        trace_event("runtime.plugin.plugin_trust_changed", pluginId=str(plugin_id), trust=level.value)
        return level

    def grant(self, plugin_id, scope, state):
        scope = normalize_scope(scope)
        state = PluginPermissionState(state)
        self._grants.setdefault(str(plugin_id), {})[scope.value] = state.value
        self._save()
        return state

    def grant_state(self, plugin_id, scope):
        scope = normalize_scope(scope)
        value = self._grants.get(str(plugin_id), {}).get(scope.value)
        return PluginPermissionState(value) if value else PluginPermissionState.ASK

    def can_access(self, plugin_id, scope, *, declared=()):
        scope = normalize_scope(scope)
        declared_scopes = {normalize_scope(item) for item in declared}
        trust = self.trust(plugin_id)
        if trust == PluginTrustLevel.BLOCKED or scope not in declared_scopes:
            return False
        if trust == PluginTrustLevel.UNTRUSTED and scope in self.SENSITIVE_UNTRUSTED:
            return False
        return self.grant_state(plugin_id, scope) == PluginPermissionState.GRANTED

    def evaluate_capability(self, plugin_id, definition, *, confirmed=False):
        trust = self.trust(plugin_id)
        capability_id = str(definition.id)
        core = CORE_CAPABILITY_POLICY.get(capability_id)
        declared_risk = _risk(definition)
        risk, scope, baseline = core or (declared_risk, _scope_for(capability_id, declared_risk), _baseline(declared_risk))
        if _rank(declared_risk) > _rank(risk):
            risk = declared_risk
            baseline = _baseline(risk)
        if trust == PluginTrustLevel.BLOCKED:
            return self._result(plugin_id, capability_id, PluginPermissionDecision.BLOCK, risk, scope, "Plugin is blocked.")
        if scope and trust == PluginTrustLevel.UNTRUSTED and scope in self.SENSITIVE_UNTRUSTED:
            return self._result(plugin_id, capability_id, PluginPermissionDecision.BLOCK, risk, scope, "Untrusted Plugin cannot use sensitive scope.")
        if scope:
            state = self.grant_state(plugin_id, scope)
            if state == PluginPermissionState.DENIED:
                return self._result(plugin_id, capability_id, PluginPermissionDecision.DENY, risk, scope, "Plugin scope denied.")
            if state == PluginPermissionState.ASK and baseline == PluginPermissionDecision.ALLOW:
                baseline = PluginPermissionDecision.ASK
        if baseline == PluginPermissionDecision.ASK and confirmed:
            baseline = PluginPermissionDecision.ALLOW
        return self._result(plugin_id, capability_id, baseline, risk, scope, "Core Plugin permission policy.")

    def snapshot(self, plugin_id, permissions=()):
        return {
            "trust": self.trust(plugin_id).value,
            "permissionGrants": [
                {"scope": normalize_scope(scope).value, "state": self.grant_state(plugin_id, scope).value}
                for scope in permissions
            ],
        }

    def remove(self, plugin_id):
        self._trust.pop(str(plugin_id), None)
        self._grants.pop(str(plugin_id), None)
        self._save()

    def _result(self, plugin_id, capability_id, decision, risk, scope, reason):
        trace_event("runtime.plugin.plugin_permission_evaluated", pluginId=plugin_id,
                    capabilityId=capability_id, decision=decision.value,
                    risk=risk.value, scope=scope.value if scope else "")
        suffix = {PluginPermissionDecision.ALLOW: "allowed", PluginPermissionDecision.ASK: "requested",
                  PluginPermissionDecision.DENY: "denied", PluginPermissionDecision.BLOCK: "blocked"}[decision]
        trace_event(f"runtime.plugin.plugin_permission_{suffix}", pluginId=plugin_id,
                    capabilityId=capability_id, scope=scope.value if scope else "")
        return PluginPermissionEvaluation(decision, risk, scope, reason)

    def _load(self):
        if not self.path or not self.path.is_file():
            return
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            self._trust = dict(value.get("trust", {}))
            self._grants = {key: dict(item) for key, item in value.get("grants", {}).items()}
        except (OSError, ValueError):
            self._trust, self._grants = {}, {}

    def _save(self):
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        candidate = self.path.with_suffix(".tmp")
        candidate.write_text(json.dumps({"trust": self._trust, "grants": self._grants}, indent=2), encoding="utf-8")
        candidate.replace(self.path)


def production_plugin_security_policy(path="data/plugins/security-policy.json", *, event_bus=None):
    """Load policy and migrate the already-approved Sprint 4 reference Plugin once."""
    policy = PluginSecurityPolicy(path, event_bus=event_bus)
    plugin_id = "jarvis.plugin.google-workspace"
    if plugin_id not in policy._trust:
        policy.set_trust(plugin_id, PluginTrustLevel.LOCAL_TRUSTED)
        for scope in (
            PermissionScope.CONTACTS_READ, PermissionScope.CALENDAR_READ,
            PermissionScope.MAIL_READ, PermissionScope.NETWORK_OUTBOUND,
            PermissionScope.SECRETS_READ, PermissionScope.SETTINGS_READ,
        ):
            policy.grant(plugin_id, scope, PluginPermissionState.GRANTED)
        for scope in (PermissionScope.CALENDAR_WRITE, PermissionScope.MAIL_SEND):
            policy.grant(plugin_id, scope, PluginPermissionState.ASK)
    automation_id = "jarvis.plugin.automation"
    if automation_id not in policy._trust:
        policy.set_trust(automation_id, PluginTrustLevel.LOCAL_TRUSTED)
        for scope in (
            PermissionScope.AUTOMATION_READ, PermissionScope.NETWORK_OUTBOUND,
            PermissionScope.SECRETS_READ, PermissionScope.SETTINGS_READ,
        ):
            policy.grant(automation_id, scope, PluginPermissionState.GRANTED)
        policy.grant(automation_id, PermissionScope.AUTOMATION_EXECUTE, PluginPermissionState.ASK)
    return policy


def _risk(definition):
    text = str(getattr(definition, "risk_level", "read")).upper()
    if getattr(definition, "destructive", False):
        return CapabilityRisk.DESTRUCTIVE
    if not getattr(definition, "read_only", True) and text in {"READ", "WRITE"}:
        return CapabilityRisk.EXTERNAL_WRITE
    try:
        return CapabilityRisk(text)
    except ValueError:
        return CapabilityRisk.READ


def _scope_for(capability_id, risk):
    domain = capability_id.split(".", 1)[0]
    mapping = {
        ("contacts", False): PermissionScope.CONTACTS_READ,
        ("calendar", False): PermissionScope.CALENDAR_READ,
        ("calendar", True): PermissionScope.CALENDAR_WRITE,
        ("mail", False): PermissionScope.MAIL_READ,
        ("mail", True): PermissionScope.MAIL_SEND,
        ("automation", False): PermissionScope.AUTOMATION_READ,
        ("automation", True): PermissionScope.AUTOMATION_EXECUTE,
    }
    return mapping.get((domain, risk in {CapabilityRisk.WRITE, CapabilityRisk.EXTERNAL_WRITE, CapabilityRisk.DESTRUCTIVE}))


def _baseline(risk):
    if risk == CapabilityRisk.SYSTEM_CONTROL:
        return PluginPermissionDecision.BLOCK
    if risk in {CapabilityRisk.WRITE, CapabilityRisk.EXTERNAL_WRITE, CapabilityRisk.DESTRUCTIVE}:
        return PluginPermissionDecision.ASK
    return PluginPermissionDecision.ALLOW


def _rank(risk):
    return {CapabilityRisk.READ: 0, CapabilityRisk.SENSITIVE_READ: 1, CapabilityRisk.WRITE: 2,
            CapabilityRisk.EXTERNAL_WRITE: 3, CapabilityRisk.DESTRUCTIVE: 4,
            CapabilityRisk.SYSTEM_CONTROL: 5}[risk]
