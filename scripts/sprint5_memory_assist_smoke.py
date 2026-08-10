"""Deterministic Text Runtime smoke for v1.5 Sprint 5 Memory Assist.

Runs Memory Hit, Miss, and stale/unsafe-memory scenarios through the real
Goal Parser -> NativePlanningCoordinator -> HybridPlanner -> GraphExecutor
path while projecting EventBus observations into Dashboard and Analytics.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis.abilities.operations import CapabilityOperationMetadata
from jarvis.capability_planning import (
    CapabilityRegistryAdapter,
    HybridPlanner,
    NativePlanningCoordinator,
)
from jarvis.core.events import InMemoryEventBus
from jarvis.dashboard import (
    DashboardProjectionEngine,
    InMemoryDashboardProjectionRepository,
    SafeDashboardProjectionHandler,
)
from jarvis.execution_memory import (
    CURRENT_EXECUTION_MEMORY_SCHEMA_VERSION,
    CURRENT_EXECUTION_SUMMARY_VERSION,
    ExecutionMemoryRecord,
    ExecutionMemoryService,
    HistoryEntry,
    HistoryType,
    InMemoryExecutionMemoryRepository,
    MemoryConfidence,
    MemoryFactType,
    MemoryProvenance,
    MemoryRetentionPolicy,
    PlannerMemoryAssistant,
    RetentionClass,
    SessionReplayReference,
)
from jarvis.graph_execution import CapabilityExecutionAdapter, GraphExecutor
from jarvis.goals import GoalParser
from jarvis.runtime.intent import IntentParseResult, StructuredIntent
from jarvis.runtime_analytics import (
    InMemoryAnalyticsRepository,
    RuntimeAnalyticsAggregator,
    SafeRuntimeAnalyticsHandler,
)


class Registry:
    def list_operations(self):
        return [
            operation("weather", "query"),
            operation("calendar", "list"),
            operation("contacts", "get"),
            operation("reminder", "create", "confirm_required"),
        ]


class TextSmokeIntentParser:
    def parse(self, text, context):
        return IntentParseResult(
            success=True,
            source="rule",
            confidence=0.95,
            intents=(
                StructuredIntent(
                    "calendar.list", "calendar", "list",
                    parameters={"date": "tomorrow", "time_range": "afternoon"},
                    confidence=0.95,
                ),
                StructuredIntent(
                    "system.summarize", "system", "summarize",
                    confidence=0.95, depends_on=0,
                ),
            ),
        )


def operation(capability, action, permission="safe"):
    return CapabilityOperationMetadata(
        capability=capability,
        operation=action,
        permission=permission,
        availability="ONLINE",
        health_reason="NONE",
    )


def memory_record(*capabilities, signature, outcome="Succeeded"):
    execution_id = f"seed-{uuid4()}"
    histories = [
        HistoryEntry(HistoryType.GOAL, "Completed"),
        HistoryEntry(HistoryType.EXECUTION, outcome),
        *(
            HistoryEntry(
                HistoryType.VERIFICATION,
                "Passed",
                node_id=f"node-{index}",
                capability_id=capability,
            )
            for index, capability in enumerate(capabilities, 1)
        ),
    ]
    return ExecutionMemoryRecord(
        CURRENT_EXECUTION_MEMORY_SCHEMA_VERSION,
        CURRENT_EXECUTION_SUMMARY_VERSION,
        f"memory-{uuid4()}",
        execution_id,
        f"goal-{uuid4()}",
        f"session-{uuid4()}",
        "snapshot-seed",
        "graph-seed",
        signature,
        outcome,
        f"hash-{uuid4()}",
        tuple(histories),
        SessionReplayReference(
            execution_id, (0, 1), "journal://seed", False,
            RetentionClass.STANDARD,
        ),
        MemoryProvenance(
            MemoryFactType.SYSTEM_OBSERVED,
            execution_id,
            generated_at=datetime.now(timezone.utc),
        ),
        MemoryConfidence(1.0, 0.0, "Passed"),
        RetentionClass.STANDARD,
        MemoryRetentionPolicy(),
        tags=tuple(capability.split(".", 1)[0] for capability in capabilities),
    )


def environment(records):
    bus = InMemoryEventBus()
    memory_repository = InMemoryExecutionMemoryRepository()
    for record in records:
        memory_repository.add(record)
    memory = ExecutionMemoryService(memory_repository)
    dashboard_repository = InMemoryDashboardProjectionRepository()
    dashboard = DashboardProjectionEngine(dashboard_repository)
    analytics = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
    bus.subscribe("*", SafeDashboardProjectionHandler(dashboard).handle_event)
    bus.subscribe("*", SafeRuntimeAnalyticsHandler(analytics).handle_event)
    snapshot = CapabilityRegistryAdapter().create_snapshot(Registry())
    executor = GraphExecutor(
        CapabilityExecutionAdapter(
            handlers={
                "calendar.search_events": lambda _: {
                    "events": [
                        {"id": "event-current", "title": "Current schedule"}
                    ]
                },
                "contacts.search": lambda _: {
                    "contacts": [
                        {"id": "contact-current", "name": "Aya"}
                    ]
                },
                "weather.get_forecast": lambda _: {
                    "forecast": {"condition": "clear", "rainProbability": 0}
                },
                "reminder.create": lambda values: {
                    "reminder": {"id": "reminder-current", **values}
                },
            }
        ),
        event_bus=bus,
        execution_memory=memory,
    )
    coordinator = NativePlanningCoordinator(
        snapshot,
        planner=HybridPlanner(),
        native_execution_enabled=True,
        graph_executor=executor,
        memory_assistant=PlannerMemoryAssistant(memory, event_bus=bus),
        user_preferences={"location": "서울"},
        goal_parser=GoalParser(intent_parser=TextSmokeIntentParser()),
    )
    return coordinator, dashboard, analytics


def run_case(name, text, records, expected):
    coordinator, dashboard, analytics = environment(records)
    outcome = coordinator.plan(
        text,
        user_id="smoke-user",
        conversation_id=f"smoke-{name}",
        session_id=f"smoke-{name}",
        turn_id="turn-1",
    )
    if outcome is None:
        raise AssertionError(f"{name}: request unexpectedly used Direct route")
    trace = outcome.result.memory_trace
    assist = dashboard.statistics()["memoryAssist"]
    execution = outcome.execution_result
    actual = {
        "case": name,
        "plannerStatus": outcome.result.status.value,
        "executionOutcome": (
            execution.summary.outcome.value if execution and execution.summary else ""
        ),
        "candidates": len(trace.candidate_ids),
        "selected": len(trace.selected_hint_ids),
        "used": len(trace.planner_used_hints),
        "rejected": len(trace.rejected_candidate_ids),
        "revalidationPassed": sum(item.passed for item in trace.revalidation_results),
        "revalidationFailed": sum(
            not item.passed and not item.deferred
            for item in trace.revalidation_results
        ),
        "dashboard": assist,
        "analytics": {
            "searches": analytics.current().memory_searches,
            "candidates": analytics.current().memory_candidates,
            "selected": analytics.current().memory_hints_selected,
            "used": analytics.current().memory_hints_used,
            "revalidationFailures": analytics.current().memory_revalidation_failures,
        },
    }
    for key, value in expected.items():
        if actual[key] != value:
            raise AssertionError(
                f"{name}: expected {key}={value!r}, got {actual[key]!r}"
            )
    print(json.dumps(actual, ensure_ascii=False, sort_keys=True))
    return actual


def main():
    hit = run_case(
        "memory-hit",
        "내일 오후 일정을 찾아서 요약해줘.",
        [memory_record("calendar.search_events", signature="calendar calendar.search_events")],
        {"plannerStatus": "Planned", "executionOutcome": "Succeeded", "selected": 1, "used": 1, "rejected": 0},
    )
    miss = run_case(
        "memory-miss",
        "내일 오후 일정을 찾아서 요약해줘.",
        [],
        {"plannerStatus": "Planned", "executionOutcome": "Succeeded", "candidates": 0, "selected": 0, "used": 0},
    )
    stale = run_case(
        "stale-unsafe",
        "내일 오후 일정을 찾아서 요약해줘.",
        [
            memory_record(
                "calendar.search_events",
                "legacy.calendar.fast_search",
                signature="calendar calendar.search_events legacy.calendar.fast_search",
            )
        ],
        {"plannerStatus": "Planned", "executionOutcome": "Succeeded", "selected": 0, "used": 0, "rejected": 1, "revalidationFailed": 1},
    )
    print(json.dumps({"status": "PASS", "cases": [hit["case"], miss["case"], stale["case"]]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
