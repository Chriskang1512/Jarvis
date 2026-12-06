"""Generate reproducible Runtime evidence for Jarvis v1.6 Sprint 1."""

from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from jarvis.capability_planning import ExecutionPlanSnapshot
from jarvis.capability_planning.execution_snapshot import canonical_hash, validation_projection
from jarvis.dashboard.observability import ObservabilityHub
from jarvis.debug_trace import subscribe_trace, trace_event, unsubscribe_trace
from jarvis.goals import GoalSpecification, Provenance, ProvenanceSource, SemanticContext, SemanticSlot
from jarvis.graph_execution import CapabilityExecutionAdapter, GraphExecutor
from jarvis.input_resolution import InputResolutionEngine, ResolutionCandidate, ResolutionRequest
from jarvis.native_task_graph import (
    BindingSourceType, GraphOutput, InputBinding, NativeTaskGraph,
    NativeTaskGraphSerializer, NativeTaskGraphValidator, NodeType,
    OutputDefinition, PermissionRequirement, TaskNode,
)


EVIDENCE_PATH = ROOT / "output" / "v1.6_sprint1_runtime_evidence.json"


def literal(value, expected_type="string"):
    return InputBinding(BindingSourceType.LITERAL, value=value, expected_type=expected_type)


def goal(goal_id, text, slots=None):
    return GoalSpecification(
        goal_id=goal_id, original_input=text, objective=text,
        context=SemanticContext(slots=slots or {}, confidence=.95), confidence=.95,
    )


def snapshot_and_report(graph):
    report = NativeTaskGraphValidator().validate(graph)
    assert report.is_valid, report.errors
    trace_event("runtime.input_resolution.validator_completed", goalId=graph.goal_id, valid=True)
    metadata = {
        "capabilitySnapshotId": "v16-evidence", "registryHash": "v16-evidence",
        "plannerType": "EvidencePlanner", "plannerVersion": "1.0",
        "planningPolicyVersion": "1.0",
    }
    snap = ExecutionPlanSnapshot(
        graph_hash=canonical_hash(NativeTaskGraphSerializer.to_dict(graph)),
        planner_metadata=metadata, planning_confidence=.95,
        validation_hash=canonical_hash(validation_projection(report)),
    )
    return snap, report


def main():
    hub = ObservabilityHub(history_limit=500)
    observer = lambda event, payload: hub.record(event, payload)
    subscribe_trace(observer)
    try:
        ambiguity = ambiguity_resume(hub)
        permission = clarification_permission(hub)
        fast_path = resolved_fast_path(hub)
        snapshot = hub.snapshot()
        payload = {
            "sprint": "Jarvis v1.6 Sprint 1 — Unified Input Resolution Engine",
            "runtimeKind": "instrumented native runtime with mock external providers",
            "scenarios": [ambiguity, permission, fast_path],
            "dashboard": {
                "inputResolutionCard": snapshot["input_resolution"],
                "eventCount": len(snapshot["events"]),
            },
            "finalGate": all(item["passed"] for item in (ambiguity, permission, fast_path)),
        }
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print(f"EVIDENCE_PATH={EVIDENCE_PATH}")
        if not payload["finalGate"]:
            raise SystemExit(1)
    finally:
        unsubscribe_trace(observer)


def ambiguity_resume(hub):
    engine = InputResolutionEngine()
    session_id = "SESSION-EVIDENCE-AMBIGUITY"
    spec = goal("GOAL-EVIDENCE-AMBIGUITY", "김민수한테 보내")
    candidates = tuple(
        ResolutionCandidate(value=value, label=label, candidate_id=value, confidence=.95)
        for value, label in (
            ("CONTACT-A", "회사 A 김민수"),
            ("CONTACT-B", "회사 B 김민수"),
            ("CONTACT-P", "개인 연락처 김민수"),
        )
    )
    start_index = len(hub.events)
    initial = engine.resolve(ResolutionRequest(
        spec, session_id, required_fields=("recipient",), write_action=True,
        field_candidates={"recipient": candidates},
    ))
    waiting_card = dict(hub.snapshot()["input_resolution"])
    waiting = engine.store.get(session_id)
    resumed = engine.resume(session_id, "두 번째", turn_id="TURN-EVIDENCE-2")
    resumed_card = dict(hub.snapshot()["input_resolution"])
    names = resolution_event_names(hub, start_index)
    expected = [
        "input_received", "context_merged", "resolution_started",
        "ambiguity_detected", "clarification_requested",
        "clarification_received", "resolution_completed", "goal_resumed",
    ]
    passed = (
        initial.status.value == "NEEDS_CLARIFICATION"
        and waiting.goal_id == resumed.goal_id == spec.goal_id
        and resumed.session_id == session_id
        and resumed.goal.context.slots["recipient"].value == "CONTACT-B"
        and ordered_subset(expected, names)
    )
    return {
        "name": "Ambiguity → Resume", "passed": passed,
        "goalIdBefore": waiting.goal_id, "goalIdAfter": resumed.goal_id,
        "sessionIdBefore": waiting.session_id, "sessionIdAfter": resumed.session_id,
        "selected": resumed.goal.context.slots["recipient"].value,
        "dashboardWaitingCard": waiting_card,
        "dashboardResolvedCard": resumed_card,
        "eventOrder": names,
    }


