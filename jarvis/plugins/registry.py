"""Authoritative Plugin lifecycle and capability registration registry."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import json
from pathlib import Path
from threading import RLock

from jarvis.abilities.operations import CapabilityOperationMetadata
from jarvis.core.events.event import BaseEvent
from jarvis.debug_trace import trace_event
from jarvis.plugins.security import (
    PluginPermissionDecision, PluginSecurityPolicy, PluginTrustLevel,
)


class PluginStatus(str, Enum):
    DISCOVERED = "DISCOVERED"
    LOADED = "LOADED"
    ENABLED = "ENABLED"
    DISABLED = "DISABLED"
    FAILED = "FAILED"
    INCOMPATIBLE = "INCOMPATIBLE"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class PluginRecord:
    plugin_id: str
    manifest: object = None
    directory: str = ""
    instance: object = None
    status: PluginStatus = PluginStatus.DISCOVERED
    capability_ids: tuple[str, ...] = ()
    provider_ids: tuple[str, ...] = ()
    error: str = ""

    @property
    def metadata(self):
        return getattr(self.instance, "metadata", self.manifest)

    def to_dict(self):
        manifest = self.manifest.to_dict() if hasattr(self.manifest, "to_dict") else {}
        value = {
            **manifest, "id": self.plugin_id,
            "status": self.status.value, "directory": self.directory,
            "capabilityIds": list(self.capability_ids),
            "providerIds": list(self.provider_ids), "error": self.error,
        }
        metadata = Path(self.directory) / ".jarvis-installation.json" if self.directory else None
        if metadata and metadata.is_file():
            try:
                value["installation"] = json.loads(metadata.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                value["installation"] = {"health": "WARNING", "error": "Installation metadata unreadable"}
        value["health"] = "FAILED" if self.status in {PluginStatus.FAILED, PluginStatus.INCOMPATIBLE} else "HEALTHY"
        summary = {}
        for capability_id in value["capabilityIds"]:
            domain = capability_id.split(".", 1)[0]
            summary[domain] = summary.get(domain, 0) + 1
        value["capabilitySummary"] = summary
        if self.instance is not None and hasattr(self.instance, "health"):
            try:
                health = dict(self.instance.health())
                value.update({key: health[key] for key in (
                    "health", "auth", "connection", "providerHealth", "recentExecution"
                ) if key in health})
            except Exception:
                value["health"] = "DEGRADED"
        return value


class PluginRegistry:
    """Single authoritative source for Plugin status and executable routes."""

    def __init__(self, *, ability_registry=None, event_bus=None, security_policy=None):
        self.plugins = {}
        self.ability_registry = ability_registry
        self.event_bus = event_bus
        self.security_policy_explicit = security_policy is not None
        self.security_policy = security_policy or PluginSecurityPolicy(event_bus=event_bus)
        self._capability_owners = {}
        self._providers = {}
        self._handlers = {}
        self._definitions = {}
        self._lock = RLock()

    def discover(self, manifest, directory):
        with self._lock:
            if manifest.id in self.plugins:
                raise ValueError(f"Plugin '{manifest.id}' is already registered.")
            record = PluginRecord(manifest.id, manifest, str(directory))
            self.plugins[manifest.id] = record
            self._emit("plugin_discovered", record)
            return record

    def record_failure(self, plugin_id, directory, error):
        with self._lock:
            key = str(plugin_id)
            if key in self.plugins:
                raise ValueError(f"Plugin '{key}' is already registered.")
            record = PluginRecord(key, directory=str(directory), status=PluginStatus.FAILED, error=str(error))
            self.plugins[key] = record
            self._emit("plugin_failed", record, errorType=type(error).__name__)
            return record

    def mark_incompatible(self, plugin_id, reason):
        return self._set_status(plugin_id, PluginStatus.INCOMPATIBLE, reason)

    def mark_failed(self, plugin_id, error):
        return self._set_status(plugin_id, PluginStatus.FAILED, str(error))

    def load(self, plugin_id, instance, *, disabled=False):
        with self._lock:
            record = self._require(plugin_id)
            if record.status in {PluginStatus.INCOMPATIBLE, PluginStatus.FAILED}:
                raise RuntimeError(f"Plugin cannot be loaded from {record.status.value}.")
            record = replace(record, instance=instance, status=PluginStatus.DISABLED if disabled else PluginStatus.LOADED, error="")
            self.plugins[plugin_id] = record
            self._emit("plugin_loaded", record)
            return record

    def register(self, plugin):
        """Compatibility registration for legacy builtin plugins."""
        plugin_id = plugin.metadata.id
        with self._lock:
            if plugin_id in self.plugins:
                raise ValueError(f"Plugin '{plugin_id}' is already registered.")
            record = PluginRecord(plugin_id, instance=plugin, status=PluginStatus.LOADED)
            self.plugins[plugin_id] = record
            if getattr(plugin.metadata, "enabled", True):
                record = replace(record, status=PluginStatus.ENABLED)
                self.plugins[plugin_id] = record
            return record

    def enable(self, plugin_id):
        with self._lock:
            record = self._require(plugin_id)
            if self.security_policy.trust(plugin_id) == PluginTrustLevel.BLOCKED:
                record = replace(record, status=PluginStatus.BLOCKED, error="Plugin is blocked by Core security policy.")
                self.plugins[plugin_id] = record
                raise RuntimeError(record.error)
            if record.status not in {PluginStatus.LOADED, PluginStatus.DISABLED}:
                raise RuntimeError(f"Plugin cannot be enabled from {record.status.value}.")
            capabilities = tuple(record.instance.get_capabilities())
            declared = tuple(item.id for item in record.manifest.capabilities) if record.manifest else tuple(getattr(item, "id", "") for item in capabilities)
            actual = tuple(str(getattr(item, "id", "")) for item in capabilities)
            if record.manifest and set(declared) != set(actual):
                raise ValueError("Plugin capabilities do not match manifest declarations.")
            # Preflight the complete set so enable is atomic and never leaves a
            # partially registered Plugin after a late conflict.
            for definition in record.manifest.capabilities if record.manifest else ():
                owner = self._capability_owners.get(definition.id)
                if owner and owner != plugin_id:
                    raise ValueError(f"Capability '{definition.id}' is already registered.")
                if self.ability_registry is not None and self.ability_registry.get_operation(definition.id) is not None:
                    raise ValueError(f"Capability '{definition.id}' conflicts with an existing operation.")
            for definition, capability in zip(record.manifest.capabilities if record.manifest else (), capabilities):
                self._register_capability(record, definition, capability)
            providers = tuple(record.manifest.providers if record.manifest else ())
            for provider in providers:
                owner = self._providers.get(provider)
                if owner and owner != plugin_id:
                    raise ValueError(f"Provider '{provider}' is already registered.")
                self._providers[provider] = plugin_id
            record = replace(record, status=PluginStatus.ENABLED, capability_ids=actual, provider_ids=providers)
            self.plugins[plugin_id] = record
            self._persist_enabled(record, True)
            self._emit("plugin_enabled", record)
            return record

    def disable(self, plugin_id):
        with self._lock:
            record = self._require(plugin_id)
            if record.status != PluginStatus.ENABLED:
                raise RuntimeError("Only enabled plugins can be disabled.")
            self._remove_registrations(record)
            try:
                record.instance.shutdown()
            except Exception as error:
                return self.mark_failed(plugin_id, error)
            record = replace(record, status=PluginStatus.DISABLED, capability_ids=(), provider_ids=())
            self.plugins[plugin_id] = record
            self._persist_enabled(record, False)
            self._emit("plugin_disabled", record)
            return record

    def unregister(self, plugin_id):
        with self._lock:
            record = self._require(plugin_id)
            if record.status == PluginStatus.ENABLED:
                record = self.disable(plugin_id)
            self.plugins.pop(plugin_id, None)
            return record

    def block(self, plugin_id):
        with self._lock:
            record = self._require(plugin_id)
            if record.status == PluginStatus.ENABLED:
                self._remove_registrations(record)
            self.security_policy.set_trust(plugin_id, PluginTrustLevel.BLOCKED)
            record = replace(record, status=PluginStatus.BLOCKED, capability_ids=(), provider_ids=(),
                             error="Plugin is blocked by Core security policy.")
            self.plugins[plugin_id] = record
            self._persist_enabled(record, False)
            self._emit("plugin_blocked", record)
            return record

    def get_plugin(self, plugin_id):
        record = self.plugins.get(plugin_id)
        if record is not None and record.manifest is None and record.instance is not None:
            return record.instance
        return record

    def list_plugins(self):
        return [
            record.instance if record.manifest is None and record.instance is not None else record
            for key in sorted(self.plugins)
            for record in (self.plugins[key],)
        ]

    def records(self):
        return [self.plugins[key] for key in sorted(self.plugins)]

    def list_enabled(self):
        return [
            record.instance if record.manifest is None and record.instance is not None else record
            for record in self.records() if record.status == PluginStatus.ENABLED
        ]

    def list_by_domain(self, domain):
        return [item for item in self.list_plugins() if str(getattr(item.metadata, "domain", "")) == domain]

    def get_status(self, plugin_id):
        record = self.plugins.get(plugin_id)
        return record.status if record else None

    def security_snapshot(self, plugin_id):
        record = self._require(plugin_id)
        permissions = record.manifest.permissions if record.manifest else ()
        return self.security_policy.snapshot(plugin_id, permissions)

    def find_capability(self, capability_id):
        owner = self._capability_owners.get(capability_id)
        return self.plugins.get(owner) if owner else None

    def find_provider(self, provider_id):
        owner = self._providers.get(provider_id)
        return self.plugins.get(owner) if owner else None

    def execution_handlers(self):
        return {capability_id: self._guarded_handler(capability_id) for capability_id in self._handlers}

    def statistics(self):
        counts = {status.value: 0 for status in PluginStatus}
        for record in self.records():
            counts[record.status.value] += 1
        return {"installed": len(self.plugins), **{key.lower(): value for key, value in counts.items()}}

    def _register_capability(self, record, definition, capability):
        capability_id = definition.id
        if capability_id in self._capability_owners:
            raise ValueError(f"Capability '{capability_id}' is already registered.")
        if self.ability_registry is not None and self.ability_registry.get_operation(capability_id) is not None:
            raise ValueError(f"Capability '{capability_id}' conflicts with an existing operation.")
        self._capability_owners[capability_id] = record.plugin_id
        self._handlers[capability_id] = capability
        self._definitions[capability_id] = definition
        domain, operation = capability_id.split(".", 1)
        if self.ability_registry is not None:
            self.ability_registry.register_operation(CapabilityOperationMetadata(
                capability=domain, operation=operation,
                input_schema=dict(definition.input_schema), output_schema=definition.output_schema,
                permission=definition.permission_requirement,
                side_effect="none" if definition.read_only else "external_write",
                parallel_safe=definition.read_only, deduplicatable=definition.read_only,
                implementation_id=f"plugin:{record.plugin_id}",
                network_required="network.outbound" in record.manifest.permissions,
                discovery_terms=definition.discovery_terms,
            ))
        self._emit("capability_registered", record, capabilityId=capability_id)

    def _guarded_handler(self, capability_id):
        def execute(inputs):
            owner = self._capability_owners.get(capability_id)
            record = self.plugins.get(owner) if owner else None
            if record is None or record.status != PluginStatus.ENABLED:
                raise RuntimeError("Disabled or unavailable Plugin capability execution blocked.")
            evaluation = self.security_policy.evaluate_capability(
                record.plugin_id, self._definitions[capability_id],
                confirmed=bool(dict(inputs).get("_confirmed") is True),
            )
            if evaluation.decision != PluginPermissionDecision.ALLOW:
                if evaluation.decision == PluginPermissionDecision.ASK:
                    raise PermissionError("Plugin capability requires user confirmation.")
                raise PermissionError(f"Plugin capability denied: {evaluation.decision.value}")
            capability = self._handlers[capability_id]
            self._emit("plugin_execution_started", record, capabilityId=capability_id)
            try:
                result = capability.execute(dict(inputs), getattr(record.instance, "context", None))
            except Exception as error:
                if getattr(error, "recoverable", False):
                    if hasattr(record.instance, "record_provider_failure"):
                        record.instance.record_provider_failure(capability_id, error)
                    self._emit("plugin_execution_failed", record, capabilityId=capability_id,
                               errorType=type(error).__name__, recoverable=True)
                else:
                    self.mark_failed(record.plugin_id, error)
                    self._emit("plugin_execution_failed", self._require(record.plugin_id), capabilityId=capability_id, errorType=type(error).__name__)
                raise RuntimeError(f"Plugin capability failed: {capability_id}") from error
            self._emit("plugin_execution_completed", record, capabilityId=capability_id)
            return result
        return execute

    def _set_status(self, plugin_id, status, error=""):
        with self._lock:
            record = self._require(plugin_id)
            if status == PluginStatus.FAILED:
                self._remove_registrations(record)
            record = replace(record, status=status, error=str(error))
            self.plugins[plugin_id] = record
            self._emit("plugin_failed" if status == PluginStatus.FAILED else "plugin_incompatible", record, errorType=type(error).__name__ if error else "")
            return record

    def _remove_registrations(self, record):
        capability_ids = set(record.capability_ids)
        capability_ids.update(
            capability_id for capability_id, owner in self._capability_owners.items()
            if owner == record.plugin_id
        )
        for capability_id in tuple(capability_ids):
            self._handlers.pop(capability_id, None)
            self._definitions.pop(capability_id, None)
            self._capability_owners.pop(capability_id, None)
            if self.ability_registry is not None:
                self.ability_registry.unregister_operation(capability_id)
            self._emit("capability_unregistered", record, capabilityId=capability_id)
        for provider_id, owner in tuple(self._providers.items()):
            if owner == record.plugin_id:
                self._providers.pop(provider_id, None)

    def _require(self, plugin_id):
        record = self.plugins.get(plugin_id)
        if record is None:
            raise KeyError(plugin_id)
        return record

    @staticmethod
    def _persist_enabled(record, enabled):
        metadata = Path(record.directory) / ".jarvis-installation.json" if record.directory else None
        if not metadata or not metadata.is_file():
            return
        try:
            value = json.loads(metadata.read_text(encoding="utf-8"))
            value["enabled"] = bool(enabled)
            candidate = metadata.with_suffix(".tmp")
            candidate.write_text(json.dumps(value, indent=2), encoding="utf-8")
            candidate.replace(metadata)
        except (OSError, ValueError):
            # Lifecycle remains authoritative in memory; Doctor reports damaged
            # installation metadata without crashing the Runtime.
            return

    def _emit(self, event_type, record, **payload):
        body = {"pluginId": record.plugin_id, "status": record.status.value, **payload}
        trace_event(f"runtime.plugin.{event_type}", **body)
        if self.event_bus is not None:
            self.event_bus.publish(BaseEvent(event_type, "Plugin", record.plugin_id, payload=body))
