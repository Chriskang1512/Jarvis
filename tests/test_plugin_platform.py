from pathlib import Path
import unittest

from jarvis.abilities import AbilityRegistry
from jarvis.capability_planning import (
    CapabilityPlanValidator, CapabilityRegistryAdapter,
    ExecutionPlanSnapshotFactory, PlannerRequest, PlannerStatus, RulePlanner,
)
from jarvis.goals import GoalSpecification, SemanticContext, SemanticSlot
from jarvis.graph_execution import CapabilityExecutionAdapter, GraphExecutor
from jarvis.dashboard.observability import ObservabilityHub
from jarvis.input_resolution import InputResolutionEngine, InputResolutionStatus, ResolutionRequest
from jarvis.plugins import PluginLoader, PluginStatus


ROOT = Path(__file__).resolve().parents[1]
SYSTEM_PLUGINS = ROOT / "plugins" / "installed"
FIXTURE_PLUGINS = ROOT / "tests" / "fixtures" / "plugins"


def goal(text, slots=None, goal_id="GOAL-PLUGIN"):
    return GoalSpecification(
        goal_id, text, text,
        context=SemanticContext(slots=slots or {}, confidence=.95), confidence=.95,
    )


class PluginRuntime:
    def __init__(self, roots):
        self.abilities = AbilityRegistry()
        self.loader = PluginLoader(roots, ability_registry=self.abilities, include_builtins=False)
        self.registry = self.loader.load()

    def snapshot(self):
        return CapabilityRegistryAdapter().create_snapshot(self.abilities)

    def plan(self, spec):
        request = PlannerRequest(spec, spec.context, self.snapshot())
        result = RulePlanner().plan(request)
        return request, result

    def execute(self, request, result, **kwargs):
        validator = CapabilityPlanValidator()
        report = validator.validate(result.graph, request.capability_snapshot, goal=request.goal)
        snapshot = ExecutionPlanSnapshotFactory(validator).create(
            result, request.capability_snapshot, goal=request.goal,
        )
        executor = GraphExecutor(CapabilityExecutionAdapter(
            self.abilities, handlers=self.registry.execution_handlers()
        ))
        kwargs.setdefault("binding_context", {
            "context_slots": {key: slot.value for key, slot in request.semantic_context.slots.items()}
        })
        return report, executor.execute(result.graph, snapshot, report, **kwargs)


