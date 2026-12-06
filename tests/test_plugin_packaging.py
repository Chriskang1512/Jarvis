import json
import shutil
import unittest
import uuid
from pathlib import Path

from jarvis.plugins import (
    DependencyStatus, PluginInstaller, PluginPackageError, PluginRegistry,
    PluginStatus, PluginTestHarness,
)


ROOT = Path(__file__).resolve().parents[1]


class PluginPackagingScenarios(unittest.TestCase):
    def setUp(self):
        self.root = ROOT / "output" / f"plugin-packaging-{uuid.uuid4().hex}"
        self.packages = self.root / "packages"
        self.installed = self.root / "installed"
        self.packages.mkdir(parents=True)
        self.registry = PluginRegistry()
        self.installer = PluginInstaller(self.installed, registry=self.registry)

    def tearDown(self):
        if self.root.is_dir():
            shutil.rmtree(self.root)

    def package(self, name="sample", version="1.0.0", capability="sample.read", *, broken=False, requirements="", permissions=()):
        directory = self.packages / f"{name}-{version.replace('.', '-')}"
        directory.mkdir()
        manifest = {"id": f"com.example.{name}", "name": name, "version": version, "apiVersion": "1",
                    "entryPoint": "plugin.py", "capabilities": [capability], "permissions": list(permissions), "providers": []}
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        body = "raise RuntimeError('broken update')\n" if broken else f'''from jarvis.plugins.sdk import JarvisPlugin, PluginCapability
class C(PluginCapability):
    id = "{capability}"
    def execute(self, input_data, context): return {{"version": "{version}"}}
class Plugin(JarvisPlugin):
    def get_capabilities(self): return (C(),)
'''
        (directory / "plugin.py").write_text(body, encoding="utf-8")
        if requirements:
            (directory / "requirements.txt").write_text(requirements, encoding="utf-8")
        return directory

    def test_10_update_permission_escalation_requires_reapproval(self):
        self.installer.install(self.package("scoped", "1.0.0", "scoped.read",
                                            permissions=("contacts.read",)))
        candidate = self.package("scoped", "1.1.0", "scoped.read",
                                 permissions=("contacts.read", "mail.send"))
        with self.assertRaisesRegex(PluginPackageError, "permission re-approval.*mail.send"):
            self.installer.update(candidate)
        metadata = json.loads((self.installed / "com.example.scoped" /
                               ".jarvis-installation.json").read_text(encoding="utf-8"))
        self.assertEqual("1.0.0", metadata["version"])

    def test_01_valid_package_install_and_metadata(self):
        result = self.installer.install(self.package())
        self.assertEqual("1.0.0", result.version)
        self.assertTrue((self.installed / result.plugin_id / ".jarvis-installation.json").is_file())
        self.assertEqual(64, len(result.package_hash))

    def test_02_enable_registers_and_executes_capability(self):
        self.installer.install(self.package())
        self.assertEqual(PluginStatus.ENABLED, self.registry.get_status("com.example.sample"))
        result = self.registry.execution_handlers()["sample.read"]({})
        self.assertEqual("1.0.0", result["version"])

    def test_03_disable_unregisters_capability(self):
        self.installer.install(self.package())
        self.registry.disable("com.example.sample")
        self.assertNotIn("sample.read", self.registry.execution_handlers())
        restarted = __import__("jarvis.plugins", fromlist=["PluginLoader"]).PluginLoader(
            (self.installed,), include_builtins=False).load()
        self.assertEqual(PluginStatus.DISABLED, restarted.get_status("com.example.sample"))

    def test_04_uninstall_removes_registry_and_files(self):
        self.installer.install(self.package())
        self.installer.uninstall("com.example.sample")
        self.assertIsNone(self.registry.get_status("com.example.sample"))
        self.assertFalse((self.installed / "com.example.sample").exists())

    def test_05_invalid_package_is_atomic(self):
        package = self.package()
        (package / "manifest.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(PluginPackageError):
            self.installer.install(package)
        self.assertEqual([], list(self.installed.glob("com.example.*")) if self.installed.exists() else [])

    def test_06_capability_conflict_is_blocked(self):
        self.installer.install(self.package("one", capability="shared.read"))
        with self.assertRaises(PluginPackageError):
            self.installer.install(self.package("two", capability="shared.read"))
        self.assertFalse((self.installed / "com.example.two").exists())

    def test_07_missing_dependency_is_reported_without_install(self):
        inspection = self.installer.inspect(self.package(requirements="definitely-not-a-real-jarvis-package==9.9.9"))
        self.assertEqual(DependencyStatus.MISSING, inspection.dependencies[0].status)
        self.assertFalse(inspection.valid)

    def test_08_successful_update_switches_version(self):
        self.installer.install(self.package())
        result = self.installer.update(self.package(version="1.1.0"))
        self.assertEqual("1.1.0", result.version)
        self.assertEqual("1.1.0", self.registry.execution_handlers()["sample.read"]({})["version"])

    def test_09_broken_update_preserves_last_known_good(self):
        original = self.installer.install(self.package())
        with self.assertRaises(Exception):
            self.installer.update(self.package(version="1.1.0", broken=True))
        self.assertEqual(PluginStatus.ENABLED, self.registry.get_status("com.example.sample"))
        self.assertEqual("1.0.0", self.registry.execution_handlers()["sample.read"]({})["version"])
        metadata = json.loads((self.installed / original.plugin_id / ".jarvis-installation.json").read_text())
        self.assertEqual("1.0.0", metadata["lastKnownGoodVersion"])

    def test_10_developer_harness_runs_package_without_core_install(self):
        package = self.package("harness", capability="harness.read")
        harness = PluginTestHarness(package)
        harness.load()
        self.assertEqual("1.0.0", harness.execute("harness.read")["version"])
        harness.shutdown()


if __name__ == "__main__":
    unittest.main()
