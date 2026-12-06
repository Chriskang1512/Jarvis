import ctypes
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
