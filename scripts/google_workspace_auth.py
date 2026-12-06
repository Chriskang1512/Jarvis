"""Transactional OAuth reauthorization for Google Workspace Plugin scopes."""

from __future__ import annotations

import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.config.loader import ConfigurationLoader
from jarvis.providers.google.auth import GoogleAuthManager
from jarvis.providers.google.config import (
    GOOGLE_CALENDAR_EVENTS_SCOPE,
    GOOGLE_CONTACTS_SCOPE,
    GOOGLE_GMAIL_READONLY_SCOPE,
    GOOGLE_GMAIL_SEND_SCOPE,
    GoogleProviderConfig,
    missing_required_scopes,
)
from jarvis.providers.google.errors import GoogleProviderError


REQUIRED_SCOPES = (
    GOOGLE_CALENDAR_EVENTS_SCOPE,
    GOOGLE_CONTACTS_SCOPE,
    GOOGLE_GMAIL_READONLY_SCOPE,
    GOOGLE_GMAIL_SEND_SCOPE,
)


def granted_scopes(credentials):
    return tuple(sorted(set(
        getattr(credentials, "granted_scopes", None)
        or getattr(credentials, "scopes", None)
        or ()
    )))


def main():
    config = ConfigurationLoader().load()
    token = Path(config.calendar.google_credentials_path).resolve()
    client = Path(config.calendar.google_client_secret_path).resolve()
    auth_config = GoogleProviderConfig(
        credentials_path=str(token),
        client_secret_path=str(client),
        scopes=REQUIRED_SCOPES,
        timezone=config.calendar.timezone,
    )
    backup = None
    if token.is_file():
        suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = token.with_name(f"{token.stem}.pre-workspace-{suffix}{token.suffix}.bak")
        shutil.copy2(token, backup)
        print(f"Credential backup created: {backup.name}")
    print("Requested scopes:")
    for scope in REQUIRED_SCOPES:
        print(f"- {scope}")
    manager = GoogleAuthManager(auth_config)
    try:
        credentials = manager.authorize()
        actual = granted_scopes(credentials)
        missing = missing_required_scopes(REQUIRED_SCOPES, actual)
        print("Granted scopes from credential:")
        for scope in actual:
            print(f"- {scope}")
        if missing:
            if backup is not None:
                shutil.copy2(backup, token)
                print("Granted scope verification failed; previous credential restored.")
            print("Missing scopes:")
            for scope in missing:
                print(f"- {scope}")
            return 1
        fresh = GoogleAuthManager(auth_config).get_auth_status()
        print(f"Google Workspace auth status: {fresh.status.value}")
        print("Granted scope verification: PASS")
        return 0
    except GoogleProviderError as error:
        if backup is not None and not token.is_file():
            shutil.copy2(backup, token)
        print(error.safe_message)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
