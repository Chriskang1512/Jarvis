"""In-process analytics for the input resolution lifecycle."""

from dataclasses import dataclass, replace
from threading import RLock

from .models import InputResolutionReason


@dataclass(frozen=True)
class ResolutionMetrics:
    clarification_count: int = 0
    clarification_success_count: int = 0
    repeated_clarification_count: int = 0
    ambiguous_entity_count: int = 0
    missing_input_count: int = 0
    low_confidence_stt_count: int = 0
    abandoned_clarification_count: int = 0
    resolution_count: int = 0
    total_resolution_latency_ms: float = 0.0

    @property
    def clarification_success_rate(self):
        return self.clarification_success_count / self.clarification_count if self.clarification_count else 0.0

    @property
    def repeated_clarification_rate(self):
        return self.repeated_clarification_count / self.clarification_count if self.clarification_count else 0.0

    @property
    def average_resolution_latency_ms(self):
        return self.total_resolution_latency_ms / self.resolution_count if self.resolution_count else 0.0


class ResolutionAnalytics:
    def __init__(self):
        self._metrics = ResolutionMetrics()
        self._lock = RLock()

    def current(self):
        with self._lock:
            return self._metrics

    def record_clarification(self, reason, *, repeated=False):
        with self._lock:
            changes = {"clarification_count": self._metrics.clarification_count + 1}
            if repeated:
                changes["repeated_clarification_count"] = self._metrics.repeated_clarification_count + 1
            reason_fields = {
                InputResolutionReason.AMBIGUOUS_ENTITY: "ambiguous_entity_count",
                InputResolutionReason.MISSING_INPUT: "missing_input_count",
                InputResolutionReason.LOW_CONFIDENCE_TRANSCRIPT: "low_confidence_stt_count",
            }
            field = reason_fields.get(reason)
            if field:
                changes[field] = getattr(self._metrics, field) + 1
            self._metrics = replace(self._metrics, **changes)

    def record_success(self):
        with self._lock:
            self._metrics = replace(self._metrics, clarification_success_count=self._metrics.clarification_success_count + 1)

    def record_resolution(self, latency_ms):
        with self._lock:
            self._metrics = replace(
                self._metrics,
                resolution_count=self._metrics.resolution_count + 1,
                total_resolution_latency_ms=self._metrics.total_resolution_latency_ms + max(0.0, float(latency_ms)),
            )

    def record_abandoned(self):
        with self._lock:
            self._metrics = replace(self._metrics, abandoned_clarification_count=self._metrics.abandoned_clarification_count + 1)
