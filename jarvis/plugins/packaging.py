"""Transactional local Plugin packaging and installation contracts."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import shutil
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from jarvis.plugins.loader import PluginLoader
from jarvis.plugins.manifest import PluginManifest
from jarvis.plugins.registry import PluginStatus


class DependencyStatus(str, Enum):
    SATISFIED = "SATISFIED"
    MISSING = "MISSING"
    CONFLICT = "CONFLICT"
    UNSUPPORTED = "UNSUPPORTED"


@dataclass(frozen=True)
class DependencyFinding:
    requirement: str
    status: DependencyStatus
    detail: str = ""


@dataclass(frozen=True)
class PluginInstallation:
    plugin_id: str
    version: str
    installed_at: str
    updated_at: str
    source: str
    package_hash: str
    enabled: bool
    last_known_good_version: str

    def to_dict(self):
        value = asdict(self)
        return {"pluginId": value.pop("plugin_id"), "installedAt": value.pop("installed_at"),
                "updatedAt": value.pop("updated_at"), "packageHash": value.pop("package_hash"),
                "lastKnownGoodVersion": value.pop("last_known_good_version"), **value}


@dataclass(frozen=True)
class PackageInspection:
    manifest: PluginManifest
    package_hash: str
    dependencies: tuple[DependencyFinding, ...]
    valid: bool
    errors: tuple[str, ...] = ()


class PluginPackageError(RuntimeError):
    pass


class CapabilityConflict(PluginPackageError):
    pass


class DependencyInspector:
    """Read-only dependency inspection. It never invokes pip."""

    def inspect(self, package_directory, manifest=None):
        root = Path(package_directory)
        requirements = list((manifest.requirements if manifest else ()))
        requirements_file = root / "requirements.txt"
        if requirements_file.is_file():
            requirements.extend(line.strip() for line in requirements_file.read_text(encoding="utf-8").splitlines()
                                if line.strip() and not line.lstrip().startswith("#"))
        findings = []
        for requirement in dict.fromkeys(requirements):
            if requirement.startswith(("-", ".", "/")) or "://" in requirement:
                findings.append(DependencyFinding(requirement, DependencyStatus.UNSUPPORTED, "Only installed distributions are inspected."))
                continue
            name = requirement.split(";", 1)[0].split("[", 1)[0]
            for marker in ("==", ">=", "<=", "~=", "!=", ">", "<"):
                name = name.split(marker, 1)[0]
            try:
                installed = importlib.metadata.version(name.strip())
                exact = requirement.split("==", 1)[1].split(";", 1)[0].strip() if "==" in requirement else ""
                if exact and installed != exact:
                    findings.append(DependencyFinding(requirement, DependencyStatus.CONFLICT,
                                                      f"Installed version is {installed}."))
                else:
                    findings.append(DependencyFinding(requirement, DependencyStatus.SATISFIED))
            except importlib.metadata.PackageNotFoundError:
                findings.append(DependencyFinding(requirement, DependencyStatus.MISSING, "Dependency is not installed."))
        return tuple(findings)


class PluginInstaller:
    METADATA_FILE = ".jarvis-installation.json"

    def __init__(self, installed_directory, *, registry=None, ability_registry=None, event_bus=None):
        self.installed_directory = Path(installed_directory)
        self.registry = registry
        self.ability_registry = ability_registry
        self.event_bus = event_bus
        self.dependencies = DependencyInspector()

    def inspect(self, package_directory):
        root = Path(package_directory).resolve()
        errors = []
        try:
            self._validate_tree(root)
            manifest = PluginManifest.load(root / "manifest.json")
            manifest.resolve_entry_point(root)
        except Exception as error:
            raise PluginPackageError(str(error)) from error
        dependencies = self.dependencies.inspect(root, manifest)
        errors.extend(f"Dependency {item.requirement}: {item.status.value}" for item in dependencies
                      if item.status != DependencyStatus.SATISFIED)
        if manifest.api_version not in PluginLoader.SUPPORTED_API_VERSIONS:
            errors.append(f"Unsupported Plugin API version: {manifest.api_version}")
        conflicts = self._conflicts(manifest)
        errors.extend(conflicts)
        return PackageInspection(manifest, self._hash(root), dependencies, not errors, tuple(errors))

    validate = inspect

    def install(self, package_directory, *, enable=True):
        source = Path(package_directory).resolve()
        inspection = self.inspect(source)
        if not inspection.valid:
            raise PluginPackageError("; ".join(inspection.errors))
        target = self.installed_directory / inspection.manifest.id
        if target.exists():
            raise PluginPackageError(f"Plugin '{inspection.manifest.id}' is already installed.")
        self.installed_directory.mkdir(parents=True, exist_ok=True)
        staging = self.installed_directory / f".plugin-stage-{uuid.uuid4().hex}"
        staging.mkdir()
        try:
            self._copy_package(source, staging)
            self._smoke(staging, enable=enable)
            now = datetime.now(timezone.utc).isoformat()
            installation = PluginInstallation(inspection.manifest.id, inspection.manifest.version, now, now,
                                              str(source), inspection.package_hash, enable, inspection.manifest.version)
            self._write_metadata(staging, installation)
            staging.replace(target)
            self._register_committed(target, enable)
            return installation
        except Exception:
            if self.registry and self.registry.get_status(inspection.manifest.id) is not None:
                self.registry.unregister(inspection.manifest.id)
            if target.exists():
                shutil.rmtree(target)
            if staging.exists():
                shutil.rmtree(staging)
            raise

    def update(self, package_directory, *, enable=None):
        inspection = self.inspect(package_directory)
        target = self.installed_directory / inspection.manifest.id
        if not target.is_dir():
            raise PluginPackageError("Plugin is not installed.")
        current = self._read_metadata(target)
        current_manifest = PluginManifest.load(target / "manifest.json")
        added_permissions = sorted(set(inspection.manifest.permissions) - set(current_manifest.permissions))
        if added_permissions:
            if self.event_bus is not None:
                from jarvis.core.events.event import BaseEvent
                self.event_bus.publish(BaseEvent(
                    "plugin_permission_scope_added", "Plugin", inspection.manifest.id,
                    payload={"pluginId": inspection.manifest.id, "added": added_permissions},
                ))
            raise PluginPackageError(
                "Plugin update requires permission re-approval; added: " + ", ".join(added_permissions)
            )
        desired_enabled = current.enabled if enable is None else bool(enable)
        staging = self.installed_directory / f".plugin-update-{uuid.uuid4().hex}"
        staging.mkdir()
        backup = self.installed_directory / f".{inspection.manifest.id}.rollback"
        try:
            if not inspection.valid:
                raise PluginPackageError("; ".join(inspection.errors))
            self._copy_package(Path(package_directory).resolve(), staging)
            self._smoke(staging, enable=desired_enabled)
            now = datetime.now(timezone.utc).isoformat()
            updated = PluginInstallation(inspection.manifest.id, inspection.manifest.version, current.installed_at,
                                         now, str(Path(package_directory).resolve()), inspection.package_hash,
                                         desired_enabled, inspection.manifest.version)
            self._write_metadata(staging, updated)
            if self.registry and self.registry.get_status(inspection.manifest.id) is not None:
                self.registry.unregister(inspection.manifest.id)
            target.replace(backup)
            try:
                staging.replace(target)
                self._register_committed(target, desired_enabled)
            except Exception:
                if target.exists():
                    shutil.rmtree(target)
                backup.replace(target)
                self._register_committed(target, current.enabled)
                raise
            shutil.rmtree(backup)
            return updated
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def uninstall(self, plugin_id):
        target = self.installed_directory / str(plugin_id)
        if not target.is_dir():
            raise PluginPackageError("Plugin is not installed.")
        if self.registry and self.registry.get_status(plugin_id) is not None:
            self.registry.unregister(plugin_id)
            self.registry.security_policy.remove(plugin_id)
        shutil.rmtree(target)
        return True

    def _smoke(self, directory, *, enable):
        smoke_root = self.installed_directory / f".plugin-smoke-{uuid.uuid4().hex}"
        smoke_root.mkdir(parents=True)
        try:
            candidate = smoke_root / "candidate"
            shutil.copytree(directory, candidate)
            loader = PluginLoader((smoke_root,), ability_registry=None, include_builtins=False)
            loader.discover()
            records = loader.registry.records()
            if len(records) != 1:
                raise PluginPackageError("Package smoke discovery failed.")
            loader.load_discovered(enable=enable)
            record = loader.registry.get_plugin(records[0].plugin_id)
            allowed = {PluginStatus.ENABLED} if enable else {PluginStatus.DISABLED}
            if record.status not in allowed:
                raise PluginPackageError(record.error or "Package smoke load failed.")
            if record.status == PluginStatus.ENABLED:
                loader.registry.disable(record.plugin_id)
        finally:
            shutil.rmtree(smoke_root)

    def _register_committed(self, target, enable):
        if self.registry is None:
            return
        loader = PluginLoader((self.installed_directory,), registry=self.registry,
                              ability_registry=self.ability_registry, event_bus=self.event_bus, include_builtins=False)
        loader.discover()
        loader.load_discovered(enable=enable)
        record = self.registry.get_plugin(PluginManifest.load(target / "manifest.json").id)
        if record.status in {PluginStatus.FAILED, PluginStatus.INCOMPATIBLE}:
            raise PluginPackageError(record.error or "Committed Plugin registration failed.")

    def _conflicts(self, manifest):
        errors = []
        for capability in manifest.capabilities:
            owner = self.registry.find_capability(capability.id) if self.registry else None
            owned_by_candidate = owner is not None and owner.plugin_id == manifest.id
            if owner and not owned_by_candidate:
                errors.append(f"Capability conflict: {capability.id}")
            if self.ability_registry and self.ability_registry.get_operation(capability.id) is not None and not owned_by_candidate:
                errors.append(f"Capability conflict: {capability.id}")
        return errors

    @staticmethod
    def _copy_package(source, target):
        for item in source.iterdir():
            if item.name == PluginInstaller.METADATA_FILE:
                continue
            destination = target / item.name
            shutil.copytree(item, destination) if item.is_dir() else shutil.copy2(item, destination)

    @staticmethod
    def _validate_tree(root):
        if not root.is_dir():
            raise PluginPackageError("Plugin package directory does not exist.")
        for path in root.rglob("*"):
            if path.is_symlink():
                raise PluginPackageError("Symbolic links are not allowed in Plugin packages.")
            try:
                path.resolve().relative_to(root)
            except ValueError as error:
                raise PluginPackageError("Plugin package path escapes its root.") from error

    @staticmethod
    def _hash(root):
        digest = hashlib.sha256()
        for path in sorted(item for item in Path(root).rglob("*") if item.is_file() and item.name != PluginInstaller.METADATA_FILE):
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
        return digest.hexdigest()

    @staticmethod
    def _write_metadata(directory, installation):
        (Path(directory) / PluginInstaller.METADATA_FILE).write_text(json.dumps(installation.to_dict(), indent=2), encoding="utf-8")

    @staticmethod
    def _read_metadata(directory):
        data = json.loads((Path(directory) / PluginInstaller.METADATA_FILE).read_text(encoding="utf-8"))
        return PluginInstallation(data["pluginId"], data["version"], data["installedAt"], data["updatedAt"],
                                  data["source"], data["packageHash"], data["enabled"], data["lastKnownGoodVersion"])
