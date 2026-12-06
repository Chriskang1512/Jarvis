"""Deterministic resolver chain and clarification resume lifecycle."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone as datetime_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jarvis.debug_trace import trace_event
from jarvis.goals.models import ProvenanceSource, SemanticSlot

from .models import (
    ClarificationSession,
    ClarificationState,
    InputResolution,
    InputResolutionReason,
    InputResolutionStatus,
    ResolutionCandidate,
    ResolutionRequest,
)
from .analytics import ResolutionAnalytics


WRITE_CRITICAL_FIELDS = frozenset({
    "recipient", "target_entity", "target_event", "target_file", "date",
    "time", "delete_target", "external_modification_target",
})


class ClarificationStore:
    """In-memory active clarification index, isolated by conversation session."""

    def __init__(self):
        self._sessions = {}

    def get(self, session_id):
        pending = self._sessions.get(str(session_id))
        return pending if pending and pending.state == ClarificationState.WAITING_FOR_CLARIFICATION else None

    def save(self, pending):
        self._sessions[str(pending.session_id)] = pending
        return pending

    def complete(self, session_id):
        pending = self.get(session_id)
        if pending:
            pending = replace(pending, state=ClarificationState.RESOLVED)
            self._sessions[str(session_id)] = pending
        return pending

    def abandon(self, session_id):
        pending = self.get(session_id)
        if pending:
            pending = replace(pending, state=ClarificationState.ABANDONED)
            self._sessions[str(session_id)] = pending
        return pending


class InputResolutionEngine:
    """Resolve material Goal fields before Planner or Permission."""

    def __init__(self, *, store=None, analytics=None, min_confidence=0.70, clock=None):
        self.store = store or ClarificationStore()
        self.analytics = analytics or ResolutionAnalytics()
        self.min_confidence = float(min_confidence)
        self.clock = clock or datetime.now

    def resolve(self, request):
        started = self.clock()
        self._emit("input_received", request)
        self._emit("context_merged", request, slotCount=len(request.goal.context.slots),
            entityCount=len(request.goal.context.entities))
        self._emit("resolution_started", request)
        if request.unsupported:
            return self._finish(request, InputResolution(
                InputResolutionStatus.UNSUPPORTED,
                InputResolutionReason.UNSUPPORTED_GOAL,
                confidence=0.0, recoverable=False,
                goal_id=request.goal.goal_id, session_id=request.session_id,
            ), started)
        if request.transcript_confidence < self.min_confidence and request.critical_transcript_fields:
            field = request.critical_transcript_fields[0]
            return self._clarify(request, InputResolutionReason.LOW_CONFIDENCE_TRANSCRIPT,
                field, self._low_confidence_question(request.goal.original_input), started)
        for field in request.required_fields:
            candidates = tuple(request.field_candidates.get(field, ()))
            if len(candidates) > 1:
                return self._clarify(request, InputResolutionReason.AMBIGUOUS_ENTITY,
                    field, self._candidate_question(field, candidates), started, candidates=candidates)
            slot = request.goal.context.slots.get(field)
            if candidates and slot is None:
                candidate = candidates[0]
                if candidate.confidence >= self.min_confidence:
                    continue
            if slot is None or slot.value in (None, ""):
                return self._clarify(request, InputResolutionReason.MISSING_INPUT,
                    field, self._missing_question(field), started)
            if request.write_action and field in WRITE_CRITICAL_FIELDS and (
                slot.confidence < self.min_confidence
                or slot.provenance.source == ProvenanceSource.SYSTEM_DEFAULT
            ):
                return self._clarify(request, InputResolutionReason.CONFLICTING_CONTEXT,
                    field, self._missing_question(field), started)
        resolution = InputResolution(
            InputResolutionStatus.RESOLVED, confidence=request.goal.confidence or 1.0,
            goal_id=request.goal.goal_id, session_id=request.session_id,
        )
        return self._finish(request, resolution, started)

    def resume(self, session_id, response, *, turn_id=""):
        pending = self.store.get(session_id)
        if pending is None:
            return None
        self._emit_name("clarification_received", pending.resolution, responseLength=len(str(response or "")))
        pending = pending.with_child_turn(turn_id or f"clarification-{pending.attempts + 1}")
        value, confidence = self._interpret(response, pending.resolution)
        if value is None or confidence < self.min_confidence:
            updated = replace(pending, resolution=replace(
                pending.resolution, confidence=confidence,
                suggested_question=pending.resolution.suggested_question,
            ))
            self.store.save(updated)
            self.analytics.record_clarification(updated.resolution.reason, repeated=True)
            self._emit_name("clarification_requested", updated.resolution, repeated=True)
            return updated
        field = pending.resolution.field
        provenance = pending.resolution.provenance
        if provenance is None:
            from jarvis.goals.models import Provenance
            provenance = Provenance(ProvenanceSource.EXPLICIT_INPUT, detail="clarification_response", turn_id=turn_id)
        slots = dict(pending.goal.context.slots)
        slots[field] = SemanticSlot(field, value, confidence=confidence, provenance=provenance)
        goal = replace(pending.goal, context=replace(pending.goal.context, slots=slots), confidence=max(pending.goal.confidence, confidence))
        resolution = InputResolution(InputResolutionStatus.RESOLVED, field=field, value=value,
            confidence=confidence, provenance=provenance, goal_id=goal.goal_id, session_id=pending.session_id)
        completed = replace(pending, goal=goal, resolution=resolution, state=ClarificationState.RESOLVED)
        self.store.save(completed)
        self.analytics.record_success()
        self._emit_name("resolution_completed", resolution)
        self._emit_name("goal_resumed", resolution, childTurnId=pending.child_turn_ids[-1] if pending.child_turn_ids else turn_id)
        return completed

    def resolve_relative_date(self, expression, *, reference_date, timezone="Asia/Seoul"):
        if not reference_date or not timezone:
            return None
        base = reference_date
        if isinstance(base, str):
            base = datetime.fromisoformat(base)
        try:
            zone = ZoneInfo(timezone)
        except ZoneInfoNotFoundError:
            if timezone != "Asia/Seoul":
                return None
            zone = datetime_timezone(timedelta(hours=9), name="Asia/Seoul")
        if base.tzinfo is None:
            base = base.replace(tzinfo=zone)
        text = str(expression).replace(" ", "")
        weekdays = {"월요일": 0, "화요일": 1, "수요일": 2, "목요일": 3, "금요일": 4, "토요일": 5, "일요일": 6}
        if text == "내일":
            return base + timedelta(days=1)
        match = next(((name, day) for name, day in weekdays.items() if name in text), None)
        if "다음주" in text and match:
            days = 7 - base.weekday() + match[1]
            return (base + timedelta(days=days)).astimezone(zone)
        return None

    def _clarify(self, request, reason, field, question, started, *, candidates=()):
        resolution = InputResolution(InputResolutionStatus.NEEDS_CLARIFICATION, reason,
            field=field, candidates=candidates, confidence=self._candidate_confidence(candidates),
            suggested_question=question, recoverable=True,
            goal_id=request.goal.goal_id, session_id=request.session_id)
        self.store.save(ClarificationSession(request.goal, resolution, request.session_id))
        self.analytics.record_clarification(reason)
        self._emit_name("ambiguity_detected", resolution)
        self._emit_name("clarification_requested", resolution)
        return self._finish(request, resolution, started, emit_completed=False)

    def _finish(self, request, resolution, started, emit_completed=True):
        latency = max(0.0, (self.clock() - started).total_seconds() * 1000)
        self.analytics.record_resolution(latency)
        if emit_completed:
            self._emit_name("resolution_completed", resolution, resolutionLatencyMs=latency)
        return resolution

    def _emit(self, name, request, **extra):
        trace_event(f"runtime.input_resolution.{name}", goalId=request.goal.goal_id,
            sessionId=request.session_id, **extra)

    def _emit_name(self, name, resolution, **extra):
        trace_event(f"runtime.input_resolution.{name}", goalId=resolution.goal_id,
            sessionId=resolution.session_id, status=resolution.status.value,
            reason=resolution.reason.value if resolution.reason else "", field=resolution.field,
            candidateCount=len(resolution.candidates), confidence=resolution.confidence, **extra)

    @staticmethod
    def _candidate_confidence(candidates):
        return max((item.confidence for item in candidates), default=0.0)

    @staticmethod
    def _candidate_question(field, candidates):
        labels = ", ".join(item.label or str(item.value) for item in candidates)
        return f"{labels} 중 누구를 선택할까요?" if field == "recipient" else f"{labels} 중 어느 항목인가요?"

    @staticmethod
    def _missing_question(field):
        return {
            "recipient": "누구에게 보낼까요?", "content": "어떤 내용을 보낼까요?",
            "target_event": "어느 일정을 말씀하시는 건가요?", "date": "언제인가요?",
            "time": "몇 시인가요?", "target_file": "어느 파일인가요?",
        }.get(field, f"{field} 값을 알려주세요.")

    @staticmethod
    def _low_confidence_question(text):
        return f"'{str(text).strip()}'라고 말씀하신 게 맞나요?"

    @staticmethod
    def _interpret(response, resolution):
        text = str(response or "").strip()
        if not text:
            return None, 0.0
        ordinals = {"첫 번째": 0, "첫번째": 0, "1번": 0, "두 번째": 1, "두번째": 1, "2번": 1, "세 번째": 2, "세번째": 2, "3번": 2}
        for token, index in ordinals.items():
            if token in text:
                if index < len(resolution.candidates):
                    return resolution.candidates[index].value, 1.0
                return None, 0.0
        if resolution.reason == InputResolutionReason.LOW_CONFIDENCE_TRANSCRIPT:
            if text.casefold() in {"응", "네", "예", "맞아", "yes"}:
                return True, 1.0
            if text.casefold() in {"아니", "아니요", "no"}:
                return False, 1.0
        if re.fullmatch(r"(?:오전|오후)?\s*\d{1,2}(?::\d{2})?시?", text):
            return text, 1.0
        return text, 0.9
