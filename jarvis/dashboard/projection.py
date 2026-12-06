"""Event-only Dashboard Projection engine; Runtime remains source of truth."""

from __future__ import annotations

from time import perf_counter

from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock
from uuid import uuid4

from jarvis.runtime.state import RuntimeState
from .projection_models import (
    NodeView, ProjectionHealth, ProjectionHealthStatus, ProjectionVersion,
    RuntimeSessionView, TimelineView,
)


TERMINAL = {"Completed", "Failed", "Cancelled", "Interrupted"}


class DashboardProjectionEngine:
    def __init__(self, repository, *, snapshot_interval=100, runtime_version="v1.5"):
        self.repository = repository
        self.recovered_orphan_count = 0
        self.snapshot_interval = max(1, int(snapshot_interval))
        self.runtime_version = runtime_version
        self.current_runtime_state = RuntimeState.IDLE
        self.sequence = max(
            (item.get("eventSequence", 0) for item in repository.events_after(0)),
            default=0,
        )
        projected_sequence = max(
            (
                item.last_event_sequence
                for item in repository.recent_sessions(limit=1000)
            ),
            default=0,
        )
        lag = max(0, self.sequence - projected_sequence)
        self.health = ProjectionHealth(
            ProjectionHealthStatus.LAG if lag else ProjectionHealthStatus.HEALTHY,
            projected_sequence,
            self.sequence,
            lag,
        )
        self._lock = RLock()
        self.memory_assist = {
            "status": "Idle", "candidates": 0, "selectedHints": 0,
            "usedHints": 0, "rejectedCandidates": 0,
            "revalidationsPassed": 0, "revalidationsFailed": 0,
            "searchLatencyMs": 0,
            "queryId": "", "goalId": "", "failure": "",
        }
        if lag:
            self.rebuild()
        self.recovered_orphan_count = len(
            repository.recover_orphaned_sessions(
                "runtime_restart_without_terminal_event"
            )
        )
        if self.recovered_orphan_count:
            repository.save_snapshot(
                self.sequence,
                repository.recent_sessions(limit=1000),
            )

    def apply(self, event_type, payload=None, occurred_at=None):
        with self._lock:
            self.sequence += 1
            sequence = self.sequence
            event = {
                "eventSequence": sequence,
                "eventType": str(event_type),
                "occurredAt": occurred_at or datetime.now(timezone.utc).isoformat(),
                "payload": safe_payload(payload or {}),
            }
            try:
                self.repository.append_event(event)
                session = self._project(event)
                self.health = ProjectionHealth(
                    ProjectionHealthStatus.HEALTHY, sequence, sequence, 0
                )
                if sequence % self.snapshot_interval == 0 or (
                    session and session.status in TERMINAL
                ):
                    self.repository.save_snapshot(
                        sequence, self.repository.recent_sessions(limit=1000)
                    )
                return event, session
            except Exception as error:
                self.health = ProjectionHealth(
                    ProjectionHealthStatus.FAILED,
                    sequence - 1,
                    sequence,
                    1,
                    error_type=type(error).__name__,
                )
                raise

    def _project(self, event):
        payload = event["payload"]
        name = event["eventType"]
        lowered = name.casefold()
        self.current_runtime_state = runtime_state_for_event(
            lowered, self.current_runtime_state
        )
        session_id = str(
            payload.get("session_id") or payload.get("sessionId") or ""
        )
        if lowered.startswith("runtime.planning.memory_search_"):
            status = (
                "Searching" if lowered.endswith("started")
                else "Failed" if lowered.endswith("failed")
                else "Complete"
            )
            self.memory_assist = {
                "status": status,
                "candidates": int(payload.get("candidateCount", 0)),
                "selectedHints": int(payload.get("selectedHintCount", 0)),
                "usedHints": int(self.memory_assist.get("usedHints", 0)),
                "rejectedCandidates": int(payload.get("rejectedCandidateCount", 0)),
                "revalidationsPassed": int(payload.get("revalidationPassed", 0)),
                "revalidationsFailed": int(payload.get("revalidationFailed", 0)),
                "searchLatencyMs": int(payload.get("searchLatencyMs", 0)),
                "queryId": str(payload.get("queryId", "")),
                "goalId": str(payload.get("goalId", "")),
                "failure": str(payload.get("failure", "")),
            }
        elif lowered.endswith("runtime.planning.memory_hints_used"):
            self.memory_assist = {
                **self.memory_assist,
                "usedHints": int(payload.get("usedHintCount", 0)),
            }
        if not session_id:
            return None
        occurred_at = datetime.fromisoformat(event["occurredAt"].replace("Z", "+00:00"))
        session = self.repository.get_session(session_id) or RuntimeSessionView(
            session_id=session_id,
            goal=str(payload.get("goal") or payload.get("goal_id") or ""),
            started_at=occurred_at,
            current_runtime_state=RuntimeState.PLANNING,
            projection_version=self.version(),
            execution_mode=str(payload.get("executionMode") or "NATIVE_GRAPH"),
            graph_origin=str(payload.get("graphOrigin") or "NATIVE_TASK_GRAPH"),
            projection_source=str(payload.get("projectionSource") or "NATIVE_EXECUTION"),
        )
        nodes = dict(session.nodes)
        raw_node_id = str(
            payload.get("node_id") or payload.get("nodeId")
            or payload.get("step_id") or payload.get("current_step") or ""
        )
        node_id = raw_node_id
        node = nodes.get(node_id) if node_id else None
        changes = {"last_event_sequence": event["eventSequence"], "projection_version": self.version()}
        for payload_key, model_key in (
            ("executionMode", "execution_mode"),
            ("graphOrigin", "graph_origin"),
            ("projectionSource", "projection_source"),
        ):
            if payload.get(payload_key):
                changes[model_key] = str(payload[payload_key])

        if "session_created" in lowered:
            changes.update(status="Running", execution_status="Running", current_runtime_state=RuntimeState.EXECUTING)
            if str(payload.get("executionMode") or "") == "DIRECT":
                changes["planner_status"] = "Skipped"
        elif "planner" in lowered and ("started" in lowered or "planning" in lowered):
            changes.update(planner_status="Running", current_runtime_state=RuntimeState.PLANNING)
        elif "snapshot_verified" in lowered or (
            "graph" in lowered and ("built" in lowered or "planned" in lowered)
        ):
            changes["planner_status"] = "Complete"
        elif "node_ready" in lowered and node_id:
            nodes[node_id] = replace(node or NodeView(node_id), status="Ready", ability=str(payload.get("capability_id") or ""))
        elif "node_started" in lowered and node_id:
            nodes[node_id] = replace(
                node or NodeView(node_id), status="Running", started_at=occurred_at,
                provider=str(payload.get("provider_id") or ""), ability=str(payload.get("capability_id") or ""),
            )
            changes.update(current_node=node_id, execution_status="Running", current_runtime_state=RuntimeState.EXECUTING)
        elif ("node_completed" in lowered or "node_skipped" in lowered) and node_id:
            nodes[node_id] = replace(
                node or NodeView(node_id),
                status="Skipped" if "skipped" in lowered else "Completed",
                finished_at=occurred_at,
                provider=str(payload.get("provider_id") or (node.provider if node else "")),
                ability=str(payload.get("capability_id") or (node.ability if node else "")),
                retry_count=int(payload.get("retry_count", node.retry_count if node else 0)),
            )
            changes["current_node"] = ""
        elif "retry" in lowered:
            changes.update(retry_count=session.retry_count + (1 if "started" in lowered else 0), current_runtime_state=RuntimeState.EXECUTING)
            if node_id:
                nodes[node_id] = replace(node or NodeView(node_id), status="Retrying", retry_count=(node.retry_count if node else 0) + 1)
        elif "permission" in lowered:
            waiting = any(word in lowered for word in ("requested", "required", "waiting"))
            changes.update(waiting_permission=waiting, current_runtime_state=RuntimeState.WAITING_PERMISSION if waiting else RuntimeState.EXECUTING)
        elif "verification_started" in lowered or "goal_verification_started" in lowered:
            changes.update(verification_status="Running", current_runtime_state=RuntimeState.VERIFYING)
        elif "verification_passed" in lowered:
            changes.update(verification_status="Passed", current_runtime_state=RuntimeState.EXECUTING)
        elif "verification_failed" in lowered:
            changes["verification_status"] = "Failed"
        elif "memory_saved" in lowered or "memorypersisted" in lowered:
            changes["memory_status"] = "Saved"
            memory_id = str(payload.get("memory_record_id") or "")
            if node_id and memory_id:
                nodes[node_id] = replace(node or NodeView(node_id), memory_ids=tuple(sorted(set((*((node.memory_ids) if node else ()), memory_id)))))
        elif "artifacts_captured" in lowered or "artifactcreated" in lowered:
            changes["artifact_status"] = "Saved"
            for item in payload.get("artifacts", ()):
                artifact_node_id = str(item.get("node_id") or "")
                artifact_id = str(item.get("artifact_id") or "")
                if artifact_node_id and artifact_id:
                    artifact_node = nodes.get(artifact_node_id)
                    prior_ids = artifact_node.artifact_ids if artifact_node else ()
                    nodes[artifact_node_id] = replace(
                        artifact_node or NodeView(artifact_node_id),
                        artifact_ids=tuple(
                            sorted(set((*prior_ids, artifact_id)))
                        ),
                    )
        elif "session_completed" in lowered:
            summary = payload.get("execution_summary") or {}
            outcome = str(
                summary.get("outcome")
                or payload.get("outcome")
                or "Succeeded"
            )
            cancelled = outcome == "Cancelled"
            failed = outcome not in {"Succeeded", "Partial", "Cancelled"}
            verification = str(summary.get("goalVerificationStatus") or "")
            changes.update(
                status="Cancelled" if cancelled else ("Failed" if failed else "Completed"),
                execution_status="Cancelled" if cancelled else ("Failed" if failed else "Completed"),
                completed_at=occurred_at,
                current_runtime_state=(
                    RuntimeState.FAILED if failed else RuntimeState.COMPLETED
                ),
                current_node="",
                waiting_permission=False,
            )
            if verification:
                changes["verification_status"] = verification
        elif "session_failed" in lowered:
            changes.update(status="Failed", execution_status="Failed", completed_at=occurred_at, current_runtime_state=RuntimeState.FAILED, current_node="")

        timeline = TimelineView(
            event["eventSequence"], name, occurred_at, session_id, node_id,
            str(payload.get("status") or payload.get("state") or ""),
            timeline_details(payload),
        )
        changes["nodes"] = nodes
        changes["timeline"] = (*session.timeline, timeline)
        session = replace(session, **changes)
        return self.repository.save_session(session)

    def version(self):
        return ProjectionVersion("runtime-sessions", runtime_version=self.runtime_version)

    def statistics(self):
        sessions = self.repository.recent_sessions(limit=1000)
        return {
            "total": len(sessions),
            "running": sum(item.status not in TERMINAL for item in sessions),
            "completed": sum(item.status == "Completed" for item in sessions),
            "failed": sum(item.status == "Failed" for item in sessions),
            "lastEventSequence": self.sequence,
            "currentRuntimeState": self.current_runtime_state.value,
            "memoryAssist": dict(self.memory_assist),
            "recoveredOrphanCount": self.recovered_orphan_count,
        }

    def rebuild(self):
        events = self.repository.events_after(0)
        self.health = ProjectionHealth(ProjectionHealthStatus.REBUILDING, 0, len(events), len(events))
        self.repository.reset_sessions()
        for event in events:
            self._project(event)
        self.sequence = max(
            (item["eventSequence"] for item in events), default=0
        )
        self.repository.save_snapshot(
            self.sequence, self.repository.recent_sessions(limit=1000)
        )
        self.health = ProjectionHealth(
            ProjectionHealthStatus.HEALTHY,
            self.sequence,
            self.sequence,
            0,
        )
        return len(events)


