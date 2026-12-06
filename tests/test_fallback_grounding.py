import unittest

from jarvis.chat.prompt_builder import PromptBuilder, create_default_prompt_profile
from jarvis.chat.service import ChatService
from jarvis.dashboard.observability import ObservabilityHub
from jarvis.fallback_grounding import (
    FallbackClassification,
    FallbackGroundingGate,
    FallbackResponseMode,
    GroundingSource,
)


class RecordingProvider:
    def __init__(self, reply="정상 응답"):
        self.reply = reply
        self.prompts = []

    def generate(self, prompt):
        self.prompts.append(prompt)
        return self.reply


def service(provider=None):
    return ChatService(provider or RecordingProvider(), PromptBuilder(create_default_prompt_profile()))


class FallbackGroundingTests(unittest.TestCase):
    def test_rescene_recommendation_without_source_is_safe_unknown(self):
        provider = RecordingProvider("Lovesick Girls")
        chat = service(provider)
        reply = chat.generate_fallback_reply("별빛밴드 노래 추천좀 해줘")
        result = chat.last_fallback_resolution
        self.assertEqual(result.classification, FallbackClassification.FACTUAL_GROUNDING_REQUIRED)
        self.assertFalse(result.grounding_available)
        self.assertEqual(result.response_mode, FallbackResponseMode.SAFE_UNKNOWN)
        self.assertEqual(provider.prompts, [])
        self.assertNotIn("Lovesick Girls", reply)
        self.assertIn("확실하게 확인할 수 없습니다", reply)

    def test_conversational_fallback_remains_available(self):
        provider = RecordingProvider("많이 지치셨군요.")
        chat = service(provider)
        self.assertEqual(chat.generate_fallback_reply("오늘 너무 피곤하다"), provider.reply)
        self.assertEqual(chat.last_fallback_resolution.classification, FallbackClassification.CONVERSATIONAL)
        self.assertEqual(len(provider.prompts), 1)

    def test_creative_fallback_remains_available(self):
        provider = RecordingProvider("모찌, 보름, 설이")
        chat = service(provider)
        chat.generate_fallback_reply("토끼 캐릭터 이름 3개 추천해줘")
        self.assertEqual(chat.last_fallback_resolution.classification, FallbackClassification.CREATIVE)
        self.assertEqual(len(provider.prompts), 1)

    def test_stable_knowledge_fallback_remains_available(self):
        provider = RecordingProvider("HTTP는 응용 계층 프로토콜입니다.")
        chat = service(provider)
        chat.generate_fallback_reply("HTTP가 뭐야?")
        self.assertEqual(chat.last_fallback_resolution.classification, FallbackClassification.KNOWLEDGE_STABLE)
        self.assertEqual(len(provider.prompts), 1)

    def test_explicit_user_list_is_scoped_grounding(self):
        provider = RecordingProvider("Pinball을 추천합니다.")
        chat = service(provider)
        chat.conversation_context.add_turn(
            "별빛밴드 노래 목록은 YoYo, Love Attack, Pinball이야.",
            "알겠습니다.",
        )
        reply = chat.generate_fallback_reply("이 중에 한 곡 추천해줘")
        result = chat.last_fallback_resolution
        self.assertTrue(result.grounding_available)
        self.assertEqual(result.response_mode, FallbackResponseMode.GROUNDED_LLM)
        self.assertEqual(reply, "확인된 목록 안에서는 YoYo을 추천합니다.")
        self.assertEqual(provider.prompts, [])
        self.assertNotIn("Lovesick Girls", reply)

    def test_unverified_memory_is_not_factual_authority(self):
        provider = RecordingProvider("Lovesick Girls")
        chat = service(provider)
        memory = GroundingSource(
            kind="memory", content="별빛밴드 대표곡 = Lovesick Girls",
            provenance="", verified=False, entity="별빛밴드",
        )
        reply = chat.generate_fallback_reply("별빛밴드 대표곡 뭐야?", (memory,))
        self.assertEqual(provider.prompts, [])
        self.assertEqual(chat.last_fallback_resolution.response_mode, FallbackResponseMode.SAFE_UNKNOWN)
        self.assertNotIn("Lovesick Girls", reply)

    def test_verified_tool_result_enables_grounded_response(self):
        provider = RecordingProvider("YoYo를 추천합니다.")
        chat = service(provider)
        tool = GroundingSource(
            kind="tool_result", content="별빛밴드 songs: YoYo, Love Attack, Pinball",
            provenance="artist.lookup", confidence=0.99, verified=True, entity="별빛밴드",
        )
        reply = chat.generate_fallback_reply("별빛밴드 노래 추천해줘", (tool,))
        self.assertEqual(reply, "확인된 목록 안에서는 YoYo을 추천합니다.")
        self.assertTrue(chat.last_fallback_resolution.entity_verified)
        self.assertEqual(provider.prompts, [])

    def test_dashboard_counts_safe_unknown_and_memory_only_attempt(self):
        hub = ObservabilityHub()
        events = (
            ("runtime.fallback.fallback_classified", {"classification": "FACTUAL_GROUNDING_REQUIRED"}),
            ("runtime.fallback.grounding_source_missing", {"entityVerified": False, "memoryOnlyAttempt": True}),
            ("runtime.fallback.ungrounded_response_blocked", {}),
            ("runtime.fallback.fallback_response_completed", {
                "classification": "FACTUAL_GROUNDING_REQUIRED", "groundingRequired": True,
                "groundingAvailable": False, "entityVerified": False, "responseMode": "SAFE_UNKNOWN",
            }),
        )
        for name, payload in events:
            hub.record(name, payload)
        card = hub.snapshot()["fallback_grounding"]
        self.assertEqual(card["fallbackCount"], 1)
        self.assertEqual(card["ungroundedFallbackBlockCount"], 1)
        self.assertEqual(card["memoryOnlyGroundingAttemptCount"], 1)
        self.assertEqual(card["safeUnknownResponseCount"], 1)


if __name__ == "__main__":
    unittest.main()
