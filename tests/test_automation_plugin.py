import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from jarvis.plugins import (
    PluginLoader, PluginPermissionState, PluginSecurityPolicy, PluginTrustLevel,
    SecretFacade,
)
from jarvis.plugins.sdk import ReadOnlySettings
from jarvis.abilities import AbilityRegistry
from jarvis.capability_planning import CapabilityRegistryAdapter, PlannerRequest, PlannerStatus, RulePlanner
from jarvis.goals import GoalParser, GoalSpecification, SemanticContext
from jarvis.native_task_graph import PermissionRequirement


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "plugins" / "automation"
PLUGIN_ID = "jarvis.plugin.automation"


class FakeHttp:
    def __init__(self, *, status="SUCCESS", duplicate=False, fail=False):
        self.calls = []
        self.status = status
        self.fail = fail

    def request_json(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.fail:
            raise OSError("provider offline")
        if method == "GET":
            return 200, {"id": "exec-1", "workflowId": "wf-1", "status": self.status,
                         "finished": self.status == "SUCCESS"}
        return 200, {"execution_id": "exec-1", "status": self.status,
                     "data": {"source": "jarvis", "success": self.status == "SUCCESS"}}


def policy(path):
    value = PluginSecurityPolicy(path)
    value._trust[PLUGIN_ID] = PluginTrustLevel.LOCAL_TRUSTED.value
    for scope in ("automation.read", "network.outbound", "secrets.read", "settings.read"):
        value._grants.setdefault(PLUGIN_ID, {})[scope] = PluginPermissionState.GRANTED.value
    value._grants.setdefault(PLUGIN_ID, {})["automation.execute"] = PluginPermissionState.ASK.value
    value._save()
    return value


def loader(root, http, catalog, security):
    return PluginLoader(
        (root,), include_builtins=False, http=http,
        settings={"automation": {"n8n": {"base_url": "https://n8n.test",
                   "workflows_json": json.dumps(catalog), "timeout_seconds": 2}}},
        secrets=SecretFacade({PLUGIN_ID: {"api_key": "secret", "webhook_secret": "hook-secret"}}),
        security_policy=security,
    )


class AutomationPluginTests(unittest.TestCase):
    def setUp(self):
        (ROOT / "data").mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "data")
        self.security = policy(Path(self.temp.name) / "policy.json")
        self.catalog = [{"id": "wf-1", "name": "테스트 자동화",
                         "webhook_path": "webhook/test", "active": True}]

    def tearDown(self):
        self.temp.cleanup()

    def test_manifest_discovery_and_provider_neutral_capabilities(self):
        registry = loader(PACKAGE.parent, FakeHttp(), self.catalog, self.security).load()
        record = registry.get_plugin(PLUGIN_ID)
        self.assertEqual(record.status.value, "ENABLED")
        self.assertIn("automation.workflow.run", record.capability_ids)
        self.assertNotIn("n8n.workflow.run", record.capability_ids)

    def test_workflow_resolution_known_unknown_and_ambiguous(self):
        registry = loader(PACKAGE.parent, FakeHttp(), self.catalog, self.security).load()
        provider = registry.get_plugin(PLUGIN_ID).instance.provider
        self.assertEqual(provider.resolve("테스트 자동화").status.value, "RESOLVED")
        self.assertEqual(provider.resolve("테스트 자동화 자동화").status.value, "RESOLVED")
        self.assertEqual(provider.resolve("없는 자동화").status.value, "NOT_FOUND")
        provider.workflows = provider.workflows + provider.workflows
        self.assertEqual(provider.resolve("테스트 자동화").status.value, "AMBIGUOUS")

    def test_run_requires_permission_then_calls_provider_exactly_once(self):
        http = FakeHttp()
        registry = loader(PACKAGE.parent, http, self.catalog, self.security).load()
        handler = registry.execution_handlers()["automation.workflow.run"]
        with self.assertRaises(PermissionError):
            handler({"workflow_name": "테스트 자동화"})
        self.assertEqual(http.calls, [])
        value = handler({"workflow_name": "테스트 자동화", "_confirmed": True,
                         "correlation_id": "session-1", "idempotency_key": "request-1"})
        self.assertTrue(value["verified"])
        self.assertEqual(sum(call[0] == "POST" for call in http.calls), 1)
        self.assertEqual(sum(call[0] == "GET" for call in http.calls), 1)
        post = next(call for call in http.calls if call[0] == "POST")
        self.assertEqual(post[2]["headers"]["X-Jarvis-Secret"], "hook-secret")
        self.assertNotIn("X-Jarvis-Webhook-Secret", post[2]["headers"])

    def test_execution_failure_degrades_plugin_without_killing_registry(self):
        http = FakeHttp(status="FAILED")
        registry = loader(PACKAGE.parent, http, self.catalog, self.security).load()
        with self.assertRaises(RuntimeError):
            registry.execution_handlers()["automation.workflow.run"](
                {"workflow_name": "테스트 자동화", "_confirmed": True})
        record = registry.get_plugin(PLUGIN_ID)
        self.assertEqual(record.status.value, "ENABLED")
        self.assertEqual(record.to_dict()["health"], "DEGRADED")

    def test_disable_removes_capability(self):
        registry = loader(PACKAGE.parent, FakeHttp(), self.catalog, self.security).load()
        registry.disable(PLUGIN_ID)
        self.assertIsNone(registry.find_capability("automation.workflow.run"))

    def test_trust_and_grants_persist(self):
        restored = PluginSecurityPolicy(Path(self.temp.name) / "policy.json")
        self.assertEqual(restored.trust(PLUGIN_ID), PluginTrustLevel.LOCAL_TRUSTED)
        self.assertEqual(restored.grant_state(PLUGIN_ID, "automation.execute"), PluginPermissionState.ASK)

    def test_planner_selects_one_provider_neutral_run_node(self):
        abilities = AbilityRegistry()
        registry = PluginLoader(
            (PACKAGE.parent,), include_builtins=False, ability_registry=abilities,
            http=FakeHttp(), settings={"automation": {"n8n": {
                "base_url": "https://n8n.test", "workflows_json": json.dumps(self.catalog)}}},
            secrets=SecretFacade({PLUGIN_ID: {"api_key": "secret"}}), security_policy=self.security,
        ).load()
        spec = GoalSpecification("goal-auto", "테스트 자동화 실행해줘", "테스트 자동화 실행해줘",
                                 context=SemanticContext(confidence=.95), confidence=.95)
        snapshot = CapabilityRegistryAdapter().create_snapshot(abilities)
        result = RulePlanner().plan(PlannerRequest(spec, spec.context, snapshot))
        self.assertEqual(result.status, PlannerStatus.PLANNED, result.diagnostics)
        self.assertEqual([node.capability_id for node in result.graph.nodes], ["automation.workflow.run"])
        self.assertEqual(result.graph.nodes[0].inputs["workflow_name"].value, "테스트 자동화")
        self.assertEqual(result.graph.nodes[0].permission_requirement, PermissionRequirement.CONFIRM_REQUIRED)

    def test_voice_phrase_routes_to_native_external_write(self):
        parsed = GoalParser().parse("테스트 자동화 실행해 줘.")
        self.assertEqual(parsed.route, "goal_oriented")
        self.assertIn("external_state_change", parsed.routing_reasons)

        abilities = AbilityRegistry()
        PluginLoader(
            (PACKAGE.parent,), include_builtins=False, ability_registry=abilities,
            http=FakeHttp(), settings={"automation": {"n8n": {
                "base_url": "https://n8n.test", "workflows_json": json.dumps(self.catalog)}}},
            secrets=SecretFacade({PLUGIN_ID: {"api_key": "secret"}}), security_policy=self.security,
        ).load()
        snapshot = CapabilityRegistryAdapter().create_snapshot(abilities)
        result = RulePlanner().plan(PlannerRequest(parsed.goal, parsed.goal.context, snapshot))
        self.assertEqual(result.status, PlannerStatus.PLANNED, result.diagnostics)
        self.assertEqual([node.capability_id for node in result.graph.nodes], ["automation.workflow.run"])
        self.assertEqual(result.graph.nodes[0].inputs["workflow_name"].value, "테스트 자동화")

    def test_planned_automation_approval_and_verified_reply(self):
        from types import SimpleNamespace
        from jarvis.voice.pipeline import native_execution_response

        abilities = AbilityRegistry()
        http = FakeHttp()
        registry = PluginLoader(
            (PACKAGE.parent,), include_builtins=False, ability_registry=abilities,
            http=http, settings={"automation": {"n8n": {
                "base_url": "https://n8n.test", "workflows_json": json.dumps(self.catalog)}}},
            secrets=SecretFacade({PLUGIN_ID: {"api_key": "fixture"}}),
            security_policy=self.security,
        ).load()
        name = self.catalog[0]["name"]
        goal = GoalParser().parse(f"{name} 실행해 줘.").goal
        snapshot = CapabilityRegistryAdapter().create_snapshot(abilities)
        plan = RulePlanner().plan(PlannerRequest(goal, goal.context, snapshot))
        self.assertEqual(plan.status, PlannerStatus.PLANNED, plan.diagnostics)
        node, = plan.graph.nodes
        self.assertEqual(node.capability_id, "automation.workflow.run")
        self.assertEqual(node.permission_requirement, PermissionRequirement.CONFIRM_REQUIRED)
        handler = registry.execution_handlers()[node.capability_id]
        args = {"workflow_name": node.inputs["workflow_name"].value}
        with self.assertRaises(PermissionError):
            handler(args)
        self.assertEqual(http.calls, [])

        receipt = handler({**args, "_confirmed": True})
        self.assertEqual([call[0] for call in http.calls], ["POST", "GET"])
        self.assertIs(receipt["verified"], True)
        self.assertEqual(receipt["status"], "SUCCESS")
        def reply(output):
            execution = SimpleNamespace(graph_outputs={"primary": output})
            return native_execution_response(plan.graph, execution, "ko")

        self.assertRegex(reply(receipt), rf"^{name}를 실행했습니다\. n8n 실행 ID는 exec-1입니다\. 결과 검증(?:도|을) 완료했습니다\.$")
        missing = dict(receipt)
        del missing["verified"]
        for output in ({**receipt, "status": "RUNNING"}, {**receipt, "status": "FAILED"}, missing):
            with self.subTest(output=output):
                self.assertRegex(reply(output), rf"^{name}: 정상 완료(?:를|는) 확인하지 못했습니다\. n8n 실행 ID는 exec-1입니다\.$")

    def test_korean_test_automation_resolves_catalog_alias(self):
        registry = loader(PACKAGE.parent, FakeHttp(), self.catalog, self.security).load()
        provider = registry.get_plugin(PLUGIN_ID).instance.provider
        resolution = provider.resolve("테스트 자동화")
        self.assertEqual(resolution.status.value, "RESOLVED")
        self.assertEqual(resolution.workflow.workflow_id, "wf-1")


if __name__ == "__main__":
    unittest.main()