class SafeDashboardProjectionHandler:
    """Subscriber boundary that cannot fail Runtime execution."""

    def __init__(self, engine, publish=None, legacy_adapter=None):
        self.engine = engine
        self.publish = publish
        self.failure_count = 0
        self.latency_ms_by_correlation = {}
        self.legacy_adapter = legacy_adapter or LegacyTaskProjectionAdapter()

    def handle_event(self, event):
        started = perf_counter()
        event_type = getattr(event, "event_type", getattr(event, "name", type(event).__name__))
        raw = event.to_dict() if hasattr(event, "to_dict") else getattr(event, "__dict__", {})
        correlation_id = str(
            raw.get("correlation_id", "") if isinstance(raw, dict) else ""
        )
        if isinstance(raw, dict) and isinstance(raw.get("payload"), dict):
            payload = dict(raw["payload"])
            payload.setdefault("aggregate_id", raw.get("aggregate_id", ""))
            occurred_at = raw.get("occurred_at") or None
        else:
            payload = raw
            occurred_at = None
        try:
            session = None
            for adapted_type, adapted_payload in self.legacy_adapter.adapt(
                event_type, payload
            ):
                projected_event, session = self.engine.apply(
                    adapted_type, adapted_payload, occurred_at=occurred_at
                )
                if self.publish:
                    self.publish(projected_event, session, self.engine.statistics())
            return session
        except Exception:
            self.failure_count += 1
            return None
        finally:
            if correlation_id:
                self.latency_ms_by_correlation[correlation_id] = max(
                    0.0, (perf_counter() - started) * 1000
                )


