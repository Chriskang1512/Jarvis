import unittest

from jarvis.capability_planning.rule_planner import (
    bound_event_title,
    bound_person,
    planning_confidence,
)
from jarvis.goals import EntityReference, SemanticContext, SemanticSlot, TemporalContext
from tests.test_capability_aware_planner import goal, planned, request
from jarvis.capability_planning import RulePlanner


class EntityBoundaryBindingTests(unittest.TestCase):
    def test_plain_calendar_title_is_extracted_without_semantic_title_slot(self):
        for title in ("테스트", "회의", "병원", "운동"):
            with self.subTest(title=title):
                text = f"내일 오후 3시에 {title} 일정 등록해줘"
                specification = goal(text, "calendar", time_value="15:00:00")
                result = planned(specification)
                self.assertEqual(
                    ("calendar.create_event",),
                    tuple(node.capability_id for node in result.graph.nodes),
                )
                self.assertEqual(title, result.graph.nodes[0].inputs["title"].value)

    def test_plain_calendar_title_is_not_promoted_to_contact(self):
        base = goal(
            "\ub0b4\uc77c \uc624\ud6c4 3\uc2dc\uc5d0 \ud14c\uc2a4\ud2b8 \uc77c\uc815 \ub4f1\ub85d\ud574\uc918",
            "calendar",
            time_value="15:00:00",
        )
        context = SemanticContext(
            domain="calendar",
            slots={
                **base.context.slots,
                "title": SemanticSlot("title", "\ud14c\uc2a4\ud2b8"),
            },
            temporal=base.context.temporal,
            confidence=.95,
        )
        specification = base.__class__(
            goal_id=base.goal_id, original_input=base.original_input,
            objective=base.objective, success_criteria=base.success_criteria,
            context=context, confidence=base.confidence, created_at=base.created_at,
        )
        result = planned(specification)
        self.assertEqual(("calendar.create_event",), tuple(node.capability_id for node in result.graph.nodes))
        self.assertEqual("\ud14c\uc2a4\ud2b8", result.graph.nodes[0].inputs["title"].value)

    def test_generic_event_titles_never_inject_optional_contact(self):
        for title in ("\ud14c\uc2a4\ud2b8", "\ud68c\uc758", "\ubcd1\uc6d0", "\uc6b4\ub3d9"):
            with self.subTest(title=title):
                text = f"\ub0b4\uc77c \uc624\ud6c4 3\uc2dc\uc5d0 {title} \uc77c\uc815 \ub4f1\ub85d\ud574\uc918"
                base = goal(text, "calendar", time_value="15:00:00")
                context = SemanticContext(
                    domain="calendar",
                    slots={**base.context.slots, "title": SemanticSlot("title", title)},
                    temporal=base.context.temporal,
                    confidence=.95,
                )
                specification = base.__class__(
                    goal_id=base.goal_id, original_input=text, objective=text,
                    success_criteria=base.success_criteria, context=context,
                    confidence=base.confidence, created_at=base.created_at,
                )
                result = planned(specification)
                self.assertEqual(
                    ("calendar.create_event",),
                    tuple(node.capability_id for node in result.graph.nodes),
                )
                self.assertNotIn("participants", result.graph.nodes[0].inputs)
                self.assertEqual(title, result.graph.nodes[0].inputs["title"].value)

    def test_compact_meeting_phrase_splits_person_from_event_intent(self):
        specification = goal(
            "내일 오후3시에 아야만나기 일정등록해야",
            "calendar",
            time_value="15:00:00",
        )
        result = planned(specification)
        self.assertEqual(
            ("contacts.search", "calendar.create_event"),
            tuple(node.capability_id for node in result.graph.nodes),
        )
        contact, calendar = result.graph.nodes
        self.assertEqual(contact.inputs["query"].value, "아야")
        self.assertEqual(calendar.inputs["title"].value, "아야 만나기")
        self.assertEqual(contact.metadata["entityResolution"], "provider_required")
        self.assertEqual(result.confidence, 0.85)

    def test_semantic_person_slot_boundary_wins_over_raw_text(self):
        context = SemanticContext(
            domain="calendar",
            slots={
                "person": SemanticSlot("person", "아야만나기"),
                "title": SemanticSlot("title", "만나기"),
            },
            temporal=TemporalContext(date="2026-08-11", time="15:00:00"),
        )
        self.assertEqual(bound_person(context, "아야만나기 일정등록"), "아야")
        self.assertEqual(bound_event_title(context, "아야만나기 일정등록"), "아야 만나기")

    def test_surface_entity_without_id_is_not_planning_certainty(self):
        specification = goal(
            "내일 오후3시에 아야만나기 일정등록해야",
            "calendar",
            time_value="15:00:00",
        )
        context = SemanticContext(
            domain="calendar",
            slots=specification.context.slots,
            entities=(EntityReference("person", "아야", mention="아야"),),
            temporal=specification.context.temporal,
        )
        specification = specification.__class__(
            goal_id=specification.goal_id,
            original_input=specification.original_input,
            objective=specification.objective,
            success_criteria=specification.success_criteria,
            context=context,
            confidence=specification.confidence,
            created_at=specification.created_at,
        )
        result = RulePlanner().plan(request(specification))
        self.assertEqual(result.confidence, 0.85)
        self.assertEqual(result.graph.nodes[0].metadata["entityResolution"], "provider_required")

    def test_canonical_entity_id_marks_binding_verified(self):
        context = SemanticContext(
            domain="calendar",
            entities=(EntityReference("person", "아야", entity_id="person_aya"),),
            temporal=TemporalContext(date="2026-08-11", time="15:00:00"),
        )
        specification = goal(
            "내일 오후3시에 아야만나기 일정등록해야",
            "calendar",
            time_value="15:00:00",
        )
        specification = specification.__class__(
            goal_id=specification.goal_id,
            original_input=specification.original_input,
            objective=specification.objective,
            success_criteria=specification.success_criteria,
            context=context,
            confidence=specification.confidence,
            created_at=specification.created_at,
        )
        result = RulePlanner().plan(request(specification))
        self.assertEqual(result.confidence, 1.0)
        self.assertEqual(result.graph.nodes[0].metadata["entityResolution"], "verified")


if __name__ == "__main__":
    unittest.main()
