"""Deterministic lifecycle policy for immutable execution memories."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum

from jarvis.core.events import BaseEvent


def utc_now():
    return datetime.now(timezone.utc)


class MemoryLifecycleState(str, Enum):
    ACTIVE = "ACTIVE"
    PROMOTED = "PROMOTED"
    ARCHIVED = "ARCHIVED"
    EXPIRED = "EXPIRED"
    DELETED = "DELETED"


class MemoryScope(str, Enum):
    EXECUTION = "EXECUTION"
    PLANNER_HINT = "PLANNER_HINT"
    USER_PREFERENCE = "USER_PREFERENCE"
    EXTERNAL_STATE = "EXTERNAL_STATE"
    PERMISSION_HISTORY = "PERMISSION_HISTORY"


@dataclass(frozen=True)
class MemoryLifecycleMetadata:
    record_id: str
    lifecycle_state: MemoryLifecycleState = MemoryLifecycleState.ACTIVE
    scope: MemoryScope = MemoryScope.EXECUTION
    created_at: datetime = field(default_factory=utc_now)
    last_accessed_at: datetime | None = None
    last_used_at: datetime | None = None
    access_count: int = 0
    selected_count: int = 0
    used_count: int = 0
    revalidation_passed: int = 0
    revalidation_failed: int = 0
    success_count: int = 0
    failure_count: int = 0
    confidence_score: int = 50
    expires_at: datetime | None = None
    automatic_deletion_allowed: bool = False
    state_changed_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True)
class MemoryLifecyclePolicy:
    promotion_used_count: int = 3
    promotion_revalidation_passed: int = 3
    promotion_success_count: int = 3
    archive_after_days: int = 90
    external_state_ttl_days: int = 1
    execution_ttl_days: int = 365
    planner_hint_ttl_days: int = 90
    expired_retention_days: int = 30

    def ttl_days(self, scope):
        return {
            MemoryScope.EXTERNAL_STATE: self.external_state_ttl_days,
            MemoryScope.PLANNER_HINT: self.planner_hint_ttl_days,
            MemoryScope.EXECUTION: self.execution_ttl_days,
        }.get(scope)


class MemoryLifecycleService:
    """Updates mutable operating metadata without mutating source records."""

    def __init__(self, repository, *, policy=None, event_bus=None):
        self.repository = repository
        self.policy = policy or MemoryLifecyclePolicy()
        self.event_bus = event_bus

    def ensure_created(self, record, *, scope=MemoryScope.EXECUTION, correlation_id=""):
        current = self.repository.get_lifecycle(record.record_id)
        if current is not None:
            return current
        ttl = self.policy.ttl_days(scope)
        expires = record.retention_policy.expires_at
        if expires is None and ttl is not None:
            expires = record.created_at + timedelta(days=ttl)
        metadata = MemoryLifecycleMetadata(
            record.record_id, scope=scope, created_at=record.created_at,
            expires_at=expires, state_changed_at=record.created_at,
            automatic_deletion_allowed=record.retention_policy.allow_automatic_deletion,
            updated_at=record.created_at,
        )
        self.repository.save_lifecycle(metadata)
        self._emit("runtime.memory.created", metadata, correlation_id=correlation_id)
        return metadata

    def record_access(self, record_id, *, selected=False, now=None, correlation_id=""):
        now = now or utc_now()
        current = self._required(record_id)
        updated = replace(
            current, last_accessed_at=now,
            access_count=current.access_count + 1,
            selected_count=current.selected_count + int(selected),
            updated_at=now,
        )
        self.repository.save_lifecycle(updated)
        self._emit("runtime.memory.accessed", updated, selected=selected, correlation_id=correlation_id)
        return updated

    def record_revalidation(self, record_id, *, passed, now=None, correlation_id=""):
        now = now or utc_now()
        current = self._required(record_id)
        confidence = current.confidence_score + (5 if passed else -20)
        updated = replace(
            current,
            revalidation_passed=current.revalidation_passed + int(passed),
            revalidation_failed=current.revalidation_failed + int(not passed),
            confidence_score=max(0, min(100, confidence)), updated_at=now,
        )
        self.repository.save_lifecycle(updated)
        self._emit(
            "runtime.memory.revalidation_passed" if passed else "runtime.memory.revalidation_failed",
            updated,
            correlation_id=correlation_id,
        )
        return updated

    def record_use(self, record_id, *, revalidation_passed=None, succeeded=None, now=None, correlation_id=""):
        now = now or utc_now()
        current = self._required(record_id)
        confidence = current.confidence_score
        if revalidation_passed is not None:
            confidence += 5 if revalidation_passed else -20
        if succeeded is True:
            confidence += 5
        elif succeeded is False:
            confidence -= 10
        updated = replace(
            current, last_used_at=now, used_count=current.used_count + 1,
            revalidation_passed=current.revalidation_passed + int(revalidation_passed is True),
            revalidation_failed=current.revalidation_failed + int(revalidation_passed is False),
            success_count=current.success_count + int(succeeded is True),
            failure_count=current.failure_count + int(succeeded is False),
            confidence_score=max(0, min(100, confidence)), updated_at=now,
        )
        self.repository.save_lifecycle(updated)
        self._emit("runtime.memory.used", updated, succeeded=succeeded, correlation_id=correlation_id)
        return self.evaluate_record(record_id, now=now, correlation_id=correlation_id)

    def evaluate(self, *, now=None, correlation_id=""):
        now = now or utc_now()
        changed = []
        for record in self.repository.list(limit=100000, include_inactive=True):
            before = self.ensure_created(record)
            after = self.evaluate_record(record.record_id, now=now, correlation_id=correlation_id)
            if after.lifecycle_state != before.lifecycle_state:
                changed.append(after)
        self._emit_evaluated(now, len(changed), correlation_id=correlation_id)
        return tuple(changed)

    def evaluate_record(self, record_id, *, now=None, correlation_id=""):
        now = now or utc_now()
        current = self._required(record_id)
        target = current.lifecycle_state
        if target == MemoryLifecycleState.DELETED:
            return current
        if target == MemoryLifecycleState.EXPIRED:
            if (current.automatic_deletion_allowed and
                    now - current.state_changed_at >= timedelta(days=self.policy.expired_retention_days)):
                target = MemoryLifecycleState.DELETED
        elif current.expires_at is not None and now >= current.expires_at:
            target = MemoryLifecycleState.EXPIRED
        elif target in {MemoryLifecycleState.ACTIVE, MemoryLifecycleState.PROMOTED}:
            reference = current.last_used_at or current.created_at
            if now - reference >= timedelta(days=self.policy.archive_after_days):
                target = MemoryLifecycleState.ARCHIVED
            elif self._eligible_for_promotion(current):
                target = MemoryLifecycleState.PROMOTED
        if target == current.lifecycle_state:
            return current
        updated = replace(current, lifecycle_state=target, state_changed_at=now, updated_at=now)
        self.repository.save_lifecycle(updated)
        self._emit(f"runtime.memory.{target.value.casefold()}", updated, correlation_id=correlation_id)
        return updated

    def soft_delete(self, record_id, *, now=None, correlation_id=""):
        now = now or utc_now()
        current = self._required(record_id)
        updated = replace(
            current, lifecycle_state=MemoryLifecycleState.DELETED,
            state_changed_at=now, updated_at=now,
        )
        self.repository.save_lifecycle(updated)
        self._emit("runtime.memory.deleted", updated, correlation_id=correlation_id)
        return updated

    def health(self):
        items = self.repository.list_lifecycle(limit=100000)
        counts = {state.value: 0 for state in MemoryLifecycleState}
        for item in items:
            counts[item.lifecycle_state.value] += 1
        passed = sum(item.revalidation_passed for item in items)
        failed = sum(item.revalidation_failed for item in items)
        used = sum(item.used_count for item in items)
        selected = sum(item.selected_count for item in items)
        return {
            "counts": counts,
            "promotionRate": round(100 * counts["PROMOTED"] / max(1, len(items)), 1),
            "revalidationSuccessRate": round(100 * passed / max(1, passed + failed), 1),
            "memoryHitRate": round(100 * min(used, selected) / max(1, selected), 1),
            "total": len(items),
        }

    def activity(self, limit=20):
        return tuple(sorted(
            self.repository.list_lifecycle(limit=100000),
            key=lambda item: item.state_changed_at, reverse=True,
        )[: max(1, int(limit))])

    def _eligible_for_promotion(self, item):
        return (
            item.scope != MemoryScope.PERMISSION_HISTORY
            and item.used_count >= self.policy.promotion_used_count
            and item.revalidation_passed >= self.policy.promotion_revalidation_passed
            and item.success_count >= self.policy.promotion_success_count
        )

    def _required(self, record_id):
        item = self.repository.get_lifecycle(record_id)
        if item is None:
            record = self.repository.get(record_id)
            if record is None:
                raise KeyError(record_id)
            item = self.ensure_created(record)
        return item

    def _emit(self, event_type, metadata, correlation_id="", **extra):
        if self.event_bus is None:
            return
        try:
            self.event_bus.publish(BaseEvent(
                event_type, "ExecutionMemory", metadata.record_id,
                payload={"recordId": metadata.record_id,
                         "lifecycleState": metadata.lifecycle_state.value,
                         "scope": metadata.scope.value, **extra},
                correlation_id=correlation_id,
            ))
        except Exception:
            pass

    def _emit_evaluated(self, now, changed_count, correlation_id=""):
        if self.event_bus is None:
            return
        try:
            self.event_bus.publish(BaseEvent(
                "runtime.memory.lifecycle_evaluated", "MemoryLifecycle", now.isoformat(),
                payload={"evaluatedAt": now.isoformat(), "changedCount": changed_count},
                correlation_id=correlation_id,
            ))
        except Exception:
            pass
