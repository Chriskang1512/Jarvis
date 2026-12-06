"""Generate reproducible Runtime evidence for Jarvis v1.6 Sprint 2."""

from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from jarvis.dashboard.observability import ObservabilityHub
from jarvis.debug_trace import subscribe_trace, unsubscribe_trace
from jarvis.goals import SemanticSlot
from jarvis.plugins import PluginStatus
from tests.test_plugin_platform import FIXTURE_PLUGINS, SYSTEM_PLUGINS, PluginRuntime, goal


EVIDENCE_PATH = ROOT / "output" / "v1.6_sprint2_plugin_runtime_evidence.json"


def main():
    hub = ObservabilityHub(history_limit=1000)
    observer = lambda event, payload: hub.record(event, payload)
    subscribe_trace(observer)
    try:
        runtime = PluginRuntime((SYSTEM_PLUGINS, FIXTURE_PLUGINS))
        system = runtime.registry.get_plugin("jarvis.plugin.system-info")
        discovery_events = plugin_events(hub, "jarvis.plugin.system-info")

        scenarios = []
        scenarios.append(result("Plugin Discovery", "plugin_discovered" in discovery_events, status="DISCOVERED observed"))
        scenarios.append(result(
            "Plugin Load", system.status == PluginStatus.ENABLED and ordered_subset(
                ("plugin_discovered", "plugin_manifest_validated", "plugin_loaded", "plugin_enabled"), discovery_events
            ), status=system.status.value, events=discovery_events,
        ))
        snapshot = runtime.snapshot()
        scenarios.append(result(
            "Capability Registration", snapshot.get("system.memory.read") is not None,
            capability="system.memory.read", plannerVisible=snapshot.get("system.memory.read") is not None,
        ))

        request, planned = runtime.plan(goal("내 컴퓨터 메모리 상태 알려줘", goal_id="GOAL-EVIDENCE-PLUGIN-READ"))
        report, execution = runtime.execute(request, planned)
        scenarios.append(result(
            "Planner → Plugin Execution",
            planned.graph.nodes[0].capability_id == "system.memory.read" and report.is_valid and execution.session.state.value == "Succeeded",
            capability=planned.graph.nodes[0].capability_id, validatorValid=report.is_valid,
            executionState=execution.session.state.value, result=execution.graph_outputs["primary"],
        ))

        disable_runtime = PluginRuntime((SYSTEM_PLUGINS,))
        guarded = disable_runtime.registry.execution_handlers()["system.memory.read"]
        disable_runtime.registry.disable("jarvis.plugin.system-info")
        blocked = False
        try:
            guarded({})
        except RuntimeError:
            blocked = True
        scenarios.append(result(
            "Plugin Disable", blocked and disable_runtime.snapshot().get("system.memory.read") is None,
            status=disable_runtime.registry.get_status("jarvis.plugin.system-info").value,
            plannerVisible=disable_runtime.snapshot().get("system.memory.read") is not None,
            executionBlocked=blocked,
        ))

        invalid = runtime.registry.get_plugin("invalid.invalid")
        scenarios.append(result("Invalid Manifest", invalid.status == PluginStatus.FAILED, status=invalid.status.value, error=invalid.error))
        incompatible = runtime.registry.get_plugin("jarvis.plugin.incompatible")
        scenarios.append(result("API Version Mismatch", incompatible.status == PluginStatus.INCOMPATIBLE, status=incompatible.status.value))

        write_spec = goal(
            "테스트 노트 만들어줘", {"text": SemanticSlot("text", "evidence")},
            "GOAL-EVIDENCE-PLUGIN-WRITE",
        )
        write_request, write_plan = runtime.plan(write_spec)
        write_plugin = runtime.registry.get_plugin("jarvis.plugin.mock-write")
        write_report, paused = runtime.execute(write_request, write_plan)
        scenarios.append(result(
            "Permission Contract",
            write_report.is_valid and paused.requires_permission and write_plugin.instance.capability.calls == 0,
            validatorValid=write_report.is_valid,
            permissionState=paused.session.waiting_reason.value,
            executeCountBeforeApproval=write_plugin.instance.capability.calls,
        ))

        broken_request, broken_plan = runtime.plan(goal("broken plugin 실행", goal_id="GOAL-EVIDENCE-BROKEN"))
        _, broken_execution = runtime.execute(broken_request, broken_plan)
        memory_request, memory_plan = runtime.plan(goal("내 컴퓨터 메모리 상태 알려줘", goal_id="GOAL-EVIDENCE-AFTER-FAILURE"))
        _, memory_execution = runtime.execute(memory_request, memory_plan)
        broken = runtime.registry.get_plugin("jarvis.plugin.broken")
        scenarios.append(result(
            "Failure Isolation",
            broken.status == PluginStatus.FAILED and broken_execution.session.state.value == "Failed" and memory_execution.session.state.value == "Succeeded",
            brokenPluginStatus=broken.status.value,
            brokenExecutionState=broken_execution.session.state.value,
            otherPluginExecutionState=memory_execution.session.state.value,
            jarvisRuntime="Running",
        ))

        dashboard = hub.snapshot()["plugin_runtime"]
        payload = {
            "sprint": "Jarvis v1.6 Sprint 2 — SDK / Plugin Platform",
            "runtimeKind": "native Planner/Validator/Permission/GraphExecutor with local Plugin loader",
            "scenarios": scenarios,
            "dashboard": dashboard,
            "finalGate": all(item["passed"] for item in scenarios),
        }
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print(f"EVIDENCE_PATH={EVIDENCE_PATH}")
        if not payload["finalGate"]:
            raise SystemExit(1)
    finally:
        unsubscribe_trace(observer)


def plugin_events(hub, plugin_id):
    prefix = "runtime.plugin."
    return [
        item["type"][len(prefix):]
        for item in hub.events
        if item["type"].startswith(prefix) and item["payload"].get("pluginId") == plugin_id
    ]


def ordered_subset(expected, actual):
    index = 0
    for item in actual:
        if index < len(expected) and item == expected[index]:
            index += 1
    return index == len(expected)


def result(name, passed, **evidence):
    return {"name": name, "passed": bool(passed), **evidence}


if __name__ == "__main__":
    main()
