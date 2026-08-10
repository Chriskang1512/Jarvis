"""Jarvis v1.5 integrated Release Candidate gate and timing baseline."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis.execution_memory import MemoryLifecycleState
from scripts.sprint5_runtime_smoke import run as run_reliability_smoke
from tests.test_capability_aware_planner import goal
from tests.test_v15_release_candidate_gate import GOAL_TEXT, V15PlatformGate


def observation(item):
    result = item["result"]
    execution = item["execution"]
    return {
        "plannerStatus": result.status.value,
        "executionOutcome": execution.summary.outcome.value,
        "plannerLatencyMs": result.diagnostics.planner_duration_ms,
        "memorySearchLatencyMs": item["memory_search_ms"],
        "providerLatencyMs": round(item["provider_ms"], 3),
        "executionLatencyMs": round(execution.summary.duration_seconds * 1000, 3),
        "verificationLatencyMs": round(execution.summary.verification_duration_seconds * 1000, 3),
        "projectionHandlerMaxMs": round(item["projection_ms"], 3),
        "wallTimeMs": round(item["wall_ms"], 3),
        "retryCount": execution.summary.retry_count,
        "memoryCandidates": len(result.memory_trace.candidate_ids),
        "hintsSelected": len(result.memory_trace.selected_hint_ids),
        "hintsUsed": len(result.memory_trace.planner_used_hints),
    }


def main():
    platform = V15PlatformGate()
    cold = platform.run(1)
    warm = platform.run(2)
    cold_view, warm_view = observation(cold), observation(warm)
    if cold_view["memoryCandidates"] != 0 or warm_view["hintsUsed"] < 1:
        raise AssertionError("Cold/Warm Memory contract failed")
    if len(platform.artifact_repository.list()) < 2:
        raise AssertionError("Verified outputs were not captured as Artifacts")
    if platform.analytics.current().total_goals != 2:
        raise AssertionError("ExecutionSummary did not reach Analytics")
    if len(platform.projection_repository.recent_sessions()) != 2:
        raise AssertionError("Execution events did not reach Dashboard Projection")

    retry = run_reliability_smoke("retry")
    permission_platform = V15PlatformGate(permission=False)
    permission = permission_platform.run(1)
    if not permission["execution"].requires_permission or permission_platform.provider_calls:
        raise AssertionError("Permission gate allowed an external mutation")

    record = platform.memory_repository.get_by_execution(
        cold["execution"].session.session_id
    )
    for _ in range(3):
        platform.memory.lifecycle.record_use(
            record.record_id, revalidation_passed=True, succeeded=True
        )
    promoted = platform.memory_repository.get_lifecycle(record.record_id)
    empty_snapshot = type(platform.snapshot).create(())
    stale = platform.memory_assistant.prepare(
        goal(GOAL_TEXT, "calendar", time_value="15:00:00"), empty_snapshot,
        session_id="v1.5-rc-platform", user_id="rc-user",
    )
    if promoted.lifecycle_state != MemoryLifecycleState.PROMOTED or stale.hints:
        raise AssertionError("PROMOTED stale memory bypassed revalidation")

    payload = {
        "gate": "Jarvis v1.5 Release Candidate",
        "status": "PASS",
        "correlationId": "v1.5-rc-platform",
        "coldStart": cold_view,
        "memoryReuse": warm_view,
        "platform": {
            "artifacts": len(platform.artifact_repository.list()),
            "dashboardSessions": len(platform.projection_repository.recent_sessions()),
            "analyticsGoals": platform.analytics.current().total_goals,
            "memoryRecords": len(platform.memory_repository.list(include_inactive=True)),
            "lifecycle": platform.memory.lifecycle.health(),
        },
        "safety": {
            "retryRecovered": retry["outcome"] == "Succeeded" and retry["retryCount"] == 1,
            "permissionStoppedProvider": permission_platform.provider_calls == 0,
            "promotedState": promoted.lifecycle_state.value,
            "staleHintUsed": bool(stale.hints),
            "staleRejected": len(stale.trace.rejected_candidate_ids),
        },
        "interpretation": "Timing values are an observed RC baseline, not a performance guarantee.",
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
