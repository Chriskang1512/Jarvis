import unittest
from pathlib import Path
from uuid import uuid4
from dataclasses import replace
from datetime import timedelta

from jarvis.capability_planning import CapabilityRegistrySnapshot
from jarvis.execution_memory import (
    ExecutionMemoryService,
    InMemoryExecutionMemoryRepository,
    MemoryLifecyclePolicy,
    MemoryLifecycleService,
    MemoryLifecycleState,
    MemoryScope,
    PlannerMemoryAssistant,
    SQLiteExecutionMemoryRepository,
)
from jarvis.graph_execution import CapabilityExecutionAdapter, GraphExecutor
from tests.test_capability_aware_planner import goal
from tests.test_execution_memory import execution_graph
from tests.test_graph_executor_runtime import validated_snapshot
from jarvis.runtime_analytics import InMemoryAnalyticsRepository, RuntimeAnalyticsAggregator


class TestMemoryLifecycle(unittest.TestCase):
    def setUp(self):
        self.repository = InMemoryExecutionMemoryRepository()
        self.policy = MemoryLifecyclePolicy(
            promotion_used_count=3,
            promotion_revalidation_passed=3,
            promotion_success_count=3,
            archive_after_days=30,
            execution_ttl_days=365,
            expired_retention_days=10,
        )
        self.lifecycle = MemoryLifecycleService(self.repository, policy=self.policy)
        self.memory = ExecutionMemoryService(self.repository, lifecycle=self.lifecycle)
        graph = execution_graph()
        snapshot, report = validated_snapshot(graph)
        self.result = GraphExecutor(
            CapabilityExecutionAdapter(handlers={
                "weather.get_forecast": lambda _: {
                    "forecast": {"location": "Gangneung", "condition": "clear"}
                }
            }), execution_memory=self.memory,
        ).execute(graph, snapshot, report)
        self.record = self.repository.get_by_execution(self.result.session.session_id)

    def test_new_memory_is_active(self):
        metadata = self.repository.get_lifecycle(self.record.record_id)
        self.assertEqual(MemoryLifecycleState.ACTIVE, metadata.lifecycle_state)

    def test_repeated_valid_memory_is_promoted(self):
        for _ in range(3):
            metadata = self.lifecycle.record_use(
                self.record.record_id, revalidation_passed=True, succeeded=True
            )
        self.assertEqual(MemoryLifecycleState.PROMOTED, metadata.lifecycle_state)
        self.assertIn(self.record, self.repository.list())

    def test_old_unused_memory_is_archived_and_not_searchable(self):
        metadata = self.repository.get_lifecycle(self.record.record_id)
        old = metadata.created_at - timedelta(days=31)
        self.repository.save_lifecycle(replace(
            metadata, created_at=old, expires_at=old + timedelta(days=365)
        ))
        changed = self.lifecycle.evaluate_record(
            self.record.record_id, now=metadata.created_at
        )
        self.assertEqual(MemoryLifecycleState.ARCHIVED, changed.lifecycle_state)
        self.assertNotIn(self.record, self.repository.list())

    def test_ttl_exceeded_memory_is_expired(self):
        metadata = self.repository.get_lifecycle(self.record.record_id)
        self.repository.save_lifecycle(replace(
            metadata, expires_at=metadata.created_at - timedelta(seconds=1)
        ))
        changed = self.lifecycle.evaluate_record(
            self.record.record_id, now=metadata.created_at
        )
        self.assertEqual(MemoryLifecycleState.EXPIRED, changed.lifecycle_state)
        self.assertEqual([], self.repository.search_metadata("weather"))

    def test_promoted_stale_memory_still_fails_revalidation(self):
        for _ in range(3):
            self.lifecycle.record_use(
                self.record.record_id, revalidation_passed=True, succeeded=True
            )
        assistance = PlannerMemoryAssistant(self.memory).prepare(
            goal("내일 강릉 날씨 알려줘", "weather", location="강릉"),
            CapabilityRegistrySnapshot.create(()),
        )
        self.assertEqual((), assistance.hints)
        self.assertTrue(any(
            item.requirement == "CAPABILITY_AVAILABLE" and not item.passed
            for item in assistance.trace.revalidation_results
        ))
        self.assertEqual(
            1,
            self.repository.get_lifecycle(self.record.record_id).revalidation_failed,
        )
        self.assertEqual(
            MemoryLifecycleState.PROMOTED,
            self.repository.get_lifecycle(self.record.record_id).lifecycle_state,
        )

    def test_permission_history_scope_never_promotes(self):
        metadata = replace(
            self.repository.get_lifecycle(self.record.record_id),
            scope=MemoryScope.PERMISSION_HISTORY,
        )
        self.repository.save_lifecycle(metadata)
        for _ in range(4):
            result = self.lifecycle.record_use(
                self.record.record_id, revalidation_passed=True, succeeded=True
            )
        self.assertEqual(MemoryLifecycleState.ACTIVE, result.lifecycle_state)

    def test_sqlite_v2_lifecycle_round_trip(self):
        path = Path(f"test-memory-lifecycle-{uuid4()}.db")
        try:
            repository = SQLiteExecutionMemoryRepository(path)
            stored, _ = repository.add(self.record)
            service = MemoryLifecycleService(repository, policy=self.policy)
            created = service.ensure_created(stored)
            service.record_access(stored.record_id, selected=True)
            restored = repository.get_lifecycle(stored.record_id)
            self.assertEqual(created.record_id, restored.record_id)
            self.assertEqual(1, restored.access_count)
            self.assertEqual(1, restored.selected_count)
        finally:
            path.unlink(missing_ok=True)

    def test_lifecycle_events_are_aggregated(self):
        analytics = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        analytics.record_memory_lifecycle("runtime.memory.used", {})
        analytics.record_memory_lifecycle("runtime.memory.promoted", {})
        metrics = analytics.current()
        self.assertEqual(1, metrics.memory_used)
        self.assertEqual(1, metrics.memory_promoted)


if __name__ == "__main__":
    unittest.main()
