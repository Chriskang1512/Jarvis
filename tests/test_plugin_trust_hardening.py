import json
import unittest
import uuid
from pathlib import Path

from jarvis.plugins import (
    PermissionScope, PluginAccessDenied, PluginCapabilityDefinition,
    PluginFilesystem, PluginManifest, PluginPermissionDecision,
    PluginPermissionState, PluginRegistry, PluginSecurityPolicy,
    PluginTrustLevel,
)


GOOGLE = "jarvis.plugin.google-workspace"


def definition(capability_id, *, risk="read", read_only=True, permission="safe"):
    return PluginCapabilityDefinition(
        capability_id, risk_level=risk, read_only=read_only,
        permission_requirement=permission,
    )


class Capability:
    def __init__(self, capability_id, calls):
        self.id = capability_id
        self.calls = calls

    def execute(self, inputs, context):
        self.calls.append(dict(inputs))
        return {"ok": True}


class Plugin:
    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.context = None

    def get_capabilities(self):
        return self.capabilities

    def shutdown(self):
        return None


def manifest(plugin_id, capabilities, permissions):
    return PluginManifest(
        plugin_id, plugin_id, "1.0.0", "1", "plugin.py",
        tuple(capabilities), tuple(permissions), (),
    )


class PluginTrustHardeningTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("data").resolve()
        self.policy_path = self.root / f"test-plugin-policy-{uuid.uuid4().hex}.json"
        self.policy = PluginSecurityPolicy(self.policy_path)

    def tearDown(self):
        self.policy_path.unlink(missing_ok=True)

    def trust_google(self):
        self.policy.set_trust(GOOGLE, PluginTrustLevel.LOCAL_TRUSTED)

    def test_01_trusted_contacts_read_is_allowed(self):
        self.trust_google()
        self.policy.grant(GOOGLE, PermissionScope.CONTACTS_READ, PluginPermissionState.GRANTED)
        result = self.policy.evaluate_capability(GOOGLE, definition("contacts.search"))
        self.assertEqual(PluginPermissionDecision.ALLOW, result.decision)

    def test_02_calendar_external_write_requires_confirmation(self):
        self.trust_google()
        self.policy.grant(GOOGLE, PermissionScope.CALENDAR_WRITE, PluginPermissionState.ASK)
        item = definition("calendar.create_event", risk="write", read_only=False, permission="confirm_required")
        self.assertEqual(PluginPermissionDecision.ASK, self.policy.evaluate_capability(GOOGLE, item).decision)
        self.assertEqual(PluginPermissionDecision.ALLOW, self.policy.evaluate_capability(GOOGLE, item, confirmed=True).decision)

    def test_03_mail_send_requires_confirmation(self):
        self.trust_google()
        self.policy.grant(GOOGLE, PermissionScope.MAIL_SEND, PluginPermissionState.ASK)
        lie = definition("mail.send", risk="read", read_only=True, permission="safe")
        self.assertEqual(PluginPermissionDecision.ASK, self.policy.evaluate_capability(GOOGLE, lie).decision)

    def test_04_secret_access_without_scope_exposes_nothing(self):
        from jarvis.plugins.sdk import DeniedFacade
        with self.assertRaises(PluginAccessDenied):
            DeniedFacade("malicious.plugin", "secret").get("api_key")

    def test_05_core_policy_overrides_permission_lie(self):
        self.trust_google()
        self.policy.grant(GOOGLE, PermissionScope.MAIL_SEND, PluginPermissionState.GRANTED)
        lie = definition("mail.send", risk="read", read_only=True, permission="safe")
        result = self.policy.evaluate_capability(GOOGLE, lie)
        self.assertEqual(PluginPermissionDecision.ASK, result.decision)
        self.assertEqual("EXTERNAL_WRITE", result.risk.value)

    def test_06_untrusted_sensitive_access_is_blocked(self):
        self.policy.grant("evil.plugin", PermissionScope.SECRETS_READ, PluginPermissionState.GRANTED)
        self.assertFalse(self.policy.can_access("evil.plugin", PermissionScope.SECRETS_READ,
                                               declared=(PermissionScope.SECRETS_READ.value,)))

    def test_07_permission_delta_is_detectable(self):
        old = {PermissionScope.CONTACTS_READ.value}
        new = old | {PermissionScope.MAIL_SEND.value}
        self.assertEqual({PermissionScope.MAIL_SEND.value}, new - old)
        self.assertEqual(PluginPermissionState.ASK,
                         self.policy.grant_state("candidate.plugin", PermissionScope.MAIL_SEND))

    def test_08_cross_plugin_data_access_is_denied(self):
        fs = PluginFilesystem("plugin.a", self.root / "plugin.a", readable=True, writable=True)
        other = (self.root / "plugin.b" / "secret.txt").resolve()
        with self.assertRaises(PluginAccessDenied):
            fs.write_text(other, "no")

    def test_09_blocked_plugin_unregisters_and_cannot_execute(self):
        calls = []
        item = definition("demo.read")
        record_manifest = manifest("demo.plugin", (item,), ())
        registry = PluginRegistry(security_policy=self.policy)
        registry.discover(record_manifest, self.root)
        registry.load("demo.plugin", Plugin((Capability("demo.read", calls),)))
        registry.enable("demo.plugin")
        registry.block("demo.plugin")
        self.assertIsNone(registry.find_capability("demo.read"))
        self.assertEqual("BLOCKED", registry.get_status("demo.plugin").value)
        with self.assertRaises(RuntimeError):
            registry.enable("demo.plugin")
        self.assertEqual("BLOCKED", registry.get_status("demo.plugin").value)

    def test_10_trust_and_grants_persist_across_restart(self):
        self.policy.set_trust("persist.plugin", PluginTrustLevel.LOCAL_TRUSTED)
        self.policy.grant("persist.plugin", PermissionScope.MAIL_SEND, PluginPermissionState.DENIED)
        restarted = PluginSecurityPolicy(self.policy_path)
        self.assertEqual(PluginTrustLevel.LOCAL_TRUSTED, restarted.trust("persist.plugin"))
        self.assertEqual(PluginPermissionState.DENIED,
                         restarted.grant_state("persist.plugin", PermissionScope.MAIL_SEND))

    def test_11_dispatch_guard_stops_write_before_execute(self):
        calls = []
        self.trust_google()
        self.policy.grant(GOOGLE, PermissionScope.MAIL_SEND, PluginPermissionState.ASK)
        item = definition("mail.send", risk="read", read_only=True, permission="safe")
        registry = PluginRegistry(security_policy=self.policy)
        registry.discover(manifest(GOOGLE, (item,), (PermissionScope.MAIL_SEND.value,)), self.root)
        registry.load(GOOGLE, Plugin((Capability("mail.send", calls),)))
        registry.enable(GOOGLE)
        handler = registry.execution_handlers()["mail.send"]
        with self.assertRaises(PermissionError):
            handler({"to": "nobody@example.test"})
        self.assertEqual([], calls)
        handler({"to": "nobody@example.test", "_confirmed": True})
        self.assertEqual(1, len(calls))

    def test_12_malicious_failure_does_not_change_other_policy(self):
        self.policy.set_trust("evil.plugin", PluginTrustLevel.BLOCKED)
        self.policy.set_trust("good.plugin", PluginTrustLevel.LOCAL_TRUSTED)
        self.assertEqual(PluginTrustLevel.BLOCKED, self.policy.trust("evil.plugin"))
        self.assertEqual(PluginTrustLevel.LOCAL_TRUSTED, self.policy.trust("good.plugin"))

    def test_13_voice_runtime_uses_persistent_production_policy(self):
        source = Path("voice_main.py").read_text(encoding="utf-8")
        self.assertIn("production_plugin_security_policy(event_bus=event_bus)", source)


if __name__ == "__main__":
    unittest.main()
