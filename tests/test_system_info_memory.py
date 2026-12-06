import unittest
from unittest.mock import patch

from plugins.installed.system_info import plugin


class TestSystemInfoMemory(unittest.TestCase):
    def test_linux_returns_physical_bytes_and_used_percent(self):
        meminfo = "MemTotal:  8000 kB\nMemFree: 800 kB\nMemAvailable: 2000 kB\n"
        with patch.object(plugin.platform, "system", return_value="Linux"), patch.object(
            plugin.Path, "read_text", return_value=meminfo
        ) as read:
            result = plugin.MemoryReadCapability().execute({}, None)
        read.assert_called_once_with(encoding="ascii")
        self.assertEqual(
            result, {"total": 8192000, "available": 2048000, "usedPercent": 75}
        )

    def test_invalid_linux_counters_raise_instead_of_reporting_success(self):
        for meminfo in (
            "MemTotal: 8000 kB\n",
            "MemTotal: 8000 B\nMemAvailable: 2000 kB\n",
            "MemTotal: 8000 kB\nMemAvailable: 9000 kB\n",
            "MemTotal: 0 kB\nMemAvailable: 0 kB\n",
        ):
            with self.subTest(meminfo=meminfo), patch.object(
                plugin.Path, "read_text", return_value=meminfo
            ):
                with self.assertRaisesRegex(OSError, "Invalid physical memory counters"):
                    plugin.MemoryReadCapability._read_linux()

    def test_windows_preserves_native_reader(self):
        expected = {"total": 100, "available": 30, "usedPercent": 70}
        with patch.object(plugin.platform, "system", return_value="Windows"), patch.object(
            plugin.MemoryReadCapability, "_read_windows", return_value=expected
        ) as read:
            self.assertEqual(plugin.MemoryReadCapability().execute({}, None), expected)
        read.assert_called_once_with()

    def test_unknown_system_is_explicitly_unsupported(self):
        with patch.object(plugin.platform, "system", return_value="Other"), self.assertRaisesRegex(
            OSError, "not supported on Other"
        ):
            plugin.MemoryReadCapability().execute({}, None)
