import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen

from jarvis.core.events import BaseEvent
from jarvis.dashboard import DashboardBackend, ObservabilityHub
from jarvis.graph_execution import ExecutionOutcome, ExecutionSummary
from jarvis.graph_execution.reliability import VerificationStatus
from jarvis.runtime_analytics import (
    FailureCategory,
    InMemoryAnalyticsRepository,
    RuntimeAnalyticsAggregator,
    SafeRuntimeAnalyticsHandler,
    SQLiteAnalyticsRepository,
    metrics_to_dict,
    runtime_grade,
)
from jarvis.runtime_analytics.handler import event_occurred_at


def summary(
    session_id="s1", *, outcome=ExecutionOutcome.SUCCEEDED,
    duration=2.4, retries=0, verification_failures=0,
    provider="weather", provider_success=True,
    provider_duration=0.2, error_category="None",
):
    provider_metric = {
        "nodeId": "weather", "providerName": provider,
        "success": provider_success, "durationSeconds": provider_duration,
        "errorCategory": error_category,
    }
    return ExecutionSummary(
        session_id, "snapshot-1", duration, ("weather",), (),
        (() if outcome == ExecutionOutcome.SUCCEEDED else ("weather",)),
        0.0, 1, ({"artifactId": "a1"},), "hash-1",
        outcome=outcome, retry_count=retries,
        verification_failures=verification_failures,
        goal_verification_status=(
            VerificationStatus.PASSED
            if outcome == ExecutionOutcome.SUCCEEDED
            else VerificationStatus.FAILED
        ),
        planner_duration_ms=120,
        verification_duration_seconds=0.15,
        memory_duration_seconds=0.04,
        artifact_duration_seconds=0.02,
        memory_created=1,
        permission_requests=1,
        provider_metrics=(provider_metric,),
        ability_metrics=({**provider_metric, "ability": "weather.get_forecast"},),
    )


class Event:
    def __init__(self, event_type, payload):
        self.event_type = event_type
        self.payload = payload
        self.occurred_at = datetime.now(timezone.utc)


