import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from jarvis.dashboard.projection import DashboardProjectionEngine
from jarvis.dashboard.projection_models import NodeView, RuntimeSessionView
from jarvis.dashboard.projection_repository import (
    InMemoryDashboardProjectionRepository,
    SQLiteDashboardProjectionRepository,
)
from jarvis.runtime.state import RuntimeState


def orphan(session_id="orphan-1"):
    started = datetime.now(timezone.utc) - timedelta(hours=109)
    return RuntimeSessionView(
        session_id=session_id,
        goal="유리의 할일은 뭐예요?",
        status="Running",
        started_at=started,
        planner_status="Running",
        execution_status="Pending",
        current_runtime_state=RuntimeState.PLANNING,
        current_node="planner",
        nodes={"planner": NodeView("planner", status="Running", started_at=started)},
    )


class OrphanProjectionRecoveryTests(unittest.TestCase):
    def test_engine_interrupts_persisted_running_session_on_startup(self):
        repository = InMemoryDashboardProjectionRepository()
        repository.save_session(orphan())
        engine = DashboardProjectionEngine(repository)
        recovered = repository.get_session("orphan-1")
        self.assertEqual(recovered.status, "Interrupted")
        self.assertEqual(recovered.execution_status, "Interrupted")
        self.assertEqual(recovered.planner_status, "Interrupted")
        self.assertEqual(recovered.terminal_reason, "runtime_restart_without_terminal_event")
        self.assertIsNotNone(recovered.completed_at)
        self.assertEqual(recovered.nodes["planner"].status, "Interrupted")
        self.assertEqual(engine.statistics()["running"], 0)
        self.assertEqual(engine.statistics()["recoveredOrphanCount"], 1)

    def test_sqlite_recovery_is_persisted_across_second_restart(self):
        path = Path("output") / f"projection-recovery-{uuid4().hex}.db"
        try:
            first = SQLiteDashboardProjectionRepository(path)
            first.save_session(orphan("sqlite-orphan"))
            DashboardProjectionEngine(first)
            second = SQLiteDashboardProjectionRepository(path)
            restored = second.get_session("sqlite-orphan")
            self.assertEqual(restored.status, "Interrupted")
            self.assertEqual(restored.terminal_reason, "runtime_restart_without_terminal_event")
            self.assertEqual(second.running_sessions(), ())
        finally:
            path.unlink(missing_ok=True)

    def test_terminal_sessions_are_not_rewritten(self):
        repository = InMemoryDashboardProjectionRepository()
        completed = RuntimeSessionView(
            session_id="done",
            status="Completed",
            completed_at=datetime.now(timezone.utc),
        )
        repository.save_session(completed)
        engine = DashboardProjectionEngine(repository)
        self.assertEqual(repository.get_session("done").status, "Completed")
        self.assertEqual(engine.recovered_orphan_count, 0)

    def test_recovery_runs_after_lag_rebuild(self):
        repository = InMemoryDashboardProjectionRepository()
        repository.append_event({
            "eventSequence": 1,
            "eventType": "runtime.execution.planner_started",
            "occurredAt": (datetime.now(timezone.utc) - timedelta(hours=109)).isoformat(),
            "payload": {"session_id": "replayed-orphan", "goal": "stale"},
        })
        engine = DashboardProjectionEngine(repository)
        recovered = repository.get_session("replayed-orphan")
        self.assertEqual(engine.recovered_orphan_count, 1)
        self.assertEqual(recovered.status, "Interrupted")
        self.assertEqual(repository.running_sessions(), ())

    def test_frontend_disconnect_contract_is_explicit(self):
        script = (
            Path(__file__).parents[1] / "jarvis" / "dashboard" / "static" / "app.js"
        ).read_text(encoding="utf-8")
        self.assertIn('socketLive=false', script)
        self.assertIn('setSocketAvailability(false)', script)
        self.assertIn('setInteractionStatus("READY")', script)
        self.assertIn('setInteractionStatus("OFFLINE",true)', script)
        self.assertIn('if(!socketLive)return disconnectedElapsed', script)
        self.assertIn('"Interrupted"', script)
        self.assertIn('runtime_state:"Offline"', script)


if __name__ == "__main__":
    unittest.main()
