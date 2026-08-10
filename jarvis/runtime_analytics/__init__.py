"""Jarvis v1.5 incremental Runtime Analytics."""

from .aggregator import RuntimeAnalyticsAggregator, apply_sample, classify_failure, runtime_grade
from .handler import SafeRuntimeAnalyticsHandler
from .models import (
    AbilityMetrics, AnalyticsHealth, AnalyticsSample, DailyRuntimeReport, PeriodicRuntimeReview,
    CURRENT_ANALYTICS_SCHEMA_VERSION, DEFAULT_PERFORMANCE_BUDGETS,
    FailureCategory, PerformanceBudget, ProviderMetrics, RuntimeAchievement, RuntimeGrade, RuntimeMetrics,
)
from .repository import (
    InMemoryAnalyticsRepository, SQLiteAnalyticsMigrationRunner,
    SQLiteAnalyticsRepository,
)
from .serialization import achievement_to_dict, metrics_to_dict, report_to_dict, review_to_dict

__all__ = [
    "AbilityMetrics", "AnalyticsHealth", "AnalyticsSample", "DailyRuntimeReport", "PeriodicRuntimeReview",
    "CURRENT_ANALYTICS_SCHEMA_VERSION", "DEFAULT_PERFORMANCE_BUDGETS",
    "FailureCategory", "InMemoryAnalyticsRepository", "PerformanceBudget",
    "ProviderMetrics", "RuntimeAchievement", "RuntimeAnalyticsAggregator", "RuntimeGrade", "RuntimeMetrics",
    "SQLiteAnalyticsMigrationRunner", "SQLiteAnalyticsRepository",
    "SafeRuntimeAnalyticsHandler", "apply_sample", "classify_failure",
    "achievement_to_dict", "metrics_to_dict", "report_to_dict", "review_to_dict", "runtime_grade",
]
