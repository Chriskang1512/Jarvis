"""Google Workspace Plugin API v1 production adapters."""

from jarvis.abilities.native.calendar import CalendarAbility
from jarvis.abilities.native.contacts import ContactAbility
from jarvis.abilities.native.mail import MailAbility
from jarvis.abilities.result import AbilityResult
from jarvis.debug_trace import trace_event
from jarvis.plugins.sdk import JarvisPlugin, PluginCapability, PluginProviderFailure
from jarvis.providers.google import GoogleAuthManager, GoogleAuthStatus
from jarvis.providers.google.calendar import GoogleCalendarProvider
from jarvis.providers.google.config import (
    GOOGLE_CALENDAR_EVENTS_SCOPE,
    GOOGLE_CONTACTS_SCOPE,
    GOOGLE_GMAIL_READONLY_SCOPE,
    GOOGLE_GMAIL_SEND_SCOPE,
    GoogleProviderConfig,
)
from jarvis.providers.google.contacts import GoogleContactsProvider
from jarvis.providers.google.gmail import GoogleMailProvider


def section(context, name):
    return dict(context.settings.get(name, {}) or {})


def provider_config(values, scopes, *, timezone="Asia/Seoul"):
    return GoogleProviderConfig(
        credentials_path=str(values.get("google_credentials_path", "data/credentials/google_token.json")),
        client_secret_path=str(values.get("google_client_secret_path", "client_secret.json")),
        scopes=tuple(scopes),
        timezone=str(values.get("timezone", timezone)),
    )


def unwrap(result, capability_id):
    if not isinstance(result, AbilityResult):
        return result
    if result.success:
        return result.data
    error_code = str(getattr(result.data, "error_code", "") or result.metadata.get("error_code", "") or "")
    raise PluginProviderFailure(f"{capability_id}: {error_code or result.error or 'provider failure'}")


class GmailReadSendFacade:
    """Expose only operations authorized by readonly + send scopes."""

    provider_name = "google_gmail"

    def __init__(self, provider):
        self.provider = provider

    def list_messages(self, query):
        return self.provider.list_messages(query)

    def search_messages(self, query):
        return self.provider.search_messages(query)

    def get_message(self, message_id):
        return self.provider.get_message(message_id)

    def send_message(self, outgoing):
        return self.provider.send_message(outgoing)

    def reply_message(self, outgoing):
        return self.provider.reply_message(outgoing)

    def get_profile_email(self):
        return self.provider.get_profile_email()


class AbilityCapability(PluginCapability):
    def __init__(self, capability_id, ability, action, domain):
        self.id = capability_id
        self.ability = ability
        self.action = action
        self.domain = domain

    def execute(self, input_data, context):
        payload = dict(input_data)
        payload["action"] = self.action
        payload.setdefault("raw_text", "")
        if self.domain == "contacts":
            payload.setdefault("display_name", payload.get("query", ""))
        trace_event(f"{self.domain}_provider_called", capability_id=self.id, provider=f"google_{self.domain}")
        return unwrap(self.ability.execute(payload), self.id)


class Plugin(JarvisPlugin):
    def initialize(self, context):
        super().initialize(context)
        calendar_values = section(context, "calendar")
        contacts_values = section(context, "contacts")
        mail_values = section(context, "mail")
        self.configs = {
            "calendar": provider_config(calendar_values, (GOOGLE_CALENDAR_EVENTS_SCOPE,)),
            "contacts": provider_config(contacts_values, (GOOGLE_CONTACTS_SCOPE,)),
            "mail": provider_config(mail_values, (GOOGLE_GMAIL_READONLY_SCOPE, GOOGLE_GMAIL_SEND_SCOPE)),
        }
        self.providers = {
            "calendar": GoogleCalendarProvider(config=self.configs["calendar"]),
            "contacts": GoogleContactsProvider(config=self.configs["contacts"]),
            "mail": GoogleMailProvider(config=self.configs["mail"]),
        }
        self.mail_provider = GmailReadSendFacade(self.providers["mail"])
        self.contacts = ContactAbility(provider=self.providers["contacts"])
        self.calendar = CalendarAbility(provider=self.providers["calendar"])
        self.mail = MailAbility(provider=self.mail_provider, contacts_provider=self.providers["contacts"])
        self._provider_failures = {}
        trace_event("google_workspace_plugin_loaded", plugin_id=context.plugin_id)

    def get_capabilities(self):
        return (
            AbilityCapability("contacts.search", self.contacts, "get", "contacts"),
            AbilityCapability("contacts.get", self.contacts, "get", "contacts"),
            AbilityCapability("calendar.search_events", self.calendar, "list", "calendar"),
            AbilityCapability("calendar.get_event", self.calendar, "list", "calendar"),
            AbilityCapability("calendar.create_event", self.calendar, "create", "calendar"),
            AbilityCapability("calendar.update_event", self.calendar, "update", "calendar"),
            AbilityCapability("calendar.delete_event", self.calendar, "delete", "calendar"),
            AbilityCapability("mail.search", self.mail, "search", "mail"),
            AbilityCapability("mail.get", self.mail, "get", "mail"),
            AbilityCapability("mail.send", self.mail, "send", "mail"),
        )

    def record_provider_failure(self, capability_id, error):
        domain = str(capability_id).split(".", 1)[0]
        self._provider_failures[domain] = type(error).__name__
        trace_event("google_provider_failed", capability_id=capability_id, error_type=type(error).__name__)
        trace_event("google_plugin_degraded", provider=domain)

    def health(self):
        states = {}
        for domain, config in self.configs.items():
            state = GoogleAuthManager(config).get_auth_status()
            states[domain] = state.status.value
            trace_event("google_auth_resolved", provider=domain, status=state.status.value)
        connected = all(value == GoogleAuthStatus.AUTHENTICATED.value for value in states.values())
        return {
            "health": "DEGRADED" if self._provider_failures or not connected else "HEALTHY",
            "auth": "CONNECTED" if connected else "ACTION_REQUIRED",
            "providerHealth": states,
        }

    def shutdown(self):
        self.providers.clear()
