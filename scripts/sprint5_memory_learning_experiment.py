"""Observe two related Goals before and after Execution Memory is available."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.sprint5_memory_assist_smoke import environment


def observe(coordinator, label, text):
    started = perf_counter()
    outcome = coordinator.plan(
        text,
        user_id="experiment-user",
        conversation_id="memory-learning-experiment",
        session_id="memory-learning-experiment",
        turn_id=label,
    )
    wall_time_ms = round((perf_counter() - started) * 1000, 3)
    if outcome is None or outcome.execution_result is None:
        raise AssertionError(f"{label}: Native Text Runtime did not execute")
    result = outcome.result
    execution = outcome.execution_result
    trace = result.memory_trace
    summary = execution.summary
    return {
        "run": label,
        "goal": text,
        "plannerStatus": result.status.value,
        "executionOutcome": summary.outcome.value,
        "plannerLatencyMs": (
            result.diagnostics.planner_duration_ms if result.diagnostics else 0
        ),
        "runtimeWallTimeMs": wall_time_ms,
        "totalExecutionTimeMs": round(summary.duration_seconds * 1000, 3),
        "retryCount": summary.retry_count,
        "memorySearchLatencyMs": trace.search_latency_ms,
        "memoryCandidates": len(trace.candidate_ids),
        "hintsSelected": len(trace.selected_hint_ids),
        "hintsUsed": len(trace.planner_used_hints),
        "revalidationPassed": sum(item.passed for item in trace.revalidation_results),
        "revalidationFailed": sum(
            not item.passed and not item.deferred
            for item in trace.revalidation_results
        ),
        "graphNodeCount": len(result.graph.nodes) if result.graph else 0,
        "selectedCapabilities": list(
            result.diagnostics.selected_capabilities
            if result.diagnostics else ()
        ),
    }


def main():
    coordinator, dashboard, analytics = environment([])
    first = observe(
        coordinator,
        "Goal A",
        "내일 오후 일정을 찾아서 요약해줘.",
    )
    second = observe(
        coordinator,
        "Goal A'",
        "내일 오후 일정 다시 찾아서 간단히 요약해줘.",
    )
    if first["memoryCandidates"] != 0 or first["hintsUsed"] != 0:
        raise AssertionError("Goal A must start without prior execution memory")
    if second["memoryCandidates"] < 1 or second["hintsUsed"] < 1:
        raise AssertionError("Goal A' must use the memory created by Goal A")
    if first["executionOutcome"] != "Succeeded" or second["executionOutcome"] != "Succeeded":
        raise AssertionError("Both executions must succeed")
    payload = {
        "policy": "observation_only_no_speedup_assumption",
        "first": first,
        "second": second,
        "delta": {
            "plannerLatencyMs": second["plannerLatencyMs"] - first["plannerLatencyMs"],
            "runtimeWallTimeMs": round(second["runtimeWallTimeMs"] - first["runtimeWallTimeMs"], 3),
            "totalExecutionTimeMs": round(second["totalExecutionTimeMs"] - first["totalExecutionTimeMs"], 3),
            "retryCount": second["retryCount"] - first["retryCount"],
            "memorySearchLatencyMs": second["memorySearchLatencyMs"] - first["memorySearchLatencyMs"],
        },
        "dashboard": dashboard.statistics()["memoryAssist"],
        "analytics": {
            "memorySearches": analytics.current().memory_searches,
            "memoryCandidates": analytics.current().memory_candidates,
            "hintsSelected": analytics.current().memory_hints_selected,
            "hintsUsed": analytics.current().memory_hints_used,
            "avgMemorySearchLatencyMs": analytics.current().avg_memory_search_latency_ms,
            "retryCount": analytics.current().total_retries,
            "avgPlannerLatencyMs": analytics.current().avg_planner_ms,
            "avgExecutionTimeMs": analytics.current().avg_execution_seconds * 1000,
        },
        "interpretation": (
            "Raw observations only. A positive or negative latency delta does not "
            "establish that Memory caused the change."
        ),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
