"""Fail-open EventBus adapter for Runtime Analytics."""

import hashlib
import json
from datetime import datetime, timezone

from jarvis.graph_execution import ExecutionOutcome, ExecutionSummary
from jarvis.graph_execution.reliability import VerificationStatus


class SafeRuntimeAnalyticsHandler:
    def __init__(self, aggregator, *, on_failure=None):
        self.aggregator = aggregator
        self.on_failure = on_failure

    def handle_event(self, event):
        name = str(getattr(event, "event_type", "") or getattr(event, "type", ""))
        lowered = name.lower()
        if lowered.startswith("runtime.memory."):
            payload = dict(getattr(event, "payload", {}) or {})
            occurred_at = getattr(event, "occurred_at", None) or getattr(event, "timestamp", None)
            if isinstance(occurred_at, str):
                occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
            try:
                return self.aggregator.record_memory_lifecycle(
                    name, payload, occurred_at=occurred_at or datetime.now(timezone.utc)
                )
            except Exception as error:
                self.aggregator.record_failure(error)
                return None
        if lowered.startswith("runtime.planning.memory_"):
            payload = dict(getattr(event, "payload", {}) or {})
            occurred_at = getattr(event, "occurred_at", None) or getattr(event, "timestamp", None)
            if isinstance(occurred_at, str):
                occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
            try:
                return self.aggregator.record_memory_assist(
                    name, payload, occurred_at=occurred_at or datetime.now(timezone.utc)
                )
            except Exception as error:
                self.aggregator.record_failure(error)
                return None
        if "session_completed" not in lowered and lowered != "taskcompleted":
            return None
        payload = dict(getattr(event, "payload", {}) or {})
        summary = payload.get("execution_summary") or payload.get("executionSummary")
        if not summary and lowered == "taskcompleted":
            summary = legacy_execution_summary(payload).to_dict()
        if not summary:
            return None
        occurred_at = getattr(event, "occurred_at", None) or getattr(event, "timestamp", None)
        if isinstance(occurred_at, str):
            occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
        try:
            return self.aggregator.record(summary, occurred_at=occurred_at or datetime.now(timezone.utc))
        except Exception as error:
            self.aggregator.record_failure(error)
            if self.on_failure:
                self.on_failure(type(error).__name__)
            return None


def legacy_execution_summary(payload):
    status = str(payload.get("new_state") or "FAILED").upper()
    outcome = {
        "SUCCESS": ExecutionOutcome.SUCCEEDED,
        "COMPLETED": ExecutionOutcome.SUCCEEDED,
        "PARTIAL_SUCCESS": ExecutionOutcome.PARTIAL,
        "CANCELLED": ExecutionOutcome.CANCELLED,
    }.get(status, ExecutionOutcome.FAILED)
    records = tuple(payload.get("step_records") or ())
    succeeded = tuple(
        f"step-{item.get('step_index')}" for item in records
        if str(item.get("status", "")).upper() in {"SUCCESS", "COMPLETED"}
    )
    failed = tuple(
        f"step-{item.get('step_index')}" for item in records
        if str(item.get("status", "")).upper() in {"FAILED", "CANCELLED"}
    )
    provider_metrics = tuple({
        "nodeId": f"step-{item.get('step_index')}",
        "providerName": str(item.get("provider")),
        "success": str(item.get("status", "")).upper() in {"SUCCESS", "COMPLETED"},
        "durationSeconds": float(item.get("duration_ms", 0)) / 1000,
        "errorCategory": str(item.get("failure_reason") or "None"),
    } for item in records if str(item.get("provider") or "").strip())
    ability_metrics = tuple({
        "nodeId": f"step-{item.get('step_index')}",
        "ability": str(item.get("tool_name") or "unknown"),
        "success": str(item.get("status", "")).upper() in {"SUCCESS", "COMPLETED"},
        "durationSeconds": float(item.get("duration_ms", 0)) / 1000,
        "errorCategory": str(item.get("failure_reason") or "None"),
    } for item in records if str(item.get("tool_name") or "").strip())
    session_id = str(payload.get("session_id") or payload.get("task_id") or "")
    result_hash = hashlib.sha256(json.dumps({
        "session": session_id, "status": status,
        "completed": list(payload.get("completed_steps") or ()),
        "failed": list(payload.get("failed_steps") or ()),
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return ExecutionSummary(
        session_id=session_id,
        snapshot_id="",
        duration_seconds=float(payload.get("duration_ms", 0)) / 1000,
        succeeded_nodes=succeeded,
        skipped_nodes=(),
        failed_nodes=failed,
        permission_wait_seconds=0.0,
        provider_calls=len(provider_metrics),
        artifacts=(),
        result_hash=result_hash,
        outcome=outcome,
        retry_count=int(payload.get("retry_count", 0)),
        verification_failures=(0 if outcome in {ExecutionOutcome.SUCCEEDED, ExecutionOutcome.PARTIAL} else len(failed)),
        final_graph_id="",
        goal_verification_status=VerificationStatus.SKIPPED,
        provider_metrics=provider_metrics,
        ability_metrics=ability_metrics,
        execution_mode="DIRECT",
        graph_origin="NONE",
        projection_source="LEGACY_TASK_ADAPTER",
    )
