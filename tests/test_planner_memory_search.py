import unittest
from dataclasses import FrozenInstanceError

from jarvis.capability_planning import (
    CapabilityRegistrySnapshot,
    HybridPlanner,
    PlannerRequest,
    planner_result_from_json,
    planner_result_to_json,
)
from jarvis.execution_memory import (
    ExecutionMemoryService,
    InMemoryExecutionMemoryRepository,
    MemoryRankingPolicy,
    PlannerMemoryAssistant,
    build_memory_query,
)
from jarvis.graph_execution import CapabilityExecutionAdapter, GraphExecutor
from tests.test_capability_aware_planner import goal, standard_snapshot
from tests.test_execution_memory import execution_graph
from tests.test_graph_executor_runtime import validated_snapshot


class BrokenSemanticProvider:
    provider_name = "broken"

    def search(self, query, records, limit=10):
        raise RuntimeError("semantic backend unavailable")


class BrokenMemoryService:
    class Search:
        def keyword(self, *args, **kwargs):
            raise OSError("memory unavailable")

    search = Search()


class TestPlannerMemorySearch(unittest.TestCase):
    def populated_memory(self, semantic_provider=None):
        repository = InMemoryExecutionMemoryRepository()
        memory = ExecutionMemoryService(
            repository, semantic_provider=semantic_provider
        )
        graph = execution_graph()
        snapshot, report = validated_snapshot(graph)
        result = GraphExecutor(
            CapabilityExecutionAdapter(
                handlers={
                    "weather.get_forecast": lambda _: {
                        "forecast": {
                            "location": "Gangneung",
                            "condition": "clear",
                        }
                    }
                }
            ),
            execution_memory=memory,
        ).execute(graph, snapshot, report)
        return memory, result

    def test_query_reuses_goal_semantic_context(self):
        query = build_memory_query(
            goal("내일 강릉 날씨 알려줘", "weather", location="강릉"),
            session_id="session-1",
        )

        self.assertEqual("weather", query.domain)
        self.assertIn("강릉", query.semantic_text)
        self.assertEqual("session-1", query.session_id)

    def test_search_rank_hint_and_revalidation(self):
        memory, _ = self.populated_memory()
        assistant = PlannerMemoryAssistant(
            memory, ranking_policy=MemoryRankingPolicy(top_k=3)
        )

        assistance = assistant.prepare(
            goal("내일 강릉 날씨 알려줘", "weather", location="강릉"),
            standard_snapshot(),
            session_id="session-1",
        )

        self.assertEqual(1, len(assistance.hints))
        hint = assistance.hints[0]
        self.assertIn("weather.get_forecast", hint.recommended_steps)
        self.assertIn("CAPABILITY_AVAILABLE", hint.required_revalidation)
        self.assertIn("CURRENT_PERMISSION", hint.required_revalidation)
        self.assertGreater(hint.ranking_score, 0)
        self.assertEqual((hint.hint_id,), assistance.trace.selected_hint_ids)
        with self.assertRaises(FrozenInstanceError):
            hint.confidence = 0.1

    def test_semantic_failure_falls_back_to_metadata_search(self):
        memory, _ = self.populated_memory(BrokenSemanticProvider())

        assistance = PlannerMemoryAssistant(memory).prepare(
            goal("날씨 다시 알려줘", "weather"), standard_snapshot()
        )

        self.assertEqual(1, len(assistance.hints))
        self.assertEqual("", assistance.trace.failure)

    def test_unavailable_capability_rejects_hint_at_revalidation(self):
        memory, _ = self.populated_memory()
        empty_snapshot = CapabilityRegistrySnapshot.create(())

        assistance = PlannerMemoryAssistant(memory).prepare(
            goal("날씨 다시 알려줘", "weather"), empty_snapshot
        )

        self.assertEqual((), assistance.hints)
        self.assertTrue(
            any(
                item.requirement == "CAPABILITY_AVAILABLE"
                and not item.passed
                for item in assistance.trace.revalidation_results
            )
        )

    def test_memory_failure_is_fail_open(self):
        assistance = PlannerMemoryAssistant(BrokenMemoryService()).prepare(
            goal("날씨 다시 알려줘", "weather"), standard_snapshot()
        )

        self.assertEqual((), assistance.hints)
        self.assertEqual("OSError", assistance.trace.failure)

    def test_hybrid_planner_records_hint_usage_without_reusing_permission(self):
        memory, _ = self.populated_memory()
        specification = goal(
            "내일 강릉 날씨 알려줘", "weather", location="강릉"
        )
        snapshot = standard_snapshot()
        assistance = PlannerMemoryAssistant(memory).prepare(
            specification, snapshot
        )
        request = PlannerRequest(
            specification,
            specification.context,
            snapshot,
            memory_hints=assistance.hints,
            memory_trace=assistance.trace,
        )

        result = HybridPlanner().plan(request)

        self.assertEqual(
            assistance.trace.selected_hint_ids,
            result.memory_trace.planner_used_hints,
        )
        self.assertNotIn(
            "permission",
            " ".join(assistance.hints[0].reusable_patterns).casefold(),
        )
        restored = planner_result_from_json(planner_result_to_json(result))
        self.assertEqual(
            result.memory_trace.planner_used_hints,
            restored.memory_trace.planner_used_hints,
        )


if __name__ == "__main__":
    unittest.main()
