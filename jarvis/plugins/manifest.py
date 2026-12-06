"""Typed and fail-closed Plugin Manifest contract."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from jarvis.plugins.security import normalize_scope


PLUGIN_ID = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)+$")
VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


class ManifestValidationError(ValueError):
    pass


@dataclass(frozen=True)
class PluginCapabilityDefinition:
    id: str
    name: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Any = field(default_factory=dict)
    risk_level: str = "read"
    permission_requirement: str = "safe"
    read_only: bool = True
    destructive: bool = False
    provider: str = ""
    plugin_id: str = ""
    discovery_terms: tuple[str, ...] = ()

    def __post_init__(self):
        if "." not in self.id:
            raise ManifestValidationError("Capability id must be domain.operation.")
        permission = str(self.permission_requirement).lower()
        if permission not in {"safe", "confirm_required", "restricted"}:
            raise ManifestValidationError("Unsupported capability permission requirement.")
        if (self.destructive or not self.read_only) and permission == "safe":
            raise ManifestValidationError("Write capability cannot declare safe permission.")
        object.__setattr__(self, "input_schema", MappingProxyType(dict(self.input_schema)))
        object.__setattr__(self, "discovery_terms", tuple(self.discovery_terms))

    def to_dict(self):
        return {
            "id": self.id, "name": self.name, "inputSchema": dict(self.input_schema),
            "outputSchema": self.output_schema, "riskLevel": self.risk_level,
            "permissionRequirement": self.permission_requirement,
            "readOnly": self.read_only, "destructive": self.destructive,
            "provider": self.provider, "pluginId": self.plugin_id,
            "discoveryTerms": list(self.discovery_terms),
        }

    @classmethod
    def from_value(cls, value, plugin_id=""):
        if isinstance(value, str):
            return cls(id=value, name=value, plugin_id=plugin_id)
        data = dict(value)
        capability_id = str(data.pop("id", ""))
        return cls(
            id=capability_id,
            name=str(data.pop("name", capability_id)),
            input_schema=dict(data.pop("inputSchema", {})),
            output_schema=data.pop("outputSchema", {}),
            risk_level=str(data.pop("riskLevel", "read")),
            permission_requirement=str(data.pop("permissionRequirement", "safe")),
            read_only=bool(data.pop("readOnly", True)),
            destructive=bool(data.pop("destructive", False)),
            provider=str(data.pop("provider", "")),
            plugin_id=plugin_id,
            discovery_terms=tuple(str(item) for item in data.pop("discoveryTerms", ())),
        )


@dataclass(frozen=True)
class PluginManifest:
    id: str
    name: str
    version: str
    api_version: str
    entry_point: str
    capabilities: tuple[PluginCapabilityDefinition, ...]
    permissions: tuple[str, ...] = ()
    providers: tuple[str, ...] = ()
    description: str = ""
    author: str = ""
    requirements: tuple[str, ...] = ()

    def __post_init__(self):
        missing = [name for name in ("id", "name", "version", "api_version", "entry_point") if not getattr(self, name)]
        if missing:
            raise ManifestValidationError("Missing manifest fields: " + ", ".join(missing))
        if not PLUGIN_ID.fullmatch(self.id):
            raise ManifestValidationError("Invalid plugin id.")
        if not VERSION.fullmatch(self.version):
            raise ManifestValidationError("Plugin version must be semantic versioning.")
        entry = Path(self.entry_point)
        if entry.is_absolute() or ".." in entry.parts or entry.suffix != ".py":
            raise ManifestValidationError("Entry point must be a relative Python file inside the plugin directory.")
        object.__setattr__(self, "capabilities", tuple(self.capabilities))
        try:
            object.__setattr__(self, "permissions", tuple(normalize_scope(item).value for item in self.permissions))
        except ValueError as error:
            raise ManifestValidationError(f"Unsupported Plugin permission scope: {error}") from error
        object.__setattr__(self, "providers", tuple(self.providers))
        object.__setattr__(self, "requirements", tuple(self.requirements))
        ids = [item.id for item in self.capabilities]
        if len(ids) != len(set(ids)):
            raise ManifestValidationError("Duplicate capability id in manifest.")

    @classmethod
    def from_dict(cls, value):
        data = dict(value or {})
        required = ("id", "name", "version", "apiVersion", "entryPoint", "capabilities", "permissions", "providers")
        missing = [key for key in required if key not in data]
        if missing:
            raise ManifestValidationError("Missing manifest fields: " + ", ".join(missing))
        plugin_id = str(data["id"])
        return cls(
            id=plugin_id, name=str(data["name"]), version=str(data["version"]),
            api_version=str(data["apiVersion"]), entry_point=str(data["entryPoint"]),
            capabilities=tuple(PluginCapabilityDefinition.from_value(item, plugin_id) for item in data["capabilities"]),
            permissions=tuple(str(item) for item in data["permissions"]),
            providers=tuple(str(item) for item in data["providers"]),
            description=str(data.get("description", "")), author=str(data.get("author", "")),
            requirements=tuple(str(item) for item in data.get("requirements", ())),
        )

    @classmethod
    def load(cls, path):
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def resolve_entry_point(self, plugin_directory):
        root = Path(plugin_directory).resolve()
        target = (root / self.entry_point).resolve()
        try:
            target.relative_to(root)
        except ValueError as error:
            raise ManifestValidationError("Entry point escapes plugin directory.") from error
        if not target.is_file():
            raise ManifestValidationError("Entry point does not exist.")
        return target

    def to_dict(self):
        return {
            "id": self.id, "name": self.name, "version": self.version,
            "apiVersion": self.api_version, "entryPoint": self.entry_point,
            "capabilities": [item.to_dict() for item in self.capabilities],
            "permissions": list(self.permissions), "providers": list(self.providers),
            "description": self.description, "author": self.author,
            "requirements": list(self.requirements),
        }