class TestPluginPlatform(unittest.TestCase):
    def test_01_discovery_load_enable_and_capability_registration(self):
        abilities = AbilityRegistry()
        loader = PluginLoader((SYSTEM_PLUGINS,), ability_registry=abilities, include_builtins=False)
        discovered = loader.discover()
        self.assertEqual(PluginStatus.DISCOVERED, discovered[0].status)
        registry = loader.load_discovered()
        record = registry.get_plugin("jarvis.plugin.system-info")
        self.assertEqual(PluginStatus.ENABLED, record.status)
        self.assertIsNotNone(abilities.get_operation("system.memory.read"))
        self.assertIsNotNone(CapabilityRegistryAdapter().create_snapshot(abilities).get("system.memory.read"))

    def test_02_planner_executes_external_system_memory_plugin(self):
        runtime = PluginRuntime((SYSTEM_PLUGINS,))
        spec = goal("내 컴퓨터 메모리 상태 알려줘")
        resolution = InputResolutionEngine().resolve(ResolutionRequest(spec, "SESSION-PLUGIN"))
        self.assertEqual(InputResolutionStatus.RESOLVED, resolution.status)
        request, planned = runtime.plan(spec)
        self.assertEqual(PlannerStatus.PLANNED, planned.status)
        self.assertEqual("system.memory.read", planned.graph.nodes[0].capability_id)
        report, execution = runtime.execute(request, planned)
        self.assertTrue(report.is_valid)
        self.assertEqual("Succeeded", execution.session.state.value)
        self.assertIn("total", execution.graph_outputs["primary"])

    def test_03_disable_unregisters_and_blocks_execution(self):
        runtime = PluginRuntime((SYSTEM_PLUGINS,))
        handlers = runtime.registry.execution_handlers()
        runtime.registry.disable("jarvis.plugin.system-info")
        self.assertIsNone(runtime.abilities.get_operation("system.memory.read"))
        self.assertIsNone(runtime.snapshot().get("system.memory.read"))
        with self.assertRaisesRegex(RuntimeError, "Disabled"):
            handlers["system.memory.read"]({})

    def test_04_invalid_and_api_mismatch_never_load(self):
        runtime = PluginRuntime((FIXTURE_PLUGINS,))
        invalid = runtime.registry.get_plugin("invalid.invalid")
        incompatible = runtime.registry.get_plugin("jarvis.plugin.incompatible")
        self.assertEqual(PluginStatus.FAILED, invalid.status)
        self.assertEqual(PluginStatus.INCOMPATIBLE, incompatible.status)
        self.assertIsNone(runtime.abilities.get_operation("test.incompatible.read"))

    def test_05_plugin_write_waits_for_permission_before_execute(self):
        runtime = PluginRuntime((FIXTURE_PLUGINS,))
        slots = {"text": SemanticSlot("text", "permission test")}
        spec = goal("테스트 노트 만들어줘", slots, "GOAL-PLUGIN-WRITE")
        request, planned = runtime.plan(spec)
        self.assertEqual(PlannerStatus.PLANNED, planned.status)
        record = runtime.registry.get_plugin("jarvis.plugin.mock-write")
        capability = record.instance.capability
        report, paused = runtime.execute(request, planned)
        self.assertTrue(report.is_valid)
        self.assertTrue(paused.requires_permission)
        self.assertEqual("WaitingForPermission", paused.session.waiting_reason.value)
        self.assertEqual(0, capability.calls)

    def test_06_failure_isolation_keeps_other_plugin_and_native_runtime_alive(self):
        runtime = PluginRuntime((SYSTEM_PLUGINS, FIXTURE_PLUGINS))
        broken_request, broken_plan = runtime.plan(goal("broken plugin 실행"))
        _, broken_execution = runtime.execute(broken_request, broken_plan)
        self.assertEqual("Failed", broken_execution.session.state.value)
        self.assertEqual(PluginStatus.FAILED, runtime.registry.get_plugin("jarvis.plugin.broken").status)
        memory_request, memory_plan = runtime.plan(goal("내 컴퓨터 메모리 상태 알려줘"))
        _, memory_execution = runtime.execute(memory_request, memory_plan)
        self.assertIn("available", memory_execution.graph_outputs["primary"])
        self.assertEqual(PluginStatus.ENABLED, runtime.registry.get_plugin("jarvis.plugin.system-info").status)

    def test_07_manifest_secret_and_path_escape_are_rejected(self):
        from jarvis.plugins import ManifestValidationError, PluginManifest
        base = {
            "id": "jarvis.plugin.escape", "name": "Escape", "version": "1.0.0",
            "apiVersion": "1", "entryPoint": "../plugin.py", "capabilities": [],
            "permissions": [], "providers": [],
        }
        with self.assertRaises(ManifestValidationError):
            PluginManifest.from_dict(base)

    def test_08_plugin_manifest_does_not_override_permission(self):
        runtime = PluginRuntime((FIXTURE_PLUGINS,))
        spec = goal("테스트 노트 만들어줘", {"text": SemanticSlot("text", "x")})
        _, planned = runtime.plan(spec)
        self.assertEqual("ConfirmRequired", planned.graph.nodes[0].permission_requirement.value)

    def test_09_registry_statistics_are_authoritative(self):
        runtime = PluginRuntime((SYSTEM_PLUGINS, FIXTURE_PLUGINS))
        stats = runtime.registry.statistics()
        self.assertEqual(7, stats["installed"])
        self.assertEqual(5, stats["enabled"])
        self.assertEqual(1, stats["failed"])
        self.assertEqual(1, stats["incompatible"])

    def test_10_dashboard_projects_plugin_lifecycle(self):
        hub = ObservabilityHub()
        hub.record("runtime.plugin.plugin_discovered", {"pluginId": "jarvis.plugin.example", "status": "DISCOVERED"})
        hub.record("runtime.plugin.capability_registered", {"pluginId": "jarvis.plugin.example", "status": "LOADED", "capabilityId": "example.read"})
        hub.record("runtime.plugin.plugin_enabled", {"pluginId": "jarvis.plugin.example", "status": "ENABLED"})
        projection = hub.snapshot()["plugin_runtime"]
        self.assertEqual(1, projection["installed"])
        self.assertEqual(1, projection["enabled"])
        self.assertEqual(["example.read"], projection["plugins"]["jarvis.plugin.example"]["capabilities"])


if __name__ == "__main__":
    unittest.main()
