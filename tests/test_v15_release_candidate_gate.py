import unittest
from pathlib import Path
from uuid import uuid4
from time import perf_counter

from jarvis.artifacts import (
    ArtifactManager, InMemoryArtifactRepository, SQLiteArtifactRepository,
)
from jarvis.capability_planning import (
    CapabilityPlanValidator,
    ExecutionPlanSnapshotFactory,
    HybridPlanner,
    PlannerRequest,
    NativePlanningCoordinator,
)
from jarvis.core.events import InMemoryEventBus
from jarvis.dashboard import (
    DashboardProjectionEngine,
    InMemoryDashboardProjectionRepository,
    SafeDashboardProjectionHandler,
)
from jarvis.dashboard.projection_repository import SQLiteDashboardProjectionRepository
from jarvis.execution_memory import (
    ExecutionMemoryService,
    InMemoryExecutionMemoryRepository,
    MemoryLifecycleState,
    PlannerMemoryAssistant,
    SQLiteExecutionMemoryRepository,
)
from jarvis.graph_execution import CapabilityExecutionAdapter, GraphExecutor
from jarvis.runtime_analytics import (
    InMemoryAnalyticsRepository,
    RuntimeAnalyticsAggregator,
    SafeRuntimeAnalyticsHandler,
    SQLiteAnalyticsRepository,
)
from scripts.sprint5_runtime_smoke import run as run_reliability_smoke
from tests.test_capability_aware_planner import goal, standard_snapshot


GOAL_TEXT = "\ub0b4\uc77c \uc624\ud6c4 3\uc2dc\uc5d0 \uc544\uc57c \ub9cc\ub098\ub294 \uc77c\uc815 \ub4f1\ub85d\ud574\uc918"


class V15PlatformGate:
    def __init__(
        self, *, permission=True, memory_repository=None,
        artifact_repository=None, projection_repository=None,
        analytics_repository=None, correlation_id="v1.5-rc-platform",
    ):
        self.bus = InMemoryEventBus()
        self.correlation_id = correlation_id
        self.memory_repository = (
            memory_repository or InMemoryExecutionMemoryRepository()
        )
        self.memory = ExecutionMemoryService(self.memory_repository, event_bus=self.bus)
        self.artifact_repository = artifact_repository or InMemoryArtifactRepository()
        self.projection_repository = (
            projection_repository or InMemoryDashboardProjectionRepository()
        )
        self.projection = DashboardProjectionEngine(self.projection_repository)
        self.analytics = RuntimeAnalyticsAggregator(
            analytics_repository or InMemoryAnalyticsRepository()
        )
        self.projection_delays_ms = []
        self.events = []
        projection_handler = SafeDashboardProjectionHandler(self.projection)
        self.projection_handler = projection_handler

        def project(event):
            self.events.append(event)
            started = perf_counter()
            projection_handler.handle_event(event)
            self.projection_delays_ms.append((perf_counter() - started) * 1000)

        self.bus.subscribe("*", project)
        self.bus.subscribe("*", SafeRuntimeAnalyticsHandler(self.analytics).handle_event)
        self.snapshot = standard_snapshot()
        self.planner = HybridPlanner()
        self.memory_assistant = PlannerMemoryAssistant(self.memory, event_bus=self.bus)
        self.provider_calls = 0
        self.provider_state = {}

        def create_event(values):
            self.provider_calls += 1
            event = {
                "id": f"rc-event-{self.provider_calls}",
                "title": values.get("title", "RC event"),
                "date": values.get("date"),
                "startTime": values.get("time"),
            }
            self.provider_state[event["id"]] = event
            return event

        self.executor = GraphExecutor(
            CapabilityExecutionAdapter(handlers={
                "contacts.search": lambda _: {
                    "contacts": [{"id": "aya", "name": "Aya", "email": "redacted@example.invalid"}]
                },
                "calendar.create_event": create_event,
                "calendar.search_events": lambda values: values.get("result", {}),
            }),
            event_bus=self.bus,
            permission_gate=lambda *_: permission,
            execution_memory=self.memory,
            artifact_manager=ArtifactManager(self.artifact_repository),
            verification_enabled=True,
            retry_enabled=True,
            sleeper=lambda _: None,
        )

    def run(self, turn):
        specification = goal(GOAL_TEXT, "calendar", time_value="15:00:00")
        correlation_id = self.correlation_id
        wall_started = perf_counter()
        assistance = self.memory_assistant.prepare(
            specification, self.snapshot,
            session_id=correlation_id, user_id="rc-user",
        )
        request = PlannerRequest(
            specification, specification.context, self.snapshot,
            correlation_id=correlation_id,
            memory_hints=assistance.hints,
            memory_trace=assistance.trace,
        )
        result = self.planner.plan(request)
        validator = CapabilityPlanValidator()
        validation_started = perf_counter()
        report = validator.validate(
            result.graph, self.snapshot, goal=specification,
            mappings=result.success_criteria_mappings,
            max_nodes=request.planning_policy.max_nodes,
        )
        validation_ms = (perf_counter() - validation_started) * 1000
        execution_snapshot = ExecutionPlanSnapshotFactory(validator).create(
            result, self.snapshot, goal=specification,
            mappings=result.success_criteria_mappings,
            max_nodes=request.planning_policy.max_nodes,
        )
        execution = self.executor.execute(
            result.graph, execution_snapshot, report,
            correlation_id=correlation_id,
            goal=specification,
            success_criteria_mappings=result.success_criteria_mappings,
            planner_duration_ms=result.diagnostics.planner_duration_ms,
            observed_timings_ms={
                "goalRoutingMs": None,
                "graphValidationMs": validation_ms,
                "memorySearchMs": assistance.trace.search_latency_ms,
                "runtimePrefixMs": (perf_counter() - wall_started) * 1000,
            },
            binding_context={"context_slots": {
                key: slot.value for key, slot in specification.context.slots.items()
            }},
        )
        if execution.summary is not None:
            self.memory_assistant.record_used_hints(
                result, assistance.hints,
                succeeded=execution.summary.outcome.value == "Succeeded",
                correlation_id=correlation_id,
            )
        attempts = tuple(
            attempt for node in execution.session.node_records.values()
            for attempt in node.attempt_history
        )
        return {
            "turn": turn,
            "result": result,
            "execution": execution,
            "snapshot": execution_snapshot,
            "validation_report": report,
            "goal": specification,
            "wall_ms": (perf_counter() - wall_started) * 1000,
            "memory_search_ms": assistance.trace.search_latency_ms,
            "provider_ms": sum(item.duration_seconds for item in attempts) * 1000,
            "projection_ms": max(self.projection_delays_ms or (0,)),
        }


