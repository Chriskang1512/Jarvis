"""Runtime bridge from semantic goals to validated native plans."""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter

from jarvis.capability_planning.execution_snapshot import (
    ExecutionPlanSnapshot,
    ExecutionPlanSnapshotFactory,
)
from jarvis.capability_planning.models import (
    PlannerRequest,
    PlannerResult,
    PlannerStatus,
)
from jarvis.capability_planning.validation import CapabilityPlanValidator
from jarvis.debug_trace import trace_event
from jarvis.goals import GoalParser
from jarvis.input_resolution import (
    InputResolutionEngine,
    InputResolutionStatus,
    ResolutionRequest,
)


@dataclass(frozen=True)
class NativePlanningOutcome:
    request_route: str
    result: PlannerResult | None
    execution_plan_snapshot: ExecutionPlanSnapshot | None = None
    validation_report: object = None
    execution_result: object = None
    goal_specification: object = None
    input_resolution: object = None


class NativePlanningCoordinator:
    """Plan goal-oriented requests without executing their graph."""

    def __init__(
        self,
        capability_snapshot,
        *,
        planner,
        goal_parser=None,
        user_preferences=None,
        native_execution_enabled=False,
        graph_executor=None,
        memory_assistant=None,
        input_resolution_engine=None,
    ):
        self.capability_snapshot = capability_snapshot
        self.planner = planner
        self.goal_parser = goal_parser or GoalParser()
        self.user_preferences = dict(user_preferences or {})
        self.native_execution_enabled = bool(native_execution_enabled)
        self.graph_executor = graph_executor
        self.memory_assistant = memory_assistant
        self.input_resolution_engine = input_resolution_engine or InputResolutionEngine()
        self.execution_snapshot_factory = ExecutionPlanSnapshotFactory(
            getattr(planner, "validator", None)
            or CapabilityPlanValidator()
        )

    def plan(
        self,
        text,
        *,
        user_id="local",
        conversation_id="default",
        session_id="default",
        turn_id="",
        required_fields=(),
        write_action=False,
        field_candidates=None,
        transcript_confidence=1.0,
        critical_transcript_fields=(),
    ):
        runtime_started = perf_counter()
        pending = self.input_resolution_engine.store.get(session_id)
        resumed = self.input_resolution_engine.resume(session_id, text, turn_id=turn_id) if pending else None
        if resumed is not None and resumed.state.value == "WAITING_FOR_CLARIFICATION":
            return NativePlanningOutcome(
                "needs_clarification", None, goal_specification=resumed.goal,
                input_resolution=resumed.resolution,
            )
        if resumed is not None:
            parsed = type("ResumedGoal", (), {
                "goal": resumed.goal,
                "route": "goal_oriented",
                "routing_reasons": frozenset({"pause_or_resume"}),
            })()
        else:
            parsed = self.goal_parser.parse(
                text,
                user_id=user_id,
                conversation_id=conversation_id,
                session_id=session_id,
                turn_id=turn_id,
                user_preferences=self.user_preferences,
            )
        goal_routing_ms = (perf_counter() - runtime_started) * 1000
        if not required_fields:
            required_fields, inferred_write = infer_resolution_requirements(text, parsed.goal)
            write_action = bool(write_action or inferred_write)
        resolution = (
            resumed.resolution if resumed is not None else self.input_resolution_engine.resolve(
                ResolutionRequest(
                    goal=parsed.goal,
                    session_id=session_id,
                    required_fields=tuple(required_fields),
                    write_action=bool(write_action),
                    field_candidates=dict(field_candidates or {}),
                    transcript_confidence=float(transcript_confidence),
                    critical_transcript_fields=tuple(critical_transcript_fields),
                )
            )
        )
        if resolution.status != InputResolutionStatus.RESOLVED:
            trace_event(
                "runtime.native_planner.blocked_by_input_resolution",
                goalId=parsed.goal.goal_id, sessionId=session_id,
                resolutionStatus=resolution.status.value,
                resolutionReason=resolution.reason.value if resolution.reason else "",
                field=resolution.field,
            )
            return NativePlanningOutcome(
                "needs_clarification" if resolution.status == InputResolutionStatus.NEEDS_CLARIFICATION else "input_rejected",
                None, goal_specification=parsed.goal, input_resolution=resolution,
            )
        native_reasons = {
            "conditional_branch",
            "multiple_capabilities",
            "result_dependency",
            "previous_result_dependency",
            "pause_or_resume",
            "external_state_change",
        }
        should_use_native = bool(
            native_reasons.intersection(parsed.routing_reasons)
        )
        if parsed.route != "goal_oriented" or not should_use_native:
            trace_event(
                "runtime.goal_router.routed",
                request_route="direct",
                routing_reasons=list(parsed.routing_reasons),
                native_execution_enabled=self.native_execution_enabled,
            )
            return None


        trace_event(
            "runtime.goal_router.routed",
            request_route="goal_oriented",
            routing_reasons=list(parsed.routing_reasons),
            native_execution_enabled=self.native_execution_enabled,
        )
        memory_hints = ()
        memory_trace = None
        if self.memory_assistant is not None:
            assistance = self.memory_assistant.prepare(
                parsed.goal,
                self.capability_snapshot,
                session_id=session_id,
                user_id=user_id,
            )
            memory_hints = assistance.hints
            memory_trace = assistance.trace
        request = PlannerRequest(
            goal=parsed.goal,
            semantic_context=parsed.goal.context,
            capability_snapshot=self.capability_snapshot,
            correlation_id=conversation_id,
            memory_hints=memory_hints,
            memory_trace=memory_trace,
        )
        result = self.planner.plan(request)
        if self.memory_assistant is not None and memory_trace is not None:
            self.memory_assistant.emit(
                "runtime.planning.memory_hints_used",
                assistance.query,
                usedHintCount=len(
                    result.memory_trace.planner_used_hints
                    if result.memory_trace else ()
                ),
            )
        if (
            result.status == PlannerStatus.UNSUPPORTED
            and set(parsed.routing_reasons) == {"external_state_change"}
        ):
            trace_event(
                "runtime.goal_router.routed",
                request_route="direct",
                routing_reasons=list(parsed.routing_reasons),
                native_execution_enabled=self.native_execution_enabled,
                native_fallback_reason="unsupported_single_mutation",
            )
            return None
        graph = result.graph
        diagnostics = result.diagnostics
        execution_plan_snapshot = None
        validation_report = None
        execution_result = None
        if result.status == PlannerStatus.PLANNED:
            validation_started = perf_counter()
            validation_report = self.execution_snapshot_factory.validator.validate(
                graph,
                self.capability_snapshot,
                goal=parsed.goal,
                mappings=result.success_criteria_mappings,
                max_nodes=request.planning_policy.max_nodes,
            )
            graph_validation_ms = (
                perf_counter() - validation_started
            ) * 1000
            execution_plan_snapshot = (
                self.execution_snapshot_factory.create(
                    result,
                    self.capability_snapshot,
                    goal=parsed.goal,
                    mappings=result.success_criteria_mappings,
                    max_nodes=request.planning_policy.max_nodes,
                )
            )
            if self.native_execution_enabled:
                if self.graph_executor is None:
                    raise RuntimeError(
                        "Native execution is enabled without GraphExecutor."
                    )
                execution_result = self.graph_executor.execute(
                    graph,
                    execution_plan_snapshot,
                    validation_report,
                    correlation_id=conversation_id,
                    binding_context={
                        "context_slots": {
                            key: item.value
                            for key, item in parsed.goal.context.slots.items()
                        }
                    },
                    goal=parsed.goal,
                    success_criteria_mappings=(
                        result.success_criteria_mappings
                    ),
                    planner_duration_ms=(
                        result.diagnostics.planner_duration_ms
                        if result.diagnostics else 0
                    ),
                    observed_timings_ms={
                        "goalRoutingMs": goal_routing_ms,
                        "graphValidationMs": graph_validation_ms,
                        "memorySearchMs": (
                            result.memory_trace.search_latency_ms
                            if result.memory_trace else None
                        ),
                        "runtimePrefixMs": (
                            perf_counter() - runtime_started
                        ) * 1000,
                    },
                )
                from jarvis.graph_execution import ReplanController

                replan_controller = ReplanController(
                    self.planner,
                    validator=self.execution_snapshot_factory.validator,
                    snapshot_factory=self.execution_snapshot_factory,
                    event_bus=getattr(self.graph_executor, "event_bus", None),
                )
                replan_reasons = []
                while (
                    getattr(execution_result, "requires_replan", False)
                    and getattr(
                        self.graph_executor, "replan_enabled", False
                    )
                    and not execution_result.replan_trigger.user_input_required
                    and len(replan_reasons) < replan_controller.max_attempts
                ):
                    decision = replan_controller.build_request(
                        goal=parsed.goal,
                        graph=graph,
                        snapshot=execution_plan_snapshot,
                        session=execution_result.session,
                        trigger=execution_result.replan_trigger,
                        capability_snapshot=self.capability_snapshot,
                        conversation_context=parsed.goal.context,
                        correlation_id=conversation_id,
                        attempt_number=len(replan_reasons),
                        previous_failure_reasons=tuple(replan_reasons),
                    )
                    replanned = replan_controller.replan(decision)
                    if not replanned.succeeded:
                        break
                    replan_reasons.append(
                        execution_result.replan_trigger.reason
                    )
                    graph = replanned.graph
                    execution_plan_snapshot = replanned.snapshot
                    validation_report = replanned.validation_report
                    result = replanned.planner_result
                    execution_result = self.graph_executor.execute(
                        graph,
                        execution_plan_snapshot,
                        validation_report,
                        correlation_id=conversation_id,
                        binding_context={
                            "context_slots": {
                                key: item.value
                                for key, item in parsed.goal.context.slots.items()
                            },
                            **replanned.binding_context,
                        },
                        session=replanned.session,
                        goal=parsed.goal,
                        success_criteria_mappings=(
                            result.success_criteria_mappings
                        ),
                        planner_duration_ms=(
                            result.diagnostics.planner_duration_ms
                            if result.diagnostics else 0
                        ),
                        observed_timings_ms={
                            "goalRoutingMs": goal_routing_ms,
                            "graphValidationMs": graph_validation_ms,
                            "memorySearchMs": (
                                result.memory_trace.search_latency_ms
                                if result.memory_trace else None
                            ),
                            "runtimePrefixMs": (
                                perf_counter() - runtime_started
                            ) * 1000,
                        },
                    )
        if self.memory_assistant is not None and memory_trace is not None:
            outcome = getattr(getattr(execution_result, "summary", None), "outcome", None)
            succeeded = None if outcome is None else getattr(outcome, "value", str(outcome)) == "Succeeded"
            self.memory_assistant.record_used_hints(
                result, memory_hints, succeeded=succeeded,
                correlation_id=conversation_id,
            )
        trace_event(
            "runtime.native_planner.completed",
            request_route="goal_oriented",
            planner_type=result.planner_type.value,
            capability_snapshot_id=result.capability_snapshot_id,
            registry_hash=self.capability_snapshot.registry_hash,
            planner_status=result.status.value,
            selected_capabilities=list(
                diagnostics.selected_capabilities if diagnostics else ()
            ),
            graph_id=getattr(graph, "graph_id", ""),
            graph_node_count=len(getattr(graph, "nodes", ()) or ()),
            validation_status="Valid" if graph is not None else "NotValidated",
            native_execution_enabled=self.native_execution_enabled,
            execution_plan_snapshot_id=(
                execution_plan_snapshot.snapshot_id
                if execution_plan_snapshot
                else ""
            ),
            graph_hash=(
                execution_plan_snapshot.graph_hash
                if execution_plan_snapshot
                else ""
            ),
            validation_hash=(
                execution_plan_snapshot.validation_hash
                if execution_plan_snapshot
                else ""
            ),
            planning_confidence=(
                execution_plan_snapshot.planning_confidence
                if execution_plan_snapshot
                else 0.0
            ),
            missing_inputs=[
                item.field for item in result.missing_inputs
            ],
            memory_candidates=(
                len(result.memory_trace.candidate_ids)
                if result.memory_trace else 0
            ),
            memory_hints_selected=(
                len(result.memory_trace.selected_hint_ids)
                if result.memory_trace else 0
            ),
            memory_hints_used=(
                len(result.memory_trace.planner_used_hints)
                if result.memory_trace else 0
            ),
        )
        return NativePlanningOutcome(
            "goal_oriented",
            result,
            execution_plan_snapshot,
            validation_report,
            execution_result,
            parsed.goal,
            resolution,
        )


def infer_resolution_requirements(text, goal):
    """Conservative deterministic requirements for high-risk common requests."""
    normalized = str(text or "").strip().casefold()
    mutation = any(token in normalized for token in ("취소", "삭제", "보내", "변경", "수정", "메일"))
    fields = []
    vague_mail = normalized in {"메일 보내줘", "메일 보내", "메일을 보내줘"}
    named_send = normalized.endswith("한테 보내") or normalized.endswith("에게 보내")
    if vague_mail or named_send:
        if not any(name in goal.context.slots for name in ("recipient", "recipients")):
            fields.append("recipient")
        if vague_mail and not any(name in goal.context.slots for name in ("content", "body", "message")):
            fields.append("content")
    if any(token in normalized for token in ("그 일정", "그거 취소", "그거 삭제")):
        fields.append("target_event")
    if "다음 주 금요일" in normalized and mutation and "date" not in goal.context.slots:
        fields.append("date")
    return tuple(dict.fromkeys(fields)), mutation