class LegacyTaskProjectionAdapter:
    """Translate legacy/direct task events into the common projection contract."""

    SOURCE = {
        "executionMode": "DIRECT",
        "graphOrigin": "NONE",
        "projectionSource": "LEGACY_TASK_ADAPTER",
    }

    def adapt(self, event_type, payload):
        name = str(event_type or "")
        lowered = name.casefold()
        if not lowered.startswith("task"):
            return ((name, dict(payload)),)
        base = {**dict(payload), **self.SOURCE}
        session_id = str(base.get("session_id") or base.get("task_id") or "")
        base["session_id"] = session_id
        if lowered == "taskstarted":
            return (("runtime.execution.session_created", base),)
        if lowered == "taskconfirmationrequired":
            return (("runtime.execution.permission_requested", base),)
        if lowered == "taskcancelled":
            return (("runtime.execution.session_completed", {
                **base,
                "execution_summary": self.summary(base, "Cancelled"),
            }),)
        if lowered == "taskstatechanged":
            reason = str(base.get("transition_reason") or "").casefold()
            node_id = str(base.get("step_id") or base.get("current_step") or "")
            if reason == "step_started" and node_id:
                return (("runtime.execution.node_started", {
                    **base, "node_id": f"step-{node_id}",
                }),)
            if reason == "step_result_verified" and node_id:
                record = _legacy_step_record(base, node_id)
                return (("runtime.execution.node_completed", self.node_payload(base, record)),)
            return ()
        if lowered == "taskcompleted":
            events = [
                ("runtime.execution.node_completed", self.node_payload(base, record))
                for record in base.get("step_records", ())
            ]
            outcome = self.outcome(base.get("new_state"))
            events.append(("runtime.execution.session_completed", {
                **base,
                "execution_summary": self.summary(base, outcome),
            }))
            return tuple(events)
        return ()

    @staticmethod
    def outcome(value):
        return {
            "SUCCESS": "Succeeded",
            "COMPLETED": "Succeeded",
            "PARTIAL_SUCCESS": "Partial",
            "CANCELLED": "Cancelled",
        }.get(str(value or "FAILED").upper(), "Failed")

    def summary(self, payload, outcome):
        return {
            "sessionId": payload.get("session_id", ""),
            "snapshotId": "",
            "finalGraphId": "",
            "outcome": outcome,
            "executionMode": self.SOURCE["executionMode"],
            "graphOrigin": self.SOURCE["graphOrigin"],
            "projectionSource": self.SOURCE["projectionSource"],
            "goalVerificationStatus": "Skipped",
        }

    @staticmethod
    def node_payload(base, record):
        return {
            **base,
            "node_id": f"step-{record.get('step_index')}",
            "capability_id": str(record.get("tool_name") or ""),
            "provider_id": str(record.get("provider") or ""),
            "retry_count": max(0, int(record.get("attempts", 1)) - 1),
        }


