import ctypes
from pathlib import Path
import platform
import shutil

from jarvis.plugins.sdk import JarvisPlugin, PluginCapability


class SystemInfoCapability(PluginCapability):
    id = "system.info"

    def execute(self, input_data, context):
        return {"system": platform.system(), "release": platform.release(), "machine": platform.machine()}


class DiskReadCapability(PluginCapability):
    id = "system.disk.read"

    def execute(self, input_data, context):
        usage = shutil.disk_usage(str(input_data.get("path") or "."))
        return {"total": usage.total, "used": usage.used, "free": usage.free}


class MemoryReadCapability(PluginCapability):
    id = "system.memory.read"

    def execute(self, input_data, context):
        system = platform.system()
        if system == "Linux":
            return self._read_linux()
        if system == "Windows":
            return self._read_windows()
        raise OSError(f"Physical memory status is not supported on {system}")

    @staticmethod
    def _read_linux():
        values = {}
        try:
            for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
                key, _, raw = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    amount, unit = raw.split()
                    if unit != "kB" or key in values:
                        raise ValueError
                    values[key] = int(amount) * 1024
            total = values["MemTotal"]
            available = values["MemAvailable"]
            if not 0 <= available <= total or total == 0:
                raise ValueError
        except (KeyError, UnicodeError, ValueError) as exc:
            raise OSError("Invalid physical memory counters in /proc/meminfo") from exc
        return {
            "total": total,
            "available": available,
            "usedPercent": (total - available) * 100 // total,
        }

    @staticmethod
    def _read_windows():
        class Status(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                ("totalPhysical", ctypes.c_ulonglong), ("availablePhysical", ctypes.c_ulonglong),
                ("totalPageFile", ctypes.c_ulonglong), ("availablePageFile", ctypes.c_ulonglong),
                ("totalVirtual", ctypes.c_ulonglong), ("availableVirtual", ctypes.c_ulonglong),
                ("availableExtendedVirtual", ctypes.c_ulonglong),
            ]
        status = Status()
        status.length = ctypes.sizeof(Status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("GlobalMemoryStatusEx failed")
        return {"total": status.totalPhysical, "available": status.availablePhysical, "usedPercent": status.load}


class Plugin(JarvisPlugin):
    def get_capabilities(self):
        return (SystemInfoCapability(), DiskReadCapability(), MemoryReadCapability())