class TestV15ReleaseCandidateGate(unittest.TestCase):
    def test_runtime_coordinator_exposes_fail_open_timing_contract(self):
        platform = V15PlatformGate(correlation_id="v1.5-rc-timing")
        coordinator = NativePlanningCoordinator(
            platform.snapshot,
            planner=platform.planner,
            native_execution_enabled=True,
            graph_executor=platform.executor,
            memory_assistant=platform.memory_assistant,
        )
        outcome = coordinator.plan(
            GOAL_TEXT,
            user_id="rc-user",
            conversation_id="v1.5-rc-timing",
            session_id="v1.5-rc-timing",
            turn_id="v1.5-rc-timing-1",
        )
        summary = outcome.execution_result.summary
        observed = summary.to_dict()
        for key in (
            "goalRoutingMs", "graphValidationMs", "memorySearchMs",
            "plannerDurationMs", "providerMs", "executionMs",
            "verificationDurationSeconds", "memoryPersistMs",
            "artifactPersistMs", "totalWallMs",
        ):
            self.assertIsNotNone(observed[key], key)
            self.assertGreaterEqual(observed[key], 0, key)
        self.assertGreaterEqual(
            platform.projection_handler.latency_ms_by_correlation[
                "v1.5-rc-timing"
            ],
            0,
        )

    def test_cold_start_to_memory_reuse_platform_chain(self):
        platform = V15PlatformGate()
        first = platform.run(1)
        second = platform.run(2)

        self.assertEqual("Succeeded", first["execution"].summary.outcome.value)
        self.assertEqual(0, len(first["result"].memory_trace.candidate_ids))
        self.assertGreaterEqual(len(platform.artifact_repository.list()), 2)
        self.assertEqual(2, platform.analytics.current().total_goals)
        self.assertEqual(2, len(platform.projection_repository.recent_sessions()))
        self.assertGreaterEqual(len(second["result"].memory_trace.candidate_ids), 1)
        self.assertGreaterEqual(len(second["result"].memory_trace.planner_used_hints), 1)
        self.assertTrue(all(value >= 0 for value in (
            second["wall_ms"], second["memory_search_ms"],
            second["provider_ms"], second["projection_ms"],
            second["execution"].summary.verification_duration_seconds,
        )))
        self.assertTrue(all(
            item.correlation_id == "v1.5-rc-platform"
            for item in platform.events
            if item.event_type.startswith(("runtime.execution.", "runtime.planning."))
        ))

    def test_permission_gate_stops_external_change(self):
        platform = V15PlatformGate(permission=False)
        result = platform.run(1)
        self.assertTrue(result["execution"].requires_permission)
        self.assertEqual(0, platform.provider_calls)

        rejected = platform.executor.execute(
            result["result"].graph,
            result["snapshot"],
            result["validation_report"],
            rejected_node_ids=result["execution"].pending_node_ids,
            session=result["execution"].session,
            correlation_id=platform.correlation_id,
            goal=result["goal"],
            success_criteria_mappings=(
                result["result"].success_criteria_mappings
            ),
        )
        self.assertEqual("PermissionDenied", rejected.summary.outcome.value)
        self.assertEqual(0, platform.provider_calls)
        self.assertEqual(1, platform.analytics.current().total_goals)
        view = platform.projection_repository.get_session(
            rejected.session.session_id
        )
        self.assertEqual("Failed", view.status)
        self.assertTrue(any(
            item.event_type == "permission_denied"
            for item in rejected.session.timeline
        ))
        record = platform.memory_repository.get_by_execution(
            rejected.session.session_id
        )
        permission_entries = [
            item for item in record.histories
            if item.history_type.value == "Permission"
        ]
        self.assertEqual(["requested", "denied"], [
            item.status for item in permission_entries
        ])

    def test_retry_gate_recovers_transient_provider_failure(self):
        result = run_reliability_smoke("retry")
        self.assertEqual("Succeeded", result["outcome"])
        self.assertEqual(2, result["attemptCount"])
        self.assertEqual(1, result["retryCount"])
        self.assertEqual(1, len(set(result["idempotencyKeys"])))

    def test_retry_failure_chain_reaches_dashboard_and_analytics(self):
        bus = InMemoryEventBus()
        projection_repository = InMemoryDashboardProjectionRepository()
        projection = DashboardProjectionEngine(projection_repository)
        analytics = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        bus.subscribe("*", SafeDashboardProjectionHandler(projection).handle_event)
        bus.subscribe("*", SafeRuntimeAnalyticsHandler(analytics).handle_event)

        result = run_reliability_smoke("retry", event_bus=bus)
        self.assertEqual("Succeeded", result["outcome"])
        metrics = analytics.current()
        self.assertEqual(1, metrics.total_goals)
        self.assertEqual(1, metrics.total_retries)
        session = projection_repository.get_session(result["sessionId"])
        self.assertIsNotNone(session)
        event_types = [item.event_type for item in session.timeline]
        self.assertIn("runtime.execution.verification_failed", event_types)
        self.assertIn("runtime.execution.retry_scheduled", event_types)
        self.assertIn("runtime.execution.retry_completed", event_types)
        self.assertEqual("Completed", session.status)

    def test_promoted_stale_memory_remains_blocked(self):
        platform = V15PlatformGate()
        first = platform.run(1)
        record = platform.memory_repository.get_by_execution(
            first["execution"].session.session_id
        )
        for _ in range(3):
            platform.memory.lifecycle.record_use(
                record.record_id, revalidation_passed=True, succeeded=True
            )
        self.assertEqual(
            MemoryLifecycleState.PROMOTED,
            platform.memory_repository.get_lifecycle(record.record_id).lifecycle_state,
        )
        empty_snapshot = type(platform.snapshot).create(())
        assistance = platform.memory_assistant.prepare(
            goal(GOAL_TEXT, "calendar", time_value="15:00:00"), empty_snapshot,
            session_id="v1.5-rc-platform", user_id="rc-user",
        )
        self.assertEqual((), assistance.hints)
        self.assertGreaterEqual(len(assistance.trace.rejected_candidate_ids), 1)

    def test_restart_restores_platform_state_and_reuses_memory(self):
        database = Path.cwd() / f".v15-rc-restart-{uuid4().hex}.db"
        try:

            def platform():
                return V15PlatformGate(
                    memory_repository=SQLiteExecutionMemoryRepository(database),
                    artifact_repository=SQLiteArtifactRepository(database),
                    projection_repository=SQLiteDashboardProjectionRepository(database),
                    analytics_repository=SQLiteAnalyticsRepository(database),
                    correlation_id="v1.5-rc-restart",
                )

            before = platform()
            cold = before.run(1)
            self.assertEqual("Succeeded", cold["execution"].summary.outcome.value)
            execution_id = cold["execution"].session.session_id
            artifact_ids = {
                item.artifact_id for item in before.artifact_repository.list()
            }

            # A new object graph simulates process restart; no in-memory
            # repository or projection instance is reused.
            after = platform()
            self.assertIsNotNone(
                after.memory_repository.get_by_execution(execution_id)
            )
            self.assertEqual(
                artifact_ids,
                {item.artifact_id for item in after.artifact_repository.list()},
            )
            self.assertGreaterEqual(after.analytics.current().total_goals, 1)
            self.assertTrue(after.projection_repository.recent_sessions())

            warm = after.run(2)
            self.assertEqual("Succeeded", warm["execution"].summary.outcome.value)
            self.assertGreaterEqual(
                len(warm["result"].memory_trace.planner_used_hints), 1
            )
        finally:
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(f"{database}{suffix}")
                if candidate.exists():
                    candidate.unlink()


if __name__ == "__main__":
    unittest.main()
