"""Safe, fail-open memory assistance for capability-aware planning."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from uuid import uuid4

from jarvis.core.events import BaseEvent

from .models import (
    CURRENT_EXECUTION_MEMORY_SCHEMA_VERSION,
    HistoryType,
    MemoryFactType,
    PlannerHint,
)


def utc_now():
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class PlannerMemoryQuery:
    query_id: str
    goal_id: str
    session_id: str
    intent: str
    domain: str
    entities: tuple[str, ...] = ()
    temporal_context: str = ""
    capabilities: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    semantic_text: str = ""
    max_candidates: int = 20
    created_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True)
class MemoryRankingPolicy:
    similarity_weight: float = 0.30
    verification_weight: float = 0.20
    success_weight: float = 0.15
    recency_weight: float = 0.10
    capability_weight: float = 0.10
    confidence_weight: float = 0.10
    cost_weight: float = 0.05
    top_k: int = 3
    max_age_days: int = 365


@dataclass(frozen=True)
class RankedMemoryCandidate:
    record_id: str
    score: float
    similarity: float
    reasons: tuple[str, ...]
    record: object = field(repr=False, compare=False)


@dataclass(frozen=True)
class RevalidationResult:
    requirement: str
    passed: bool
    reason: str = ""
    deferred: bool = False


@dataclass(frozen=True)
class PlannerMemoryTrace:
    query_id: str
    candidate_ids: tuple[str, ...] = ()
    selected_hint_ids: tuple[str, ...] = ()
    rejected_candidate_ids: tuple[str, ...] = ()
    ranking_scores: object = field(default_factory=dict)
    revalidation_results: tuple[RevalidationResult, ...] = ()
    planner_used_hints: tuple[str, ...] = ()
    search_latency_ms: int = 0
    failure: str = ""

    def __post_init__(self):
        object.__setattr__(self, "ranking_scores", MappingProxyType(dict(self.ranking_scores)))


@dataclass(frozen=True)
class PlannerMemoryAssistance:
    query: PlannerMemoryQuery
    hints: tuple[PlannerHint, ...]
    trace: PlannerMemoryTrace


class PlannerMemoryAssistant:
    """Search, filter, rank and revalidate memories without blocking planning."""

    def __init__(self, memory_service, *, ranking_policy=None, event_bus=None):
        self.memory_service = memory_service
        self.policy = ranking_policy or MemoryRankingPolicy()
        self.event_bus = event_bus

    def prepare(self, goal, capability_snapshot, *, session_id="", user_id="local"):
        from time import perf_counter

        started = perf_counter()
        query = build_memory_query(goal, session_id=session_id)
        self.emit("runtime.planning.memory_search_started", query, candidateCount=0)
        try:
            candidates = self.retrieve(query)
            accepted, rejected = self.filter(candidates, query, user_id=user_id)
            ranked = self.rank(accepted, query, capability_snapshot)
            selected = ranked[: max(0, min(3, self.policy.top_k))]
            for item in candidates:
                try:
                    self.memory_service.lifecycle.record_access(
                        item.record.record_id,
                        selected=any(chosen.record_id == item.record.record_id for chosen in selected),
                        correlation_id=query.session_id,
                    )
                except Exception:
                    pass
            hints = tuple(self.build_hint(item, query, capability_snapshot) for item in selected)
            validations = tuple(
                result
                for hint in hints
                for result in revalidate_hint(hint, capability_snapshot)
            )
            for hint in hints:
                results = revalidate_hint(hint, capability_snapshot)
                passed = all(item.passed or item.deferred for item in results)
                for memory_id in hint.source_memory_ids:
                    try:
                        self.memory_service.lifecycle.record_revalidation(
                            memory_id, passed=passed, correlation_id=query.session_id
                        )
                    except Exception:
                        pass
            valid_ids = {
                hint.hint_id for hint in hints
                if all(
                    item.passed or item.deferred
                    for item in revalidate_hint(hint, capability_snapshot)
                )
            }
            revalidation_rejected = tuple(
                memory_id
                for hint in hints
                if hint.hint_id not in valid_ids
                for memory_id in hint.source_memory_ids
            )
            hints = tuple(item for item in hints if item.hint_id in valid_ids)
            trace = PlannerMemoryTrace(
                query.query_id,
                tuple(item.record.record_id for item in candidates),
                tuple(item.hint_id for item in hints),
                tuple(dict.fromkeys((*rejected, *revalidation_rejected))),
                {item.record_id: item.score for item in ranked},
                validations,
                (),
                int((perf_counter() - started) * 1000),
            )
            self.emit(
                "runtime.planning.memory_search_completed", query,
                candidateCount=len(candidates), selectedHintCount=len(hints),
                revalidationPassed=sum(item.passed for item in validations),
                revalidationFailed=sum(
                    not item.passed and not item.deferred for item in validations
                ),
                rejectedCandidateCount=len(rejected) + len(revalidation_rejected),
                searchLatencyMs=trace.search_latency_ms,
            )
            return PlannerMemoryAssistance(query, hints, trace)
        except Exception as error:
            trace = PlannerMemoryTrace(
                query.query_id,
                search_latency_ms=int((perf_counter() - started) * 1000),
                failure=type(error).__name__,
            )
            self.emit("runtime.planning.memory_search_failed", query, failure=type(error).__name__)
            return PlannerMemoryAssistance(query, (), trace)

    def record_used_hints(self, result, hints=(), *, succeeded=None, correlation_id=""):
        """Record advisory use; promotion still never bypasses revalidation."""
        trace = getattr(result, "memory_trace", None)
        if trace is None or not trace.planner_used_hints:
            return
        used = set(trace.planner_used_hints)
        for hint in hints:
            if hint.hint_id not in used:
                continue
            for record_id in hint.source_memory_ids:
                try:
                    self.memory_service.lifecycle.record_use(
                        record_id, succeeded=succeeded, correlation_id=correlation_id,
                    )
                except Exception:
                    pass

    def retrieve(self, query):
        combined = {}
        text = query.semantic_text or " ".join(query.keywords)
        metadata_queries = tuple(dict.fromkeys(
            item for item in (query.domain, *query.capabilities, *query.keywords[:8])
            if item and item != "general"
        ))
        for term in metadata_queries:
            for record in self.memory_service.search.keyword(term, limit=query.max_candidates):
                combined[record.record_id] = (record, 0.0)
        try:
            for result in self.memory_service.search.semantic(text, limit=query.max_candidates):
                combined[result.record.record_id] = (result.record, float(result.score))
        except Exception:
            pass
        return tuple(
            RankedMemoryCandidate(record.record_id, similarity, similarity, (), record)
            for record, similarity in combined.values()
        )

    def filter(self, candidates, query, *, user_id):
        now = utc_now()
        accepted, rejected = [], []
        for item in candidates:
            record = item.record
            expires = getattr(record.retention_policy, "expires_at", None)
            visibility = str(record.redacted_metadata.get("visibility", "USER")).upper()
            record_user = str(record.redacted_metadata.get("userId", ""))
            record_session = str(record.redacted_metadata.get("sessionId", record.session_id))
            invalid = (
                record.schema_version != CURRENT_EXECUTION_MEMORY_SCHEMA_VERSION
                or not record.provenance.source_execution_id
                or record.provenance.source_type == MemoryFactType.INFERRED
                or record.confidence.verification_status == "Failed"
                or (expires is not None and expires <= now)
                or visibility not in {"USER", "SESSION", "SYSTEM", "PRIVATE"}
                or (record_user and record_user != user_id)
                or (visibility == "SESSION" and record_session != query.session_id)
            )
            if invalid:
                rejected.append(record.record_id)
            else:
                accepted.append(item)
        return tuple(accepted), tuple(rejected)

    def rank(self, candidates, query, snapshot):
        available = {item.capability_id for item in snapshot.capabilities}
        now = utc_now()
        ranked = []
        for candidate in candidates:
            record = candidate.record
            capabilities = {
                item.capability_id for item in record.histories if item.capability_id
            }
            verification = 1.0 if record.confidence.verification_status == "Passed" else 0.5
            success = 1.0 if record.outcome == "Succeeded" else 0.0
            age_days = max(0.0, (now - record.created_at).total_seconds() / 86400)
            recency = max(0.0, 1.0 - age_days / max(1, self.policy.max_age_days))
            capability = len(capabilities & available) / max(1, len(capabilities))
            retries = sum(item.history_type == HistoryType.RETRY for item in record.histories)
            failures = sum(item.history_type == HistoryType.FAILURE for item in record.histories)
            replans = sum(item.history_type == HistoryType.REPLAN for item in record.histories)
            cost = 1.0 / (1.0 + retries + failures + replans)
            score = (
                candidate.similarity * self.policy.similarity_weight
                + verification * self.policy.verification_weight
                + success * self.policy.success_weight
                + recency * self.policy.recency_weight
                + capability * self.policy.capability_weight
                + record.confidence.factual_confidence * self.policy.confidence_weight
                + cost * self.policy.cost_weight
            )
            ranked.append(RankedMemoryCandidate(record.record_id, round(score, 6), candidate.similarity, (), record))
        return tuple(sorted(ranked, key=lambda item: (item.score, item.record.created_at), reverse=True))

    def build_hint(self, candidate, query, snapshot):
        record = candidate.record
        successful = tuple(dict.fromkeys(
            item.capability_id for item in record.histories
            if item.capability_id and item.history_type == HistoryType.VERIFICATION and item.status == "Passed"
        ))
        failures = tuple(dict.fromkeys(
            item.capability_id for item in record.histories
            if item.capability_id and item.history_type == HistoryType.FAILURE
        ))
        requirements = {"CAPABILITY_AVAILABLE", "PROVIDER_AVAILABLE", "CURRENT_PERMISSION"}
        if any(item.startswith("calendar.") for item in successful):
            requirements.update({"CALENDAR_EVENT_EXISTS", "EXTERNAL_STATE", "TEMPORAL_VALIDITY"})
        if any(item.startswith("contacts.") for item in successful):
            requirements.add("CONTACT_IDENTITY")
        return PlannerHint(
            hint_id=f"hint-{uuid4()}", query_goal_id=query.goal_id,
            source_memory_ids=(record.record_id,), hint_type="PriorExecutionPattern",
            summary=f"Prior {record.outcome} execution pattern; advisory only.",
            reusable_patterns=successful, known_failures=failures,
            known_successful_steps=successful,
            required_revalidation=tuple(sorted(requirements)),
            capability_snapshot_reference=snapshot.snapshot_id,
            confidence=record.confidence.factual_confidence,
            successful_patterns=successful, failed_patterns=failures,
            recommended_steps=successful, steps_to_avoid=failures,
            ranking_score=candidate.score,
        )

    def emit(self, event_type, query, **payload):
        if self.event_bus is None:
            return
        try:
            self.event_bus.publish(BaseEvent(
                event_type, "PlannerMemoryQuery", query.query_id,
                payload={"queryId": query.query_id, "goalId": query.goal_id, **payload},
                correlation_id=query.session_id,
            ))
        except Exception:
            pass


def build_memory_query(goal, *, session_id="", max_candidates=20):
    context = goal.context
    entities = tuple(
        str(item.entity_id or item.value or item.mention)
        for item in context.entities if item.entity_id or item.value or item.mention
    )
    slots = tuple(str(item.value) for item in context.slots.values() if item.value is not None)
    temporal = " ".join(
        value for value in (
            context.temporal.date, context.temporal.time,
            context.temporal.duration, context.temporal.expression,
        ) if value
    )
    semantic = " ".join((goal.objective, context.domain, *entities, *slots, temporal)).strip()
    keywords = tuple(dict.fromkeys(part.casefold() for part in semantic.split() if part))
    return PlannerMemoryQuery(
        f"memory-query-{uuid4()}", goal.goal_id, session_id,
        goal.objective, context.domain, entities, temporal, (), keywords,
        semantic, max_candidates,
    )


def revalidate_hint(hint, snapshot):
    available = {item.capability_id for item in snapshot.capabilities}
    results = []
    for requirement in hint.required_revalidation:
        if requirement == "CAPABILITY_AVAILABLE":
            needed = set(hint.recommended_steps)
            passed = needed.issubset(available)
            results.append(RevalidationResult(requirement, passed, "snapshot capability check"))
        elif requirement == "CURRENT_PERMISSION":
            results.append(RevalidationResult(requirement, True, "permission must be requested at execution time"))
        elif requirement in {"PROVIDER_AVAILABLE"}:
            results.append(RevalidationResult(requirement, True, "capability snapshot accepted; provider is rechecked at execution"))
        else:
            results.append(RevalidationResult(requirement, False, "deferred to planner/executor read-back", True))
    return tuple(results)
