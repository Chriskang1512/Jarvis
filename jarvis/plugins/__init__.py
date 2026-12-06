"""Plugin system for local Jarvis capabilities."""

from jarvis.plugins.base import Plugin
from jarvis.plugins.loader import PluginLoader
from jarvis.plugins.manifest import (
    ManifestValidationError,
    PluginCapabilityDefinition,
    PluginManifest,
)
from jarvis.plugins.metadata import PluginMetadata
from jarvis.plugins.registry import PluginRecord, PluginRegistry, PluginStatus
from jarvis.plugins.packaging import (
    CapabilityConflict, DependencyFinding, DependencyInspector, DependencyStatus,
    PackageInspection, PluginInstallation, PluginInstaller, PluginPackageError,
)
from jarvis.plugins.developer import PluginDoctor, PluginHealth, PluginHealthReport, PluginTestHarness
from jarvis.plugins.sdk import (
    DeniedFacade, PluginAccessDenied, PluginFilesystem,
    JarvisPlugin,
    PluginCapability,
    PluginContext,
    PluginProviderFailure,
    ReadOnlySettings,
    SecretFacade,
    ScopedSecrets,
)
from jarvis.plugins.security import (
    CapabilityRisk, PermissionScope, PluginPermissionDecision,
    PluginPermissionEvaluation, PluginPermissionState, PluginSecurityPolicy,
    PluginTrustLevel, production_plugin_security_policy,
)

__all__ = [
    "CapabilityConflict", "DependencyFinding", "DependencyInspector", "DependencyStatus",
    "JarvisPlugin", "ManifestValidationError", "Plugin", "PluginCapability",
    "PackageInspection", "PluginDoctor", "PluginHealth", "PluginHealthReport",
    "PluginInstallation", "PluginInstaller", "PluginPackageError", "PluginTestHarness",
    "PluginCapabilityDefinition", "PluginContext", "PluginLoader",
    "PluginManifest", "PluginMetadata", "PluginRecord", "PluginRegistry",
    "PluginStatus", "ReadOnlySettings", "SecretFacade", "ScopedSecrets",
    "PluginProviderFailure",
    "CapabilityRisk", "DeniedFacade", "PermissionScope", "PluginAccessDenied",
    "PluginFilesystem", "PluginPermissionDecision", "PluginPermissionEvaluation",
    "PluginPermissionState", "PluginSecurityPolicy", "PluginTrustLevel",
    "production_plugin_security_policy",
]