class TestRuntimeAnalytics(unittest.TestCase):
    def test_legacy_local_event_timestamp_keeps_its_local_day(self):
        local_wall_time = datetime(2026, 10, 3, 3, 0)
        event = BaseEvent(
            "runtime.execution.session_completed", "runtime", "naive-local",
            occurred_at=local_wall_time.isoformat(),
            payload={"execution_summary": summary("naive-local").to_dict()},
        )
        normalized = event_occurred_at(event)
        self.assertIsNotNone(normalized.tzinfo)
        self.assertEqual(local_wall_time.astimezone(timezone.utc), normalized.astimezone(timezone.utc))

        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        SafeRuntimeAnalyticsHandler(aggregator).handle_event(event)
        self.assertEqual(1, aggregator.current(normalized).total_goals)

    def test_memory_assist_metrics_are_observational(self):
        repository = InMemoryAnalyticsRepository()
        aggregator = RuntimeAnalyticsAggregator(repository)

        aggregator.record_memory_assist(
            "runtime.planning.memory_search_started", {}
        )
        aggregator.record_memory_assist(
            "runtime.planning.memory_search_completed",
            {
                "searchLatencyMs": 14,
                "candidateCount": 8,
                "selectedHintCount": 2,
                "revalidationFailed": 1,
            },
        )
        aggregator.record_memory_assist(
            "runtime.planning.memory_hints_used", {"usedHintCount": 1}
        )

        metrics = aggregator.current()
        self.assertEqual(1, metrics.memory_searches)
        self.assertEqual(8, metrics.memory_candidates)
        self.assertEqual(2, metrics.memory_hints_selected)
        self.assertEqual(1, metrics.memory_hints_used)
        self.assertEqual(14, metrics.avg_memory_search_latency_ms)

    def test_execution_summary_round_trip_preserves_analytics_fields(self):
        original = summary()
        restored = ExecutionSummary.from_dict(original.to_dict())
        self.assertEqual(120, restored.planner_duration_ms)
        self.assertEqual(1, restored.memory_created)
        self.assertEqual("weather", restored.provider_metrics[0]["providerName"])

    def test_incremental_aggregation_and_idempotency(self):
        repository = InMemoryAnalyticsRepository()
        aggregator = RuntimeAnalyticsAggregator(repository)
        first = aggregator.record(summary())
        duplicate = aggregator.record(summary())
        self.assertEqual(1, first.total_goals)
        self.assertEqual(1, duplicate.total_goals)
        self.assertEqual(1, first.success_goals)
        self.assertEqual(1, first.memory_created)
        self.assertEqual(1, first.artifacts_created)
        self.assertEqual(1, first.permissions_requested)
        self.assertEqual(1, first.providers["weather"].calls)
        self.assertEqual(1, first.abilities["weather.get_forecast"].executions)

    def test_failure_classification(self):
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        result = aggregator.record(summary(
            outcome=ExecutionOutcome.RETRY_EXHAUSTED,
            provider_success=False, error_category="Timeout",
        ))
        self.assertEqual(1, result.failed_goals)
        self.assertEqual(1, result.failures[FailureCategory.TIMEOUT.value])
        self.assertLess(result.reliability_score, 100)

    def test_permission_and_verification_failures_are_distinct(self):
        permission = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository()).record(
            summary(outcome=ExecutionOutcome.PERMISSION_DENIED)
        )
        verification = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository()).record(
            summary(outcome=ExecutionOutcome.VERIFICATION_FAILED, verification_failures=1)
        )
        self.assertIn("Permission", permission.failures)
        self.assertIn("Verification", verification.failures)

    def test_planner_and_memory_persist_failures_are_classified(self):
        planner = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository()).record(
            summary(outcome=ExecutionOutcome.FAILED, provider_success=False,
                    error_category="Planner")
        )
        memory = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository()).record(
            summary(outcome=ExecutionOutcome.FAILED, provider_success=False,
                    error_category="MemoryPersist")
        )
        self.assertIn("Planner", planner.failures)
        self.assertIn("MemoryPersist", memory.failures)

    def test_performance_budget_and_bottleneck(self):
        metrics = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository()).record(
            summary(provider_duration=1.84)
        )
        self.assertIn("weather", metrics.budget_warnings)
        self.assertEqual("Execution", metrics.bottleneck)
        self.assertLess(metrics.runtime_score, 100)

    def test_runtime_score_and_deterministic_trend_signals(self):
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        day = datetime(2026, 8, 1, tzinfo=timezone.utc)
        aggregator.record(summary("s-day-1", provider_duration=.2), occurred_at=day)
        aggregator.record(
            summary("s-day-2", provider_duration=.4),
            occurred_at=day + timedelta(days=1),
        )
        overview = metrics_to_dict(aggregator.current(day + timedelta(days=1)))
        signals = aggregator.trend_signals()
        self.assertIn("runtimeScore", overview)
        self.assertEqual("weather", signals[0]["subject"])
        self.assertEqual("Increasing", signals[0]["direction"])
        self.assertEqual(100.0, signals[0]["changePercent"])

    def test_runtime_grade_boundaries_and_daily_report(self):
        self.assertEqual(("A+", "Excellent"), (runtime_grade(98).grade, runtime_grade(98).label))
        self.assertEqual("A", runtime_grade(92).grade)
        self.assertEqual("B", runtime_grade(84).grade)
        self.assertEqual("C", runtime_grade(73).grade)
        self.assertEqual("D", runtime_grade(61).grade)
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        aggregator.record(summary())
        report = aggregator.daily_report()
        self.assertEqual(1, report.total_goals)
        self.assertEqual("weather", report.top_provider)
        self.assertEqual("weather.get_forecast", report.top_ability)

    def test_weekly_and_monthly_reviews_use_snapshot_rollups(self):
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        day = datetime(2026, 7, 27, tzinfo=timezone.utc)
        aggregator.record(summary("week-1", duration=4, provider_duration=.6), occurred_at=day)
        aggregator.record(summary("week-2", duration=2, provider_duration=.3), occurred_at=day + timedelta(days=7))
        aggregator.record(
            summary("week-2-failure", outcome=ExecutionOutcome.FAILED,
                    provider_success=False, provider_duration=.5),
            occurred_at=day + timedelta(days=8),
        )
        weekly = aggregator.periodic_review("weekly", "2026-W32")
        monthly = aggregator.periodic_review("monthly", "2026-08")
        self.assertEqual(2, weekly.total_goals)
        self.assertEqual("Execution", weekly.biggest_improvement)
        self.assertLess(weekly.improvement_percent, 0)
        self.assertEqual("2026-08-03", monthly.best_day)
        self.assertEqual("2026-08-04", monthly.worst_day)
        self.assertEqual("weather", monthly.top_provider)

    def test_runtime_achievements_are_stable_and_track_progress(self):
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        day = datetime(2026, 8, 1, tzinfo=timezone.utc)
        for index in range(7):
            aggregator.record(summary(f"streak-{index}"), occurred_at=day + timedelta(days=index))
        achievements = {item.achievement_id: item for item in aggregator.achievements()}
        self.assertTrue(achievements["failure-free-7"].unlocked)
        self.assertEqual("2026-08-07", achievements["failure-free-7"].unlocked_at)
        self.assertTrue(achievements["zero-retry-day"].unlocked)
        self.assertFalse(achievements["goals-100"].unlocked)
        self.assertEqual(7, achievements["goals-100"].progress)

    def test_sqlite_migration_snapshot_and_duplicate_recovery(self):
        path = Path(__file__).with_name(".runtime_analytics_test.sqlite3")
        sidecars = [path, Path(str(path) + "-wal"), Path(str(path) + "-shm")]
        for item in sidecars:
            item.unlink(missing_ok=True)
        try:
            first = RuntimeAnalyticsAggregator(SQLiteAnalyticsRepository(path))
            first.record(summary())
            restored = RuntimeAnalyticsAggregator(SQLiteAnalyticsRepository(path))
            duplicate = restored.record(summary())
            self.assertEqual(1, duplicate.total_goals)
            self.assertEqual(1, len(restored.trends()))
            self.assertEqual(1, restored.repository.list_snapshots("Weekly")[0].total_goals)
            self.assertEqual(1, restored.repository.list_snapshots("Monthly")[0].total_goals)
        finally:
            for item in sidecars:
                item.unlink(missing_ok=True)

    def test_safe_handler_ignores_other_events_and_contains_failure(self):
        class BrokenRepository(InMemoryAnalyticsRepository):
            def add_sample(self, session_id):
                raise RuntimeError("storage offline")

        failures = []
        aggregator = RuntimeAnalyticsAggregator(BrokenRepository())
        handler = SafeRuntimeAnalyticsHandler(aggregator, on_failure=failures.append)
        self.assertIsNone(handler.handle_event(Event("node_started", {})))
        self.assertIsNone(handler.handle_event(Event(
            "runtime.execution.session_completed",
            {"execution_summary": summary().to_dict()},
        )))
        self.assertEqual(["RuntimeError"], failures)
        self.assertEqual(1, aggregator.health.aggregation_failures)

    def test_direct_task_completed_is_adapted_to_execution_summary(self):
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        handler = SafeRuntimeAnalyticsHandler(aggregator)
        handler.handle_event(Event("TaskCompleted", {
            "session_id": "direct-1", "task_id": "direct-1",
            "new_state": "SUCCESS", "duration_ms": 1280,
            "retry_count": 0, "completed_steps": [1], "failed_steps": [],
            "step_records": [{
                "step_index": 1, "tool_name": "calendar", "action": "list",
                "status": "SUCCESS", "attempts": 1, "duration_ms": 1180,
                "provider": "google", "failure_reason": "",
            }],
        }))
        metrics = aggregator.current()
        self.assertEqual(1, metrics.total_goals)
        self.assertEqual(1, metrics.providers["google"].calls)
        self.assertEqual(1, metrics.abilities["calendar"].executions)

    def test_direct_summary_preserves_origin_without_fake_graph_or_verification(self):
        from jarvis.runtime_analytics.handler import legacy_execution_summary

        adapted = legacy_execution_summary({
            "session_id": "direct-origin",
            "new_state": "SUCCESS",
            "duration_ms": 10,
            "step_records": [{
                "step_index": 1,
                "tool_name": "weather",
                "status": "SUCCESS",
                "duration_ms": 10,
                "provider": "",
            }],
        })

        self.assertEqual("DIRECT", adapted.execution_mode)
        self.assertEqual("NONE", adapted.graph_origin)
        self.assertEqual("LEGACY_TASK_ADAPTER", adapted.projection_source)
        self.assertEqual("", adapted.snapshot_id)
        self.assertEqual("", adapted.final_graph_id)
        self.assertEqual("Skipped", adapted.goal_verification_status.value)
        self.assertEqual(0, adapted.provider_calls)
        self.assertEqual((), adapted.provider_metrics)

    def test_no_execution_data_has_no_score_or_grade(self):
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        metrics = aggregator.current()
        report = aggregator.daily_report()

        self.assertIsNone(metrics.runtime_score)
        self.assertIsNone(metrics.reliability_score)
        self.assertIsNone(report.runtime_score)
        self.assertIsNone(report.runtime_grade)

    def test_dashboard_analytics_api(self):
        aggregator = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
        aggregator.record(summary())
        backend = DashboardBackend(
            ObservabilityHub(), analytics_aggregator=aggregator, port=0,
        ).start()
        try:
            def get(path):
                with urlopen(backend.url + path, timeout=2) as response:
                    return json.loads(response.read().decode("utf-8"))

            self.assertEqual(1, get("/api/analytics/overview")["totalGoals"])
            self.assertEqual("weather", get("/api/analytics/providers")[0]["providerName"])
            self.assertEqual(1, len(get("/api/analytics/trends?days=7")))
            self.assertEqual([], get("/api/analytics/signals?days=7"))
            self.assertEqual("weather", get("/api/analytics/report")["topProvider"])
            self.assertEqual("Weekly", get("/api/analytics/review?period=weekly")["period"])
            self.assertEqual("Monthly", get("/api/analytics/review?period=monthly")["period"])
            self.assertEqual(5, len(get("/api/analytics/achievements")))
            self.assertTrue(get("/api/analytics/health")["healthy"])
        finally:
            backend.stop()

    def test_dashboard_contract_contains_analytics_view(self):
        root = Path(__file__).parents[1] / "jarvis" / "dashboard" / "static"
        html = (root / "index.html").read_text(encoding="utf-8")
        script = (root / "app.js").read_text(encoding="utf-8")
        self.assertIn('data-view="analytics"', html)
        self.assertIn('id="analytics-summary"', html)
        self.assertIn('id="ops-runtime-score"', html)
        self.assertIn('id="home-system-health"', html)
        self.assertIn('id="home-top-provider"', html)
        self.assertIn('id="home-top-ability"', html)
        self.assertIn('id="analytics-signals"', html)
        self.assertIn('id="daily-runtime-report"', html)
        self.assertIn('id="weekly-runtime-review"', html)
        self.assertIn('id="monthly-runtime-review"', html)
        self.assertIn('id="runtime-achievements"', html)
        self.assertIn("function renderAnalytics", script)
        self.assertIn("function renderSystemHealth", script)
        self.assertIn("/api/analytics/overview", script)


if __name__ == "__main__":
    unittest.main()
