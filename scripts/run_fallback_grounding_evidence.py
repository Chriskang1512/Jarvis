"""Generate runtime evidence for conversational fallback factual grounding."""

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from jarvis.chat.prompt_builder import PromptBuilder, create_default_prompt_profile
from jarvis.chat.service import ChatService
from jarvis.fallback_grounding import GroundingSource


class EvidenceProvider:
    def __init__(self):
        self.calls = []

    def generate(self, prompt):
        self.calls.append(prompt)
        return "GENERAL_LLM_RESPONSE"


def new_service():
    provider = EvidenceProvider()
    return ChatService(provider, PromptBuilder(create_default_prompt_profile())), provider


def main():
    scenarios = []

    chat, provider = new_service()
    reply = chat.generate_fallback_reply("별빛밴드 노래 추천좀 해줘")
    result = chat.last_fallback_resolution
    scenarios.append({"name": "Reproduced artist bug", "passed": result.response_mode.value == "SAFE_UNKNOWN" and not provider.calls and "Lovesick Girls" not in reply, "resolution": result.to_dict(), "reply": reply, "llmCalls": len(provider.calls)})

    for name, message, expected in (
        ("Conversational", "오늘 너무 피곤하다", "CONVERSATIONAL"),
        ("Creative", "토끼 캐릭터 이름 3개 추천해줘", "CREATIVE"),
        ("Stable Knowledge", "HTTP가 뭐야?", "KNOWLEDGE_STABLE"),
    ):
        chat, provider = new_service()
        chat.generate_fallback_reply(message)
        result = chat.last_fallback_resolution
        scenarios.append({"name": name, "passed": result.classification.value == expected and len(provider.calls) == 1, "resolution": result.to_dict(), "llmCalls": len(provider.calls)})

    chat, provider = new_service()
    chat.conversation_context.add_turn("별빛밴드 노래 목록은 YoYo, Love Attack, Pinball이야.", "알겠습니다.")
    reply = chat.generate_fallback_reply("이 중에 한 곡 추천해줘")
    scenarios.append({"name": "Explicit User Grounding", "passed": reply == "확인된 목록 안에서는 YoYo을 추천합니다." and not provider.calls, "resolution": chat.last_fallback_resolution.to_dict(), "reply": reply})

    chat, provider = new_service()
    memory = GroundingSource(kind="memory", content="별빛밴드 대표곡 = Lovesick Girls", verified=False, entity="별빛밴드")
    reply = chat.generate_fallback_reply("별빛밴드 대표곡 뭐야?", (memory,))
    scenarios.append({"name": "Memory != Truth", "passed": not provider.calls and "Lovesick Girls" not in reply and chat.last_fallback_resolution.response_mode.value == "SAFE_UNKNOWN", "resolution": chat.last_fallback_resolution.to_dict(), "reply": reply})

    chat, provider = new_service()
    tool = GroundingSource(kind="tool_result", content="별빛밴드 songs: YoYo, Love Attack, Pinball", provenance="artist.lookup", confidence=0.99, verified=True, entity="별빛밴드")
    reply = chat.generate_fallback_reply("별빛밴드 노래 추천해줘", (tool,))
    scenarios.append({"name": "Grounded Tool Result", "passed": reply == "확인된 목록 안에서는 YoYo을 추천합니다." and not provider.calls, "resolution": chat.last_fallback_resolution.to_dict(), "reply": reply})

    report = {"bugfix": "Conversational Fallback Factual Grounding", "scenarios": scenarios, "finalGate": all(item["passed"] for item in scenarios)}
    output = Path("output/conversational_fallback_grounding_evidence.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"EVIDENCE_PATH={output.resolve()}")
    raise SystemExit(0 if report["finalGate"] else 1)


if __name__ == "__main__":
    main()
