import json
import shutil
import unittest
import uuid
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

from jarvis.abilities import AbilityRegistry
from jarvis.abilities.native.calendar.result import CalendarEvent, CalendarResult
from jarvis.abilities.native.contacts.result import ContactResult
from jarvis.abilities.native.mail.result import MailMessage, MailResult, MailSendResult
from jarvis.config import ConfigurationLoader
from jarvis.goals import SemanticSlot
from jarvis.plugins import PluginInstaller, PluginLoader, PluginStatus
from jarvis.tools import create_default_tool_registry


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "plugins" / "google_workspace"


class FakeContacts:
    provider_name = "google_contacts"
    def __init__(self, fail=False): self.calls, self.fail = [], fail
    def get_contact(self, query):
        self.calls.append(query)
        if self.fail: raise TimeoutError("provider timeout")
        return ContactResult(success=True, action="get", contacts=(object(),), provider=self.provider_name)


class FakeCalendar:
    provider_name = "google"
    def __init__(self): self.read_calls, self.write_calls = 0, 0
    def list_events(self, query):
        self.read_calls += 1
        return CalendarResult(success=True, action="list", events=[CalendarEvent("e1", "test", date.today().isoformat())], provider=self.provider_name)
    def create_event(self, query):
        self.write_calls += 1
        return CalendarResult(success=True, action="create", events=[CalendarEvent("e2", query.title, query.date, query.time)], provider=self.provider_name)
    def update_event(self, query): return self.create_event(query)
    def delete_event(self, query): self.write_calls += 1; return CalendarResult(success=True, action="delete", provider=self.provider_name)


class FakeMail:
    provider_name = "google_gmail"
    def __init__(self): self.read_calls, self.send_calls = 0, []
    def search_messages(self, query):
        self.read_calls += 1
        return MailResult(success=True, action="search", messages=(MailMessage(id="m1", subject="test"),), message_count=1)
    def list_messages(self, query): return self.search_messages(query)
    def get_message(self, message_id): return MailResult(success=True, action="get", message=MailMessage(id=message_id))
    def send_message(self, outgoing):
        self.send_calls.append(outgoing)
        return MailSendResult(success=True, message_id="sent-1", verified=True)
    def reply_message(self, outgoing): return self.send_message(outgoing)


