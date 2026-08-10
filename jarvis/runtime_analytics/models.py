"""Immutable Runtime Analytics contracts derived from ExecutionSummary."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Mapping


CURRENT_ANALYTICS_SCHEMA_VERSION = 1


def utc_now():
    return datetime.now(timezone.utc)


class FailureCategory(str, Enum):
    PLANNER = "Planner"
    PROVIDER = "Provider"
    PERMISSION = "Permission"
    TIMEOUT = "Timeout"
    VERIFICATION = "Verification"
    MEMORY_PERSIST = "MemoryPersist"
    UNKNOWN = "Unknown"


@dataclass(frozen=True)
class RuntimeGrade:
    grade: str
    label: str


@dataclass(frozen=True)
class DailyRuntimeReport:
    date: str
    total_goals: int
    success_goals: int
    reliability_score: float | None
    runtime_score: float | None
    runtime_grade: RuntimeGrade | None
    top_ability: str
    top_provider: str
    bottleneck: str
    retry_count: int
    generated_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True)
class PeriodicRuntimeReview:
    period: str
    period_key: str
    total_goals: int
    success_goals: int
    success_rate: float
    reliability_score: float | None
    runtime_score: float | None
    runtime_grade: RuntimeGrade | None
    top_ability: str
    top_provider: str
    bottleneck: str
    biggest_improvement: str = "Not observed"
    improvement_percent: float | None = None
    best_day: str = "Not observed"
    worst_day: str = "Not observed"
    average_provider_latency_ms: float = 0.0
    memory_created: int = 0
    artifacts_created: int = 0
    generated_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True)
class RuntimeAchievement:
    achievement_id: str
    title: str
    description: str
    unlocked: bool
    progress: float
    target: float
    unlocked_at: str | None = None
    icon: str = "Trophy"


@dataclass(frozen=True)
class PerformanceBudget:
    metric_id: str
    threshold_ms: float
    display_name: str = ""


DEFAULT_PERFORMANCE_BUDGETS = MappingProxyType(
    {
        "openai_stt": PerformanceBudget("openai_stt", 1500.0, "OpenAI STT"),
        "planner": PerformanceBudget("planner", 300.0, "Planner"),
        "weather": PerformanceBudget("weather", 500.0, "Weather"),
        "calendar": PerformanceBudget("calendar", 800.0, "Calendar"),
        "memory": PerformanceBudget("memory", 100.0, "Memory Persist"),
    }
)


@dataclass(frozen=True)
class ProviderMetrics:
    provider_name: str
    calls: int = 0
    success: int = 0
    failure: int = 0
    total_latency_ms: float = 0.0
    max_latency_ms: float = 0.0

    @property
    def avg_latency_ms(self):
        return self.total_latency_ms / self.calls if self.calls else 0.0

    @property
    def success_rate(self):
        return self.success / self.calls if self.calls else 0.0


@dataclass(frozen=True)
class AbilityMetrics:
    ability: str
    executions: int = 0
    success: int = 0
    failure: int = 0
    total_duration_ms: float = 0.0

    @property
    def avg_duration_ms(self):
        return self.total_duration_ms / self.executions if self.executions else 0.0


@dataclass(frozen=True)
class AnalyticsSample:
    session_id: str
    occurred_at: datetime
    outcome: str
    duration_seconds: float
    planner_duration_ms: int
    verification_duration_seconds: float
    memory_duration_seconds: float
    artifact_duration_seconds: float
    retry_count: int
    verification_failures: int
    permission_requests: int
    memory_created: int
    artifacts_created: int
    provider_metrics: tuple[dict, ...] = ()
    ability_metrics: tuple[dict, ...] = ()
    failure_category: FailureCategory | None = None
    verification_observed: bool = False


@dataclass(frozen=True)
class RuntimeMetrics:
    period: str
    period_key: str
    total_goals: int = 0
    success_goals: int = 0
    failed_goals: int = 0
    total_execution_seconds: float = 0.0
    total_planner_ms: float = 0.0
    total_verification_seconds: float = 0.0
    total_memory_seconds: float = 0.0
    total_artifact_seconds: float = 0.0
    total_retries: int = 0
    verification_failures: int = 0
    permissions_requested: int = 0
    memory_created: int = 0
    artifacts_created: int = 0
    memory_searches: int = 0
    memory_search_failures: int = 0
    memory_search_latency_ms: float = 0.0
    memory_candidates: int = 0
    memory_hints_selected: int = 0
    memory_hints_used: int = 0
    memory_revalidation_failures: int = 0
    providers: Mapping[str, ProviderMetrics] = field(default_factory=dict)
    abilities: Mapping[str, AbilityMetrics] = field(default_factory=dict)
    failures: Mapping[str, int] = field(default_factory=dict)
    reliability_score: float | None = None
    runtime_score: float | None = None
    bottleneck: str = ""
    budget_warnings: tuple[str, ...] = ()
    schema_version: int = CURRENT_ANALYTICS_SCHEMA_VERSION
    updated_at: datetime = field(default_factory=utc_now)
    memory_used: int = 0
    memory_promoted: int = 0
    memory_archived: int = 0
    memory_expired: int = 0
    memory_deleted: int = 0
    memory_revalidation_passed: int = 0

    def __post_init__(self):
        object.__setattr__(self, "providers", MappingProxyType(dict(self.providers)))
        object.__setattr__(self, "abilities", MappingProxyType(dict(self.abilities)))
        object.__setattr__(self, "failures", MappingProxyType(dict(self.failures)))
        object.__setattr__(self, "budget_warnings", tuple(self.budget_warnings))

    @property
    def success_rate(self):
        return self.success_goals / self.total_goals if self.total_goals else 0.0

    @property
    def avg_execution_seconds(self):
        return self.total_execution_seconds / self.total_goals if self.total_goals else 0.0

    @property
    def avg_planner_ms(self):
        return self.total_planner_ms / self.total_goals if self.total_goals else 0.0

    @property
    def avg_verification_ms(self):
        return self.total_verification_seconds * 1000 / self.total_goals if self.total_goals else 0.0

    @property
    def avg_retries(self):
        return self.total_retries / self.total_goals if self.total_goals else 0.0

    @property
    def avg_memory_search_latency_ms(self):
        return self.memory_search_latency_ms / self.memory_searches if self.memory_searches else 0.0


@dataclass(frozen=True)
class AnalyticsHealth:
    healthy: bool = True
    processed_summaries: int = 0
    aggregation_failures: int = 0
    last_aggregated_at: datetime | None = None
    last_error_type: str = ""


def period_key(value: datetime, period="Daily"):
    value = value.astimezone(timezone.utc)
    if period == "Daily":
        return value.date().isoformat()
    if period == "Weekly":
        year, week, _ = value.isocalendar()
        return f"{year}-W{week:02d}"
    return value.strftime("%Y-%m")
