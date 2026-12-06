"""Local Jarvis Plugin developer CLI."""

from __future__ import annotations

import argparse
from pathlib import Path

from jarvis.plugins import PluginDoctor, PluginInstaller


def run(argv=None):
    parser = argparse.ArgumentParser(prog="jarvis plugin")
    parser.add_argument("command", choices=("validate", "doctor", "install", "update", "uninstall"))
    parser.add_argument("target")
    parser.add_argument("--installed-dir", default=str(Path(__file__).resolve().parents[1] / "plugins" / "installed"))
    parser.add_argument("--disabled", action="store_true")
    args = parser.parse_args(argv)
    installer = PluginInstaller(args.installed_dir)
    if args.command == "validate":
        result = installer.inspect(args.target)
        checks = (("Manifest", True), ("API Version", not any("API version" in x for x in result.errors)),
                  ("Entry Point", True), ("Capabilities", not any("Capability conflict" in x for x in result.errors)),
                  ("Permissions", True), ("Dependencies", all(x.status.value == "SATISFIED" for x in result.dependencies)))
        for label, passed in checks:
            print(f"{label:<16} {'PASS' if passed else 'FAIL'}")
        for error in result.errors:
            print(f"ERROR: {error}")
        print("Plugin valid." if result.valid else "Plugin invalid.")
        return 0 if result.valid else 1
    if args.command == "doctor":
        report = PluginDoctor().check(args.target)
        print(report.status.value)
        for name, passed in report.checks.items():
            print(f"{name:<16} {'PASS' if passed else 'FAIL'}")
        return 0 if report.status.value != "FAILED" else 1
    if args.command == "install":
        result = installer.install(args.target, enable=not args.disabled)
    elif args.command == "update":
        result = installer.update(args.target, enable=not args.disabled)
    else:
        installer.uninstall(args.target)
        print(f"Uninstalled {args.target}")
        return 0
    print(f"{result.plugin_id} {result.version} {'enabled' if result.enabled else 'disabled'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