class GoogleWorkspaceExtractionScenarios(unittest.TestCase):
    def setUp(self):
        self.root = ROOT / "output" / f"google-plugin-{uuid.uuid4().hex}"
        self.installed = self.root / "installed"
        self.root.mkdir(parents=True)
        self.abilities = AbilityRegistry()
        self.installer = PluginInstaller(self.installed, registry=None)

    def tearDown(self):
        if self.root.exists(): shutil.rmtree(self.root)

    def runtime(self):
        self.installer.install(PACKAGE)
        config = asdict(ConfigurationLoader().load())
        loader = PluginLoader((self.installed,), ability_registry=self.abilities, settings=config, include_builtins=False)
        registry = loader.load()
        return registry, registry.get_plugin("jarvis.plugin.google-workspace")

    def test_01_package_install_enables_production_plugin(self):
        registry, record = self.runtime()
        self.assertEqual(PluginStatus.ENABLED, record.status)
        self.assertEqual(10, len(record.capability_ids))

    def test_02_capability_ownership_is_exclusively_plugin(self):
        registry, record = self.runtime()
        for capability_id in record.capability_ids:
            self.assertEqual(record.plugin_id, registry.find_capability(capability_id).plugin_id)
            self.assertEqual(f"plugin:{record.plugin_id}", self.abilities.get_operation(capability_id).implementation_id)
        from jarvis.capability_planning import CapabilityRegistryAdapter, PlannerRequest, RulePlanner
        from jarvis.goals import GoalSpecification, SemanticContext, SemanticSlot
        context = SemanticContext(domain="contacts", slots={"query": SemanticSlot("query", "아야")}, confidence=.95)
        goal = GoalSpecification("g-google", "아야 연락처 찾아줘", "아야 연락처 찾아줘", context=context, confidence=.95)
        planned = RulePlanner().plan(PlannerRequest(goal, context, CapabilityRegistryAdapter().create_snapshot(self.abilities)))
        self.assertEqual("contacts.search", planned.graph.nodes[0].capability_id)
        self.assertNotIn("google", planned.graph.nodes[0].capability_id)

    def test_03_contacts_read_uses_plugin_provider_adapter(self):
        registry, record = self.runtime(); fake = FakeContacts()
        record.instance.contacts.provider = fake
        result = registry.execution_handlers()["contacts.search"]({"query": "아야"})
        self.assertTrue(result.success); self.assertEqual("아야", fake.calls[0].display_name)

    def test_04_entity_boundary_regression_is_preserved(self):
        from jarvis.capability_planning.rule_planner import bound_event_title, bound_person
        from jarvis.goals import SemanticContext, SemanticSlot
        context = SemanticContext(slots={"person": SemanticSlot("person", "아야만나기"), "title": SemanticSlot("title", "만나기")})
        self.assertEqual("아야", bound_person(context, "아야만나기 일정등록"))
        self.assertEqual("아야 만나기", bound_event_title(context, "아야만나기 일정등록"))

    def test_05_calendar_read_uses_plugin_provider_adapter(self):
        registry, record = self.runtime(); fake = FakeCalendar(); record.instance.calendar.provider = fake
        result = registry.execution_handlers()["calendar.search_events"]({"date": "today"})
        self.assertTrue(result.success); self.assertEqual(1, fake.read_calls)

    def test_06_calendar_write_is_zero_before_confirmation_then_one(self):
        registry, record = self.runtime(); fake = FakeCalendar(); record.instance.calendar.provider = fake
        handler = registry.execution_handlers()["calendar.create_event"]
        payload = {"date": (date.today()+timedelta(days=1)).isoformat(), "time":"15:00", "title":"test"}
        with self.assertRaises(PermissionError):
            handler(payload)
        self.assertEqual(0, fake.write_calls)
        result = handler({**payload, "_confirmed": True})
        self.assertTrue(result.success); self.assertEqual(1, fake.write_calls)

    def test_06b_plain_title_reaches_calendar_ask_without_contact_lookup(self):
        from jarvis.capability_planning import RulePlanner
        from tests.test_capability_aware_planner import goal, request

        specification = goal(
            "\ub0b4\uc77c \uc624\ud6c4 3\uc2dc\uc5d0 \ud14c\uc2a4\ud2b8 \uc77c\uc815 \ub4f1\ub85d\ud574\uc918",
            "calendar",
            time_value="15:00:00",
        )
        context = specification.context.__class__(
            domain="calendar",
            slots={**specification.context.slots, "title": SemanticSlot("title", "\ud14c\uc2a4\ud2b8")},
            temporal=specification.context.temporal,
            confidence=.95,
        )
        specification = specification.__class__(
            goal_id=specification.goal_id, original_input=specification.original_input,
            objective=specification.objective, success_criteria=specification.success_criteria,
            context=context, confidence=specification.confidence,
            created_at=specification.created_at,
        )
        plan = RulePlanner().plan(request(specification))
        self.assertEqual(("calendar.create_event",), tuple(node.capability_id for node in plan.graph.nodes))

        registry, record = self.runtime()
        fake = FakeCalendar()
        record.instance.calendar.provider = fake
        with self.assertRaises(PermissionError):
            registry.execution_handlers()["calendar.create_event"]({
                "date": (date.today() + timedelta(days=1)).isoformat(),
                "time": "15:00", "title": "\ud14c\uc2a4\ud2b8",
            })
        self.assertEqual(0, fake.write_calls)

    def test_07_gmail_read_uses_plugin_provider_adapter(self):
        registry, record = self.runtime(); fake = FakeMail(); record.instance.mail.provider = fake
        result = registry.execution_handlers()["mail.search"]({"query":""})
        self.assertTrue(result.success); self.assertEqual(1, fake.read_calls)

    def test_08_gmail_send_is_zero_before_confirmation_then_one(self):
        registry, record = self.runtime(); fake = FakeMail(); record.instance.mail.provider = fake
        handler = registry.execution_handlers()["mail.send"]
        payload = {"recipient":"test@example.com", "to":["test@example.com"],
                   "subject":"test", "body":"body"}
        with self.assertRaises(PermissionError):
            handler(payload)
        self.assertEqual([], fake.send_calls)
        result = handler({**payload, "action":"send", "_confirmed":True})
        self.assertTrue(result.success); self.assertEqual(1, len(fake.send_calls))

    def test_09_disable_unregisters_all_google_capabilities(self):
        registry, record = self.runtime(); registry.disable(record.plugin_id)
        self.assertEqual(PluginStatus.DISABLED, registry.get_status(record.plugin_id))
        self.assertFalse(any(registry.find_capability(item) for item in record.capability_ids))

    def test_10_core_boots_without_google_plugin(self):
        tools = create_default_tool_registry(config=ConfigurationLoader().load())
        google = [item.id for item in tools.ability_registry.list_operations() if item.capability in {"contacts","calendar","mail"}]
        self.assertEqual([], google); self.assertIsNotNone(tools.ability_registry.get("memory"))

    def test_11_uninstall_then_reinstall_restores_capabilities(self):
        registry, record = self.runtime()
        live_installer = PluginInstaller(self.installed, registry=registry, ability_registry=self.abilities)
        live_installer.uninstall(record.plugin_id)
        self.assertIsNone(registry.get_status(record.plugin_id))
        live_installer.install(PACKAGE)
        self.assertIsNotNone(self.abilities.get_operation("contacts.search"))

    def test_12_provider_failure_is_isolated_and_plugin_stays_enabled(self):
        registry, record = self.runtime(); record.instance.contacts.provider = FakeContacts(fail=True)
        with self.assertRaises(RuntimeError): registry.execution_handlers()["contacts.search"]({"query":"아야"})
        self.assertEqual(PluginStatus.ENABLED, registry.get_status(record.plugin_id))
        self.assertEqual("DEGRADED", record.instance.health()["health"])

    def test_13_installed_metadata_contains_integrity_without_secrets(self):
        registry, record = self.runtime()
        metadata = json.loads((Path(record.directory)/".jarvis-installation.json").read_text(encoding="utf-8"))
        self.assertEqual(64, len(metadata["packageHash"]))
        self.assertNotIn("token", json.dumps(metadata).lower())
        dashboard = record.to_dict()
        self.assertEqual({"contacts":2, "calendar":5, "mail":3}, dashboard["capabilitySummary"])
        self.assertIn(dashboard["auth"], {"CONNECTED", "ACTION_REQUIRED"})
        from jarvis.providers.google.config import (
            GOOGLE_CALENDAR_EVENTS_SCOPE, GOOGLE_CONTACTS_SCOPE,
            GOOGLE_GMAIL_READONLY_SCOPE, GOOGLE_GMAIL_SEND_SCOPE,
        )
        self.assertEqual((GOOGLE_CALENDAR_EVENTS_SCOPE,), record.instance.configs["calendar"].scopes)
        self.assertEqual((GOOGLE_CONTACTS_SCOPE,), record.instance.configs["contacts"].scopes)
        self.assertEqual((GOOGLE_GMAIL_READONLY_SCOPE, GOOGLE_GMAIL_SEND_SCOPE), record.instance.configs["mail"].scopes)
        self.assertFalse(hasattr(record.instance.mail.provider, "mark_read"))


if __name__ == "__main__": unittest.main()