def clarification_permission(hub):
    engine = InputResolutionEngine()
    session_id = "SESSION-EVIDENCE-PERMISSION"
    spec = goal("GOAL-EVIDENCE-PERMISSION", "그 일정 취소해")
    candidates = (
        ResolutionCandidate("EVENT-1", "8월 14일 김해공항 픽업"),
        ResolutionCandidate("EVENT-2", "8월 15일 숙소 일정"),
    )
    start_index = len(hub.events)
    initial = engine.resolve(ResolutionRequest(
        spec, session_id, required_fields=("target_event",), write_action=True,
        field_candidates={"target_event": candidates},
    ))
    waiting_card = dict(hub.snapshot()["input_resolution"])
    resumed = engine.resume(session_id, "두 번째", turn_id="TURN-PERMISSION-2")
    trace_event("runtime.input_resolution.planner_entered", goalId=resumed.goal_id, resolutionStatus="RESOLVED")
    node = TaskNode(
        "delete", NodeType.CAPABILITY, "calendar.delete_event", "delete_event",
        inputs={"target_event": literal(resumed.goal.context.slots["target_event"].value)},
        outputs={"result": OutputDefinition("result", "CalendarEvent")},
        permission_requirement=PermissionRequirement.CONFIRM_REQUIRED,
    )
    graph = NativeTaskGraph(
        "GRAPH-EVIDENCE-PERMISSION", resumed.goal_id, "conversation", nodes=(node,),
        outputs=(GraphOutput("primary", "delete", "result", "CalendarEvent"),),
        metadata={
            "capabilitySnapshotId": "v16-evidence", "registryHash": "v16-evidence",
            "plannerType": "EvidencePlanner", "plannerVersion": "1.0",
            "planningPolicyVersion": "1.0",
        },
    )
    snap, report = snapshot_and_report(graph)
    writes = []
    executor = GraphExecutor(CapabilityExecutionAdapter(
        handlers={"calendar.delete_event": lambda values: writes.append(values) or {"deleted": True}}
    ))
    paused = executor.execute(graph, snap, report)
    trace_event("runtime.input_resolution.permission_gate_reached", goalId=resumed.goal_id,
        requiresPermission=paused.requires_permission, writeCount=len(writes))
    names = resolution_event_names(hub, start_index)
    passed = (
        initial.status.value == "NEEDS_CLARIFICATION"
        and resumed.resolution.status.value == "RESOLVED"
        and paused.requires_permission and len(writes) == 0
        and paused.session.waiting_reason.value == "WaitingForPermission"
    )
    return {
        "name": "Clarification ≠ Permission", "passed": passed,
        "goalId": resumed.goal_id, "sessionId": resumed.session_id,
        "resolutionStatus": resumed.resolution.status.value,
        "validatorValid": report.is_valid,
        "permissionState": paused.session.waiting_reason.value,
        "requiresPermission": paused.requires_permission,
        "writeCountBeforeApproval": len(writes), "eventOrder": names,
        "dashboardWaitingCard": waiting_card,
        "dashboardPermissionCard": dict(hub.snapshot()["input_resolution"]),
    }


def resolved_fast_path(hub):
    engine = InputResolutionEngine()
    session_id = "SESSION-EVIDENCE-READ"
    slots = {"date": SemanticSlot(
        "date", "2026-08-10", confidence=1.0,
        provenance=Provenance(ProvenanceSource.EXPLICIT_INPUT, detail="오늘"),
    )}
    spec = goal("GOAL-EVIDENCE-READ", "오늘 일정 보여줘", slots)
    start_index = len(hub.events)
    resolution = engine.resolve(ResolutionRequest(spec, session_id, required_fields=("date",)))
    trace_event("runtime.input_resolution.planner_entered", goalId=spec.goal_id, resolutionStatus=resolution.status.value)
    node = TaskNode(
        "read", NodeType.CAPABILITY, "calendar.search_events", "search_events",
        inputs={"date": literal("2026-08-10")},
        outputs={"events": OutputDefinition("events", "CalendarEventList")},
        permission_requirement=PermissionRequirement.SAFE,
    )
    graph = NativeTaskGraph(
        "GRAPH-EVIDENCE-READ", spec.goal_id, "conversation", nodes=(node,),
        outputs=(GraphOutput("primary", "read", "events", "CalendarEventList"),),
        metadata={
            "capabilitySnapshotId": "v16-evidence", "registryHash": "v16-evidence",
            "plannerType": "EvidencePlanner", "plannerVersion": "1.0",
            "planningPolicyVersion": "1.0",
        },
    )
    snap, report = snapshot_and_report(graph)
    reads = []
    executor = GraphExecutor(CapabilityExecutionAdapter(
        handlers={"calendar.search_events": lambda values: reads.append(values) or {"events": [{"id": "EVENT-TODAY"}]}}
    ))
    result = executor.execute(graph, snap, report)
    names = resolution_event_names(hub, start_index)
    passed = (
        resolution.status.value == "RESOLVED" and len(reads) == 1
        and not any(name in names for name in ("ambiguity_detected", "clarification_requested"))
        and result.session.state.value == "Succeeded"
    )
    return {
        "name": "Resolved read fast path", "passed": passed,
        "goalId": spec.goal_id, "sessionId": session_id,
        "resolutionStatus": resolution.status.value,
        "validatorValid": report.is_valid, "permissionRequirement": "Safe",
        "readCount": len(reads), "executionState": result.session.state.value,
        "clarificationCount": sum(name == "clarification_requested" for name in names),
        "dashboardResolvedCard": dict(hub.snapshot()["input_resolution"]),
        "eventOrder": names,
    }


def resolution_event_names(hub, start_index):
    prefix = "runtime.input_resolution."
    return [item["type"][len(prefix):] for item in list(hub.events)[start_index:] if item["type"].startswith(prefix)]


def ordered_subset(expected, actual):
    position = 0
    for item in actual:
        if position < len(expected) and item == expected[position]:
            position += 1
    return position == len(expected)


if __name__ == "__main__":
    main()
