"""Minimal public Plugin API v1 facades."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
import json
import os
import urllib.error
import urllib.request

from jarvis.debug_trace import trace_event


class PluginAccessDenied(PermissionError):
    pass


class DeniedFacade:
    def __init__(self, plugin_id, resource):
        self.plugin_id = str(plugin_id)
        self.resource = str(resource)

    def __getattr__(self, name):
        def denied(*args, **kwargs):
            trace_event(f"runtime.plugin.plugin_{self.resource}_access_denied", pluginId=self.plugin_id)
            raise PluginAccessDenied(f"Plugin permission denied: {self.resource}")
        return denied

    def get(self, *args, **kwargs):
        return self.__getattr__("get")(*args, **kwargs)


class PluginFilesystem:
    """Filesystem facade confined to one Plugin data directory."""

    def __init__(self, plugin_id, root, *, readable=False, writable=False):
        self.plugin_id = str(plugin_id)
        self.root = Path(root).resolve()
        self.readable = bool(readable)
        self.writable = bool(writable)

    def _path(self, value):
        target = (self.root / str(value)).resolve()
        try:
            target.relative_to(self.root)
        except ValueError as error:
            trace_event("runtime.plugin.plugin_filesystem_access_denied", pluginId=self.plugin_id)
            raise PluginAccessDenied("Plugin filesystem path escapes its data directory.") from error
        return target

    def read_text(self, path, encoding="utf-8"):
        if not self.readable:
            raise PluginAccessDenied("Plugin filesystem read permission denied.")
        return self._path(path).read_text(encoding=encoding)

    def write_text(self, path, value, encoding="utf-8"):
        if not self.writable:
            raise PluginAccessDenied("Plugin filesystem write permission denied.")
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(value), encoding=encoding)
        return target


class SecretFacade:
    def __init__(self, values=None):
        self.__values = dict(values or {})

    def get(self, plugin_id, key, default=None):
        return self.__values.get(str(plugin_id), {}).get(str(key), default)

    def scoped(self, plugin_id):
        return ScopedSecrets(self, plugin_id)


class HttpFacade:
    """Small provider-neutral JSON transport exposed through the SDK boundary."""

    def request_json(self, method, url, *, headers=None, payload=None, timeout=30.0):
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            str(url), data=body,
            headers={**dict(headers or {}), **({"Content-Type": "application/json"} if body else {})},
            method=str(method).upper(),
        )
        with urllib.request.urlopen(request, timeout=float(timeout)) as response:
            raw = response.read().decode("utf-8")
            return int(response.status), (json.loads(raw) if raw else {})


def read_plugin_env(key, default="", env_path=".env"):
    """Read a Plugin setting from process env, then a local dotenv file."""
    value = os.environ.get(str(key), "")
    if value != "":
        return value
    path = Path(env_path)
    if not path.is_file():
        return default
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, candidate = stripped.split("=", 1)
        if name.strip() == str(key):
            candidate = candidate.strip()
            if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in {'"', "'"}:
                candidate = candidate[1:-1]
            return candidate
    return default


class ScopedSecrets:
    def __init__(self, source, plugin_id):
        self.__source = source
        self.__plugin_id = str(plugin_id)

    def get(self, plugin_id, key=None, default=None):
        if key is None:
            key = plugin_id
            plugin_id = self.__plugin_id
        if str(plugin_id) != self.__plugin_id:
            raise PermissionError("Plugin cannot access another Plugin's secrets.")
        return self.__source.get(self.__plugin_id, key, default)


@dataclass(frozen=True)
class PluginContext:
    plugin_id: str
    logger: object
    events: object = None
    artifacts: object = None
    http: object = None
    settings: object = None
    secrets: object = None
    filesystem: object = None

    def __post_init__(self):
        if self.secrets is None:
            object.__setattr__(self, "secrets", SecretFacade().scoped(self.plugin_id))


class JarvisPlugin:
    def initialize(self, context):
        self.context = context

    def get_capabilities(self):
        return ()

    def shutdown(self):
        return None


class PluginCapability:
    id = ""

    def execute(self, input_data, context):
        raise NotImplementedError


class PluginProviderFailure(RuntimeError):
    """Recoverable external-provider failure that must not kill the Plugin."""

    recoverable = True


class ReadOnlySettings:
    def __init__(self, values=None):
        self.values = MappingProxyType(dict(values or {}))

    def get(self, key, default=None):
        if key in self.values:
            return self.values.get(key, default)
        current = self.values
        for part in str(key).split("."):
            if not hasattr(current, "get") or part not in current:
                return default
            current = current.get(part)
        return current
