"""Local Plugin discovery and isolated module loading."""

from __future__ import annotations

import json
import logging
import re
import types
import uuid
from pathlib import Path

from jarvis.plugins.builtin.echo import EchoPlugin
from jarvis.plugins.manifest import ManifestValidationError, PluginManifest
from jarvis.plugins.registry import PluginRegistry, PluginStatus
from jarvis.plugins.security import (
    PermissionScope, PluginPermissionState, PluginSecurityPolicy,
    PluginTrustLevel, normalize_scope,
)
from jarvis.plugins.sdk import (
    DeniedFacade, PluginContext, PluginFilesystem, ReadOnlySettings,
    SecretFacade, ScopedSecrets,
)


class PluginLoader:
    SUPPORTED_API_VERSIONS = frozenset({"1"})

    def __init__(
        self,
        plugin_directories=(),
        *,
        registry=None,
        ability_registry=None,
        event_bus=None,
        artifacts=None,
        http=None,
        settings=None,
        secrets=None,
        diagnostics_collector=None,
        security_policy=None,
        plugin_data_directory="data/plugins",
        include_builtins=True,
    ):
        self.plugin_directories = tuple(Path(item) for item in plugin_directories)
        inherited_policy = getattr(registry, "security_policy", None)
        self._legacy_compatibility_policy = security_policy is None and (
            inherited_policy is None or not getattr(registry, "security_policy_explicit", False)
        )
        self.security_policy = security_policy or inherited_policy or PluginSecurityPolicy(event_bus=event_bus)
        self.registry = registry or PluginRegistry(ability_registry=ability_registry, event_bus=event_bus,
                                                   security_policy=self.security_policy)
        if self._legacy_compatibility_policy:
            self.registry.security_policy_explicit = False
        self.event_bus = event_bus
        self.artifacts = artifacts
        self.http = http
        self.settings = ReadOnlySettings(settings)
        self.secrets = secrets if hasattr(secrets, "get") else SecretFacade(secrets)
        self.diagnostics_collector = diagnostics_collector
        self.plugin_data_directory = Path(plugin_data_directory)
        self.include_builtins = bool(include_builtins)
        self.logger = logging.getLogger("jarvis.plugins")

    def discover(self):
        records = []
        for root in self.plugin_directories:
            if not root.is_dir():
                continue
            for directory in sorted(item for item in root.iterdir() if item.is_dir() and not item.name.startswith(".")):
                manifest_path = directory / "manifest.json"
                if not manifest_path.is_file():
                    continue
                try:
                    raw = manifest_path.read_text(encoding="utf-8")
                    if re.search(r'"(?:api[_-]?key|token|secret|password)"\s*:', raw, re.IGNORECASE):
                        raise ManifestValidationError("Secrets are forbidden in Plugin Manifest.")
                    manifest = PluginManifest.load(manifest_path)
                    record = self.registry.discover(manifest, directory)
                    self.registry._emit("plugin_manifest_validated", record)
                except Exception as error:
                    plugin_id = f"invalid.{re.sub(r'[^a-z0-9]+', '-', directory.name.lower()).strip('-') or 'plugin'}"
                    try:
                        record = self.registry.record_failure(plugin_id, directory, error)
                    except ValueError:
                        continue
                records.append(record)
        return records

    def load_discovered(self, *, enable=True):
        for record in tuple(self.registry.records()):
            if record.status != PluginStatus.DISCOVERED:
                continue
            manifest = record.manifest
            if manifest.api_version not in self.SUPPORTED_API_VERSIONS:
                self.registry.mark_incompatible(record.plugin_id, f"Unsupported Plugin API version: {manifest.api_version}")
                continue
            try:
                entry = manifest.resolve_entry_point(record.directory)
                module_name = "jarvis_external_plugin_" + re.sub(r"[^a-zA-Z0-9_]", "_", manifest.id) + "_" + uuid.uuid4().hex
                # Compile the exact candidate source. Timestamp-based pyc reuse can
                # otherwise load the previous version during a fast atomic update.
                module = types.ModuleType(module_name)
                module.__file__ = str(entry)
                exec(compile(entry.read_text(encoding="utf-8"), str(entry), "exec"), module.__dict__)
                if hasattr(module, "create_plugin"):
                    instance = module.create_plugin()
                elif hasattr(module, "Plugin"):
                    instance = module.Plugin()
                else:
                    raise ImportError("Plugin entry point must expose create_plugin() or Plugin.")
                # Compatibility for pre-Sprint-5 embedders and smoke harnesses.
                # Production Runtime always supplies its persistent policy.
                if self._legacy_compatibility_policy:
                    self.security_policy.set_trust(manifest.id, PluginTrustLevel.LOCAL_TRUSTED)
                    for requested_scope in manifest.permissions:
                        self.security_policy.grant(manifest.id, normalize_scope(requested_scope),
                                                   PluginPermissionState.GRANTED)
                declared = manifest.permissions
                allowed = lambda scope: self.security_policy.can_access(manifest.id, scope, declared=declared)
                scoped_secrets = (self.secrets.scoped(manifest.id) if hasattr(self.secrets, "scoped")
                                  else ScopedSecrets(self.secrets, manifest.id))
                data_root = self.plugin_data_directory / manifest.id
                context = PluginContext(
                    manifest.id, self.logger, self.event_bus,
                    self.artifacts if allowed(PermissionScope.ARTIFACTS_READ) else DeniedFacade(manifest.id, "artifact"),
                    self.http if allowed(PermissionScope.NETWORK_OUTBOUND) else DeniedFacade(manifest.id, "network"),
                    self.settings if allowed(PermissionScope.SETTINGS_READ) else DeniedFacade(manifest.id, "settings"),
                    scoped_secrets if allowed(PermissionScope.SECRETS_READ) else DeniedFacade(manifest.id, "secret"),
                    PluginFilesystem(manifest.id, data_root,
                                     readable=allowed(PermissionScope.FILESYSTEM_READ),
                                     writable=allowed(PermissionScope.FILESYSTEM_WRITE)),
                )
                desired_enable = enable
                installation_file = Path(record.directory) / ".jarvis-installation.json"
                if installation_file.is_file():
                    desired_enable = bool(json.loads(installation_file.read_text(encoding="utf-8")).get("enabled", enable))
                instance.initialize(context)
                self.registry.load(manifest.id, instance, disabled=not desired_enable)
                if desired_enable:
                    self.registry.enable(manifest.id)
            except Exception as error:
                if self.registry.get_status(record.plugin_id) != PluginStatus.BLOCKED:
                    self.registry.mark_failed(record.plugin_id, error)
        return self.registry

    def load_builtin_plugins(self):
        return [EchoPlugin()]

    def load(self):
        if self.include_builtins:
            for plugin in self.load_builtin_plugins():
                try:
                    self.registry.register(plugin)
                    self.log_event("plugin.loaded")
                    self.log_event("plugin.enabled" if plugin.metadata.enabled else "plugin.disabled")
                except Exception:
                    self.log_event("plugin.failed")
        self.discover()
        self.load_discovered()
        return self.registry

    def register_plugin_tools(self, plugin_registry, tool_registry):
        for record in plugin_registry.list_enabled():
            plugin = getattr(record, "instance", record)
            if not hasattr(plugin, "get_tools"):
                continue
            for tool in plugin.get_tools():
                tool_registry.register(tool)
                self.log_event("plugin.tool.registered")

    def log_event(self, message):
        if self.diagnostics_collector is not None:
            self.diagnostics_collector.log_event(message)
