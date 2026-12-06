"""Plugin developer validation, health, and isolated test harness."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from jarvis.plugins.loader import PluginLoader
from jarvis.plugins.packaging import PluginInstaller
from jarvis.plugins.registry import PluginStatus


class PluginHealth(str, Enum):
    HEALTHY = "HEALTHY"
    WARNING = "WARNING"
    FAILED = "FAILED"


@dataclass(frozen=True)
class PluginHealthReport:
    status: PluginHealth
    checks: dict
    messages: tuple[str, ...] = ()


class PluginDoctor:
    def check(self, package_directory, *, registry=None):
        installer = PluginInstaller(Path(package_directory).parent, registry=registry)
        try:
            inspection = installer.inspect(package_directory)
        except Exception as error:
            return PluginHealthReport(PluginHealth.FAILED, {"manifest": False}, (str(error),))
        checks = {"manifest": True, "apiVersion": inspection.manifest.api_version in PluginLoader.SUPPORTED_API_VERSIONS,
                  "entryPoint": True, "dependencies": all(x.status.value == "SATISFIED" for x in inspection.dependencies),
                  "capabilities": not any("Capability conflict" in item for item in inspection.errors)}
        return PluginHealthReport(PluginHealth.HEALTHY if all(checks.values()) else PluginHealth.WARNING,
                                  checks, inspection.errors)


class PluginTestHarness:
    def __init__(self, package_directory):
        self.package_directory = Path(package_directory)
        self.loader = PluginLoader((self.package_directory.parent,), include_builtins=False)
        self.registry = None

    def load(self):
        self.loader.discover()
        self.loader.load_discovered(enable=True)
        self.registry = self.loader.registry
        manifest_id = __import__("jarvis.plugins.manifest", fromlist=["PluginManifest"]).PluginManifest.load(
            self.package_directory / "manifest.json").id
        record = self.registry.get_plugin(manifest_id)
        if record.status != PluginStatus.ENABLED:
            raise RuntimeError(record.error)
        return record

    def execute(self, capability_id, input_data=None):
        return self.registry.execution_handlers()[capability_id](input_data or {})

    def shutdown(self):
        for record in tuple(self.registry.records() if self.registry else ()):
            if record.status == PluginStatus.ENABLED:
                self.registry.disable(record.plugin_id)
