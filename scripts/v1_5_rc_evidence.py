"""Human-readable evidence for the three critical v1.5 RC chains."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.artifacts import SQLiteArtifactRepository
from jarvis.capability_planning import NativePlanningCoordinator
from jarvis.core.events import InMemoryEventBus
from jarvis.dashboard import (
    DashboardProjectionEngine,
    InMemoryDashboardProjectionRepository,
    SafeDashboardProjectionHandler,
)
from jarvis.dashboard.projection_repository import SQLiteDashboardProjectionRepository
from jarvis.execution_memory import SQLiteExecutionMemoryRepository
from jarvis.runtime_analytics import (
    InMemoryAnalyticsRepository,
    RuntimeAnalyticsAggregator,
    SafeRuntimeAnalyticsHandler,
    SQLiteAnalyticsRepository,
)
from scripts.sprint5_runtime_smoke import run as reliability_run
from tests.test_v15_release_candidate_gate import GOAL_TEXT, V15PlatformGate


def memory_evidence():
    platform = V15PlatformGate(correlation_id="v1.5-rc-memory-chain")
    cold = platform.run(1)
    warm = platform.run(2)
    event_chain = [
        event.event_type for event in platform.events
        if event.correlation_id == "v1.5-rc-memory-chain" and event.event_type in {
            "runtime.planning.memory_search_started",
            "runtime.planning.memory_search_completed",
            "runtime.planning.memory_hints_used",
            "runtime.execution.snapshot_verified",
            "runtime.execution.session_created",
            "runtime.execution.goal_verification_completed",
            "runtime.execution.memory_saved",
            "runtime.execution.session_completed",
        }
    ]
    return {
        "correlationId": "v1.5-rc-memory-chain",
        "cold": {
            "sessionId": cold["execution"].session.session_id,
            "graphId": cold["result"].graph.graph_id,
            "candidates": len(cold["result"].memory_trace.candidate_ids),
            "outcome": cold["execution"].summary.outcome.value,
        },
        "warm": {
            "sessionId": warm["execution"].session.session_id,
            "graphId": warm["result"].graph.graph_id,
            "candidates": len(warm["result"].memory_trace.candidate_ids),
            "selected": len(warm["result"].memory_trace.selected_hint_ids),
            "used": len(warm["result"].memory_trace.planner_used_hints),
            "outcome": warm["execution"].summary.outcome.value,
        },
        "newGraph": cold["result"].graph.graph_id != warm["result"].graph.graph_id,
        "eventChain": event_chain,
    }


def failure_evidence():
    bus = InMemoryEventBus()
    repository = InMemoryDashboardProjectionRepository()
    projection = DashboardProjectionEngine(repository)
    analytics = RuntimeAnalyticsAggregator(InMemoryAnalyticsRepository())
    bus.subscribe("*", SafeDashboardProjectionHandler(projection).handle_event)
    bus.subscribe("*", SafeRuntimeAnalyticsHandler(analytics).handle_event)
    result = reliability_run("retry", event_bus=bus)
    session = repository.get_session(result["sessionId"])
    interesting = {
        "runtime.execution.verification_failed",
        "runtime.execution.retry_scheduled",
        "runtime.execution.retry_started",
        "runtime.execution.verification_passed",
        "runtime.execution.retry_completed",
        "runtime.execution.session_completed",
    }
    return {
        "correlationId": "sprint5-smoke",
        "sessionId": result["sessionId"],
        "outcome": result["outcome"],
        "attemptCount": result["attemptCount"],
        "retryCount": result["retryCount"],
        "sameIdempotencyKey": len(set(result["idempotencyKeys"])) == 1,
        "analytics": {
            "goals": analytics.current().total_goals,
            "retries": analytics.current().total_retries,
        },
        "dashboardStatus": session.status,
        "eventChain": [
            item.event_type for item in session.timeline
            if item.event_type in interesting
        ],
    }


def restart_evidence():
    database = PROJECT_ROOT / f".v15-rc-evidence-{uuid4().hex}.db"

    def platform():
        return V15PlatformGate(
            memory_repository=SQLiteExecutionMemoryRepository(database),
            artifact_repository=SQLiteArtifactRepository(database),
            projection_repository=SQLiteDashboardProjectionRepository(database),
            analytics_repository=SQLiteAnalyticsRepository(database),
            correlation_id="v1.5-rc-restart",
        )

    try:
        before = platform()
        cold = before.run(1)
        cold_session = cold["execution"].session.session_id
        cold_artifacts = {
            item.artifact_id for item in before.artifact_repository.list()
        }
        after = platform()
        restored = {
            "memory": after.memory_repository.get_by_execution(cold_session) is not None,
            "artifacts": cold_artifacts == {
                item.artifact_id for item in after.artifact_repository.list()
            },
            "analyticsGoals": after.analytics.current().total_goals,
            "dashboardSessions": len(after.projection_repository.recent_sessions()),
        }
        warm = after.run(2)
        return {
            "databaseReopened": True,
            "coldSessionId": cold_session,
            "restored": restored,
            "warmSessionId": warm["execution"].session.session_id,
            "warmHintUsed": len(warm["result"].memory_trace.planner_used_hints),
            "warmOutcome": warm["execution"].summary.outcome.value,
        }
    finally:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{database}{suffix}")
            if candidate.exists():
                candidate.unlink()


def blocker_fix_evidence():
    permission = V15PlatformGate(
        permission=False, correlation_id="v1.5-rc-permission-denied"
    )
    waiting = permission.run(1)
    denied = permission.executor.execute(
        waiting["result"].graph,
        waiting["snapshot"],
        waiting["validation_report"],
        rejected_node_ids=waiting["execution"].pending_node_ids,
        session=waiting["execution"].session,
        correlation_id=permission.correlation_id,
        goal=waiting["goal"],
        success_criteria_mappings=waiting["result"].success_criteria_mappings,
    )

    timing = V15PlatformGate(correlation_id="v1.5-rc-timing")
    coordinator = NativePlanningCoordinator(
        timing.snapshot,
        planner=timing.planner,
        native_execution_enabled=True,
        graph_executor=timing.executor,
        memory_assistant=timing.memory_assistant,
    )
    timed = coordinator.plan(
        GOAL_TEXT,
        user_id="rc-user",
        conversation_id="v1.5-rc-timing",
        session_id="v1.5-rc-timing",
        turn_id="v1.5-rc-timing-1",
    )
    summary = timed.execution_result.summary.to_dict()
    return {
        "permission": {
            "outcome": denied.summary.outcome.value,
            "providerCalls": permission.provider_calls,
            "analyticsGoals": permission.analytics.current().total_goals,
            "dashboardStatus": permission.projection_repository.get_session(
                denied.session.session_id
            ).status,
            "timeline": [
                item.event_type for item in denied.session.timeline
                if item.event_type in {
                    "permission_required", "permission_denied", "session_failed"
                }
            ],
        },
        "timingsMs": {
            "goalRoutingMs": summary["goalRoutingMs"],
            "graphValidationMs": summary["graphValidationMs"],
            "memorySearchMs": summary["memorySearchMs"],
            "plannerMs": summary["plannerDurationMs"],
            "providerMs": summary["providerMs"],
            "executionMs": summary["executionMs"],
            "verificationMs": summary["verificationDurationSeconds"] * 1000,
            "memoryPersistMs": summary["memoryPersistMs"],
            "artifactPersistMs": summary["artifactPersistMs"],
            "projectionMs": timing.projection_handler.latency_ms_by_correlation[
                "v1.5-rc-timing"
            ],
            "totalWallMs": summary["totalWallMs"],
        },
    }


def main():
    print(json.dumps({
        "memoryLearningLoop": memory_evidence(),
        "failureRetryRecovery": failure_evidence(),
        "restartPersistence": restart_evidence(),
        "rcBlockerFixes": blocker_fix_evidence(),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
