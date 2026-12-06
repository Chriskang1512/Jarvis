"""Factual grounding policy for conversational LLM fallback responses."""

from dataclasses import asdict, dataclass, field
from enum import Enum
import re

from jarvis.debug_trace import trace_event


class FallbackClassification(str, Enum):
    CONVERSATIONAL = "CONVERSATIONAL"
    CREATIVE = "CREATIVE"
    KNOWLEDGE_STABLE = "KNOWLEDGE_STABLE"
    FACTUAL_GROUNDING_REQUIRED = "FACTUAL_GROUNDING_REQUIRED"


class FallbackResponseMode(str, Enum):
    GENERAL_LLM = "GENERAL_LLM"
    GROUNDED_LLM = "GROUNDED_LLM"
    SAFE_UNKNOWN = "SAFE_UNKNOWN"


@dataclass(frozen=True)
class GroundingSource:
    kind: str
    content: str
    provenance: str = ""
    confidence: float = 0.0
    verified: bool = False
    entity: str = ""
    metadata: dict = field(default_factory=dict)

    def is_usable(self):
        if self.kind == "user_provided":
            return bool(self.content.strip())
        return bool(self.content.strip() and self.verified and self.provenance.strip())


@dataclass(frozen=True)
class FallbackResolution:
    classification: FallbackClassification
    grounding_required: bool
    grounding_available: bool
    sources: tuple[GroundingSource, ...] = ()
    entity_surface: str = ""
    entity_verified: bool = False
    response_mode: FallbackResponseMode = FallbackResponseMode.GENERAL_LLM

    def to_dict(self):
        payload = asdict(self)
        payload["classification"] = self.classification.value
        payload["response_mode"] = self.response_mode.value
        return payload


class FallbackGroundingGate:
    """Classify no-plan requests and block unsupported factual generation."""

    def resolve(self, message, conversation_turns=(), sources=()):
        text = str(message or "").strip()
        trace_event("runtime.fallback.fallback_classification_started", contentLength=len(text))
        classification = classify_fallback(text)
        trace_event("runtime.fallback.fallback_classified", classification=classification.value)
        if classification != FallbackClassification.FACTUAL_GROUNDING_REQUIRED:
            resolution = FallbackResolution(
                classification=classification,
                grounding_required=False,
                grounding_available=False,
                response_mode=FallbackResponseMode.GENERAL_LLM,
            )
            return resolution

        entity = extract_entity_surface(text)
        trace_event("runtime.fallback.grounding_check_started", entitySurface=entity)
        candidates = list(sources or ())
        candidates.extend(user_grounding_sources(text, conversation_turns))
        usable = tuple(item for item in candidates if item.is_usable())
        memory_only_attempt = bool(candidates) and all(item.kind == "memory" for item in candidates)
        entity_verified = any(source_matches_entity(item, entity) for item in usable)
        available = bool(usable) and (not entity or entity_verified)
        mode = FallbackResponseMode.GROUNDED_LLM if available else FallbackResponseMode.SAFE_UNKNOWN
        resolution = FallbackResolution(
            classification=classification,
            grounding_required=True,
            grounding_available=available,
            sources=usable if available else (),
            entity_surface=entity,
            entity_verified=entity_verified,
            response_mode=mode,
        )
        if available:
            trace_event(
                "runtime.fallback.grounding_source_found",
                sourceCount=len(usable), entityVerified=entity_verified,
            )
        else:
            trace_event(
                "runtime.fallback.grounding_source_missing",
                entitySurface=entity, entityVerified=entity_verified,
                memoryOnlyAttempt=memory_only_attempt,
            )
            trace_event(
                "runtime.fallback.ungrounded_response_blocked",
                classification=classification.value, entitySurface=entity,
                memoryOnlyAttempt=memory_only_attempt,
            )
        return resolution


def classify_fallback(message):
    text = str(message or "").strip().lower()
    if any(token in text for token in ("창작", "만들어", "지어", "캐릭터 이름", "문구", "슬로건", "이야기 써", "write a story")):
        return FallbackClassification.CREATIVE
    if any(token in text for token in ("피곤", "기분", "안녕", "잡담", "어떻게 생각", "위로해", "힘들어")):
        return FallbackClassification.CONVERSATIONAL
    factual = (
        "노래", "대표곡", "수록곡", "앨범", "가수", "배우", "영화", "작품",
        "ceo", "대표이사", "주가", "가격", "현재", "요즘", "최신", "누구야",
        "추천", "출시", "제품", "artist", "song", "track", "stock price",
    )
    if any(token in text for token in factual):
        return FallbackClassification.FACTUAL_GROUNDING_REQUIRED
    if any(token in text for token in ("뭐야", "설명", "원리", "개념", "what is", "explain")):
        return FallbackClassification.KNOWLEDGE_STABLE
    return FallbackClassification.CONVERSATIONAL


def extract_entity_surface(message):
    text = str(message or "").strip()
    patterns = (
        r"^(.+?)\s*(?:노래|대표곡|수록곡|앨범)",
        r"^(.+?)\s*(?:ceo|대표이사)",
        r"^(.+?)\s*(?:주가|가격)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            surface = re.sub(r"^(?:이|그|저)\s+", "", match.group(1)).strip(" 'كما\"")
            return surface
    return ""


def user_grounding_sources(message, turns):
    text = str(message or "")
    if not any(token in text for token in ("이 중", "그중", "목록", "중에", "위에서", "among")):
        return ()
    for turn in reversed(tuple(turns or ())):
        content = str(getattr(turn, "user_message", "") or "").strip()
        if content and has_explicit_list(content):
            entity = extract_entity_surface(content)
            return (GroundingSource(
                kind="user_provided", content=content, provenance="current_conversation",
                confidence=1.0, verified=True, entity=entity,
            ),)
    return ()


def has_explicit_list(text):
    return bool(re.search(r"(?:목록|은|는|:).*[,，、]|\n\s*[-*]", str(text or "")))


def source_matches_entity(source, entity):
    if not entity:
        return True
    candidate = str(source.entity or source.content or "").casefold()
    return entity.casefold() in candidate


def safe_unknown_response(resolution):
    entity = resolution.entity_surface or "해당 대상"
    return f"현재 확인 가능한 신뢰할 수 있는 정보 소스가 없어 {entity}에 관한 사실을 확실하게 확인할 수 없습니다. 근거 없이 이름이나 정보를 만들어 답하지 않겠습니다."


def grounding_prompt(resolution):
    evidence = "\n".join(
        f"- [{item.kind}; provenance={item.provenance}] {item.content}"
        for item in resolution.sources
    )
    return (
        "Factual Grounding Policy:\n"
        "Only state factual claims supported by the evidence below. "
        "Do not invent names, titles, dates, attributes, or recommendations. "
        "For a selection request, choose only from values explicitly present in evidence.\n"
        f"Grounding Evidence:\n{evidence}"
    )


def grounded_recommendation(message, resolution):
    """Return a deterministic in-evidence recommendation when a list is available."""
    text = str(message or "").lower()
    if not any(token in text for token in ("추천", "recommend")):
        return ""
    for source in resolution.sources:
        content = str(source.content or "")
        match = re.search(r"(?:목록은|목록:|songs?:)\s*(.+)", content, re.IGNORECASE)
        if not match:
            continue
        values = [
            value.strip(" .이야입니다")
            for value in re.split(r"[,，、]", match.group(1))
            if value.strip(" .")
        ]
        if values:
            return f"확인된 목록 안에서는 {values[0]}을 추천합니다."
    return ""
