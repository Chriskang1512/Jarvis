"""Provider-independent Analytics repositories with schema migration."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from .models import CURRENT_ANALYTICS_SCHEMA_VERSION
from .serialization import metrics_from_dict, storage_dict


class InMemoryAnalyticsRepository:
    def __init__(self):
        self.samples = set()
        self.snapshots = {}
        self.lock = RLock()

    def add_sample(self, session_id):
        with self.lock:
            if session_id in self.samples:
                return False
            self.samples.add(session_id)
            return True

    def save_snapshot(self, metrics):
        with self.lock:
            self.snapshots[(metrics.period, metrics.period_key)] = metrics
        return metrics

    def get_snapshot(self, period, key):
        return self.snapshots.get((period, key))

    def list_snapshots(self, period="Daily", limit=30):
        values = [item for (kind, _), item in self.snapshots.items() if kind == period]
        return sorted(values, key=lambda item: item.period_key, reverse=True)[:limit]


class SQLiteAnalyticsRepository:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        with self._connect() as connection:
            SQLiteAnalyticsMigrationRunner().migrate(connection)

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            yield connection
            connection.commit()
        finally:
            connection.close()

    def add_sample(self, session_id):
        with self.lock, self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO runtime_analytics_samples "
                "(session_id, schema_version) VALUES (?, ?)",
                (session_id, CURRENT_ANALYTICS_SCHEMA_VERSION),
            )
            return cursor.rowcount == 1

    def save_snapshot(self, metrics):
        payload = json.dumps(storage_dict(metrics), separators=(",", ":"))
        with self.lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO runtime_analytics_snapshots
                    (period, period_key, schema_version, payload, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(period, period_key) DO UPDATE SET
                    schema_version=excluded.schema_version,
                    payload=excluded.payload,
                    updated_at=excluded.updated_at
                """,
                (
                    metrics.period, metrics.period_key,
                    metrics.schema_version, payload, metrics.updated_at.isoformat(),
                ),
            )
        return metrics

    def get_snapshot(self, period, key):
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM runtime_analytics_snapshots "
                "WHERE period=? AND period_key=?", (period, key),
            ).fetchone()
        return metrics_from_dict(json.loads(row[0])) if row else None

    def list_snapshots(self, period="Daily", limit=30):
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM runtime_analytics_snapshots "
                "WHERE period=? ORDER BY period_key DESC LIMIT ?",
                (period, int(limit)),
            ).fetchall()
        return [metrics_from_dict(json.loads(row[0])) for row in rows]


class SQLiteAnalyticsMigrationRunner:
    def migrate(self, connection):
        connection.execute(
            """CREATE TABLE IF NOT EXISTS runtime_analytics_schema_versions (
                component TEXT PRIMARY KEY, version INTEGER NOT NULL
            )"""
        )
        row = connection.execute(
            "SELECT version FROM runtime_analytics_schema_versions "
            "WHERE component='runtime_analytics'"
        ).fetchone()
        version = int(row[0]) if row else 0
        if version > CURRENT_ANALYTICS_SCHEMA_VERSION:
            raise RuntimeError("Analytics database schema is newer than this Runtime.")
        if version < 1:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS runtime_analytics_samples (
                    session_id TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS runtime_analytics_snapshots (
                    period TEXT NOT NULL,
                    period_key TEXT NOT NULL,
                    schema_version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(period, period_key)
                )"""
            )
            connection.execute(
                "INSERT INTO runtime_analytics_schema_versions(component, version) "
                "VALUES('runtime_analytics', 1) "
                "ON CONFLICT(component) DO UPDATE SET version=excluded.version"
            )
        connection.commit()
