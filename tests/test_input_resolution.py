from datetime import datetime
from types import SimpleNamespace
import unittest

from jarvis.goals import (
    GoalSpecification, Provenance, ProvenanceSource, SemanticContext, SemanticSlot,
)
from jarvis.input_resolution import (
    ClarificationState, InputResolutionEngine, InputResolutionReason,
    InputResolutionStatus, ResolutionCandidate, ResolutionRequest,
)
from jarvis.runtime.state import RuntimeState
from jarvis.capability_planning.runtime import NativePlanningCoordinator
from jarvis.dashboard.observability import ObservabilityHub


def goal(text, slots=None, confidence=0.9):
    return GoalSpecification(
        goal_id="GOAL-RESOLUTION-1", original_input=text, objective=text,
        context=SemanticContext(slots=slots or {}, confidence=confidence),
        confidence=confidence,
    )


class TestInputResolutionContract(unittest.TestCase):
    def setUp(self):
        self.engine = InputResolutionEngine()

    def test_missing_input_waits_without_finishing_session(self):
        result = self.engine.resolve(ResolutionRequest(
            goal("메일 보내줘"), "SESSION-1", required_fields=("recipient", "content"),
            write_action=True,
        ))
        self.assertEqual(InputResolutionStatus.NEEDS_CLARIFICATION, result.status)
        self.assertEqual(InputResolutionReason.MISSING_INPUT, result.reason)
        self.assertEqual("recipient", result.field)
        self.assertEqual(ClarificationState.WAITING_FOR_CLARIFICATION, self.engine.store.get("SESSION-1").state)
        self.assertEqual("WaitingForClarification", RuntimeState.WAITING_FOR_CLARIFICATION.value)

    def test_ambiguous_entity_never_selects_candidate(self):
        candidates = tuple(ResolutionCandidate(value=f"contact-{i}", label=label) for i, label in enumerate(("회사 A 김민수", "회사 B 김민수", "개인 연락처 김민수")))
        result = self.engine.resolve(ResolutionRequest(
            goal("김민수한테 보내"), "SESSION-2", required_fields=("recipient",),
            write_action=True, field_candidates={"recipient": candidates},
        ))
        self.assertEqual(InputResolutionReason.AMBIGUOUS_ENTITY, result.reason)
        self.assertEqual(3, len(result.candidates))
        self.assertIsNone(result.value)

    def test_short_ordinal_resumes_same_goal_and_session(self):
        candidates = (ResolutionCandidate("EVENT-1", "첫 일정"), ResolutionCandidate("EVENT-2", "두 번째 일정"))
        self.engine.resolve(ResolutionRequest(
            goal("그 일정 취소해"), "SESSION-3", required_fields=("target_event",),
            write_action=True, field_candidates={"target_event": candidates},
        ))
        resumed = self.engine.resume("SESSION-3", "두 번째", turn_id="TURN-2")
        self.assertEqual(ClarificationState.RESOLVED, resumed.state)
        self.assertEqual("GOAL-RESOLUTION-1", resumed.goal_id)
        self.assertEqual("SESSION-3", resumed.session_id)
        self.assertEqual("EVENT-2", resumed.goal.context.slots["target_event"].value)
        self.assertEqual(("TURN-2",), resumed.child_turn_ids)

    def test_low_confidence_stt_requires_confirmation(self):
        result = self.engine.resolve(ResolutionRequest(
            goal("4시에 일정 삭제"), "SESSION-4", transcript_confidence=.42,
            critical_transcript_fields=("time",), write_action=True,
        ))
        self.assertEqual(InputResolutionReason.LOW_CONFIDENCE_TRANSCRIPT, result.reason)
        self.assertIn("맞나요", result.suggested_question)

    def test_system_default_cannot_supply_write_target(self):
        slots = {"target_event": SemanticSlot(
            "target_event", "EVENT-DEFAULT", provenance=Provenance(ProvenanceSource.SYSTEM_DEFAULT)
        )}
        result = self.engine.resolve(ResolutionRequest(
            goal("그거 취소해", slots), "SESSION-5", required_fields=("target_event",), write_action=True,
        ))
        self.assertEqual(InputResolutionReason.CONFLICTING_CONTEXT, result.reason)

    def test_resolved_read_proceeds_without_clarification(self):
        slots = {"date": SemanticSlot(
            "date", "2026-08-10", provenance=Provenance(ProvenanceSource.EXPLICIT_INPUT)
        )}
        result = self.engine.resolve(ResolutionRequest(
            goal("오늘 일정 보여줘", slots), "SESSION-6", required_fields=("date",),
        ))
        self.assertEqual(InputResolutionStatus.RESOLVED, result.status)
        self.assertIsNone(self.engine.store.get("SESSION-6"))

    def test_relative_date_resolves_to_absolute_datetime(self):
        absolute = self.engine.resolve_relative_date(
            "다음 주 금요일", reference_date=datetime.fromisoformat("2026-08-10T09:00:00"),
            timezone="Asia/Seoul",
        )
        self.assertEqual("2026-08-21", absolute.date().isoformat())
        self.assertIsNotNone(absolute.tzinfo)

    def test_clarification_does_not_grant_permission(self):
        candidates = (ResolutionCandidate("EVENT-1", "첫 일정"), ResolutionCandidate("EVENT-2", "두 번째 일정"))
        initial = self.engine.resolve(ResolutionRequest(
            goal("그 일정 취소해"), "SESSION-7", required_fields=("target_event",),
            write_action=True, field_candidates={"target_event": candidates},
        ))
        self.assertEqual(InputResolutionStatus.NEEDS_CLARIFICATION, initial.status)
        resumed = self.engine.resume("SESSION-7", "두 번째")
        self.assertEqual(InputResolutionStatus.RESOLVED, resumed.resolution.status)
        self.assertNotIn("permission", resumed.resolution.to_dict())
        self.assertNotIn("authorized", resumed.resolution.to_dict())
        metrics = self.engine.analytics.current()
        self.assertEqual(1, metrics.clarification_count)
        self.assertEqual(1.0, metrics.clarification_success_rate)
        self.assertGreaterEqual(metrics.resolution_count, 1)

    def test_planner_hard_gate_blocks_unresolved_write(self):
        parsed = SimpleNamespace(
            goal=goal("그 일정 취소해"), route="goal_oriented",
            routing_reasons=frozenset({"external_state_change"}),
        )
        parser = SimpleNamespace(parse=lambda *args, **kwargs: parsed)

        class Planner:
            validator = None
            calls = 0

            def plan(self, request):
                self.calls += 1
                raise AssertionError("Planner must not receive unresolved goals")

        planner = Planner()
        coordinator = NativePlanningCoordinator(
            SimpleNamespace(registry_hash="hash"), planner=planner, goal_parser=parser,
        )
        outcome = coordinator.plan(
            "그 일정 취소해", session_id="SESSION-GATE",
            required_fields=("target_event",), write_action=True,
        )
        self.assertEqual("needs_clarification", outcome.request_route)
        self.assertEqual(0, planner.calls)
        self.assertEqual(InputResolutionStatus.NEEDS_CLARIFICATION, outcome.input_resolution.status)

    def test_dashboard_projects_resolution_card_and_analytics(self):
        hub = ObservabilityHub()
        hub.record("runtime.input_resolution.ambiguity_detected", {
            "status": "NEEDS_CLARIFICATION", "reason": "AmbiguousEntity",
            "field": "contact", "candidateCount": 3, "confidence": .62,
            "goalId": "GOAL-1", "sessionId": "SESSION-1",
        })
        hub.record("runtime.input_resolution.clarification_requested", {
            "status": "NEEDS_CLARIFICATION", "reason": "AmbiguousEntity",
            "field": "contact", "candidateCount": 3, "confidence": .62,
        })
        card = hub.snapshot()["input_resolution"]
        self.assertEqual("NEEDS_CLARIFICATION", card["status"])
        self.assertEqual("AmbiguousEntity", card["reason"])
        self.assertEqual(3, card["candidateCount"])
        self.assertEqual(1, card["ambiguousEntityCount"])
        self.assertEqual(1, card["clarificationCount"])


if __name__ == "__main__":
    unittest.main()
