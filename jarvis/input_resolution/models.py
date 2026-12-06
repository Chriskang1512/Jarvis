"""Typed contracts for input resolution and clarification."""

from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from jarvis.goals.models import GoalSpecification, Provenance


class InputResolutionStatus(str, Enum):
    RESOLVED = "RESOLVED"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    INVALID = "INVALID"
    UNSUPPORTED = "UNSUPPORTED"


class InputResolutionReason(str, Enum):
    MISSING_INPUT = "MissingInput"
    AMBIGUOUS_ENTITY = "AmbiguousEntity"
    INVALID_TEMPORAL_EXPRESSION = "InvalidTemporalExpression"
    LOW_CONFIDENCE_TRANSCRIPT = "LowConfidenceTranscript"
    CONFLICTING_CONTEXT = "ConflictingContext"
    EXPIRED_REFERENCE = "ExpiredReference"
    UNSUPPORTED_GOAL = "UnsupportedGoal"


class ClarificationState(str, Enum):
    WAITING_FOR_CLARIFICATION = "WAITING_FOR_CLARIFICATION"
    RESOLVED = "RESOLVED"
    ABANDONED = "ABANDONED"
    EXPIRED = "EXPIRED"


@dataclass(frozen=True)
class ResolutionCandidate:
    value: Any
    label: str = ""
    candidate_id: str = ""
    confidence: float = 1.0
    provenance: Provenance | None = None

    def to_dict(self):
        return {
            "value": self.value,
            "label": self.label,
            "candidateId": self.candidate_id,
            "confidence": self.confidence,
            "provenance": self.provenance.to_dict() if self.provenance else None,
        }


@dataclass(frozen=True)
class InputResolution:
    status: InputResolutionStatus
    reason: InputResolutionReason | None = None
    field: str = ""
    value: Any = None
    candidates: tuple[ResolutionCandidate, ...] = ()
    confidence: float = 1.0
    provenance: Provenance | None = None
    suggested_question: str = ""
    recoverable: bool = False
    goal_id: str = ""
    session_id: str = ""
    created_at: str = dataclass_field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def __post_init__(self):
        object.__setattr__(self, "candidates", tuple(self.candidates))
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        if self.status == InputResolutionStatus.RESOLVED and self.reason is not None:
            raise ValueError("RESOLVED input cannot carry an unresolved reason")
        if self.status == InputResolutionStatus.NEEDS_CLARIFICATION:
            if self.reason is None or not self.field or not self.suggested_question:
                raise ValueError("clarification requires reason, field, and question")
            if not self.recoverable:
                raise ValueError("clarification must be recoverable")

    def to_dict(self):
        return {
            "status": self.status.value,
            "reason": self.reason.value if self.reason else None,
            "field": self.field,
            "value": self.value,
            "candidates": [item.to_dict() for item in self.candidates],
            "confidence": self.confidence,
            "provenance": self.provenance.to_dict() if self.provenance else None,
            "suggestedQuestion": self.suggested_question,
            "recoverable": self.recoverable,
            "goalId": self.goal_id,
            "sessionId": self.session_id,
            "createdAt": self.created_at,
        }


@dataclass(frozen=True)
class ResolutionRequest:
    goal: GoalSpecification
    session_id: str
    required_fields: tuple[str, ...] = ()
    write_action: bool = False
    field_candidates: dict[str, tuple[ResolutionCandidate, ...]] = dataclass_field(default_factory=dict)
    transcript_confidence: float = 1.0
    critical_transcript_fields: tuple[str, ...] = ()
    unsupported: bool = False


@dataclass(frozen=True)
class ClarificationSession:
    goal: GoalSpecification
    resolution: InputResolution
    session_id: str
    state: ClarificationState = ClarificationState.WAITING_FOR_CLARIFICATION
    parent_turn_id: str = ""
    child_turn_ids: tuple[str, ...] = ()
    attempts: int = 0

    @property
    def goal_id(self):
        return self.goal.goal_id

    def with_child_turn(self, turn_id):
        return replace(
            self,
            child_turn_ids=(*self.child_turn_ids, str(turn_id)),
            attempts=self.attempts + 1,
        )