def safe_payload(value):
    if isinstance(value, dict):
        return {str(key): safe_payload(item) for key, item in value.items() if str(key) not in {"raw_response", "access_token", "refresh_token"}}
    if isinstance(value, (list, tuple)):
        return [safe_payload(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def timeline_details(payload):
    allowed = ("graph_id", "snapshot_id", "capability_id", "provider_id", "attempt_number", "retry_count", "artifact_count")
    return {key: payload[key] for key in allowed if key in payload}


def runtime_state_for_event(name, current):
    if "listen" in name or "stt" in name:
        return RuntimeState.LISTENING
    if "planner" in name:
        return RuntimeState.PLANNING
    if "thinking" in name:
        return RuntimeState.THINKING
    if "verification" in name:
        return RuntimeState.VERIFYING
    if "permission" in name and any(
        item in name for item in ("requested", "required", "waiting")
    ):
        return RuntimeState.WAITING_PERMISSION
    if "node_" in name or "session_created" in name:
        return RuntimeState.EXECUTING
    if "tts" in name:
        return RuntimeState.SPEAKING if "started" in name else RuntimeState.IDLE
    if "session_completed" in name:
        return RuntimeState.COMPLETED
    if "session_failed" in name or "failed" in name:
        return RuntimeState.FAILED
    return current
