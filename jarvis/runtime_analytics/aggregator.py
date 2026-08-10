"""Incremental, idempotent aggregation of immutable ExecutionSummary data."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock

from jarvis.graph_execution import ExecutionOutcome, ExecutionSummary
from jarvis.graph_execution.reliability import VerificationStatus

from .models import (
    AbilityMetrics,
    AnalyticsHealth,
    AnalyticsSample,
    DailyRuntimeReport,
    DEFAULT_PERFORMANCE_BUDGETS,
    FailureCategory,
    ProviderMetrics,
    PeriodicRuntimeReview,
    RuntimeGrade,
    RuntimeAchievement,
    RuntimeMetrics,
    period_key,
    utc_now,
)


SUCCESS_OUTCOMES = {ExecutionOutcome.SUCCEEDED.value, ExecutionOutcome.PARTIAL.value}


class RuntimeAnalyticsAggregator:
    def __init__(self, repository, *, budgets=None):
        self.repository = repository
        self.budgets = dict(budgets or DEFAULT_PERFORMANCE_BUDGETS)
        self.health = AnalyticsHealth()
        self.lock = RLock()

    def record(self, summary, *, occurred_at=None):
        if isinstance(summary, dict):
            summary = ExecutionSummary.from_dict(summary)
        occurred_at = occurred_at or utc_now()
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        sample = sample_from_summary(summary, occurred_at)
        with self.lock:
            if not self.repository.add_sample(sample.session_id):
                return self.repository.get_snapshot("Daily", period_key(occurred_at))
            updated = None
            for period in ("Daily", "Weekly", "Monthly"):
                key = period_key(occurred_at, period)
                current = self.repository.get_snapshot(period, key) or RuntimeMetrics(period, key)
                period_metrics = apply_sample(current, sample, self.budgets)
                self.repository.save_snapshot(period_metrics)
                if period == "Daily":
                    updated = period_metrics
            self.health = AnalyticsHealth(True, self.health.processed_summaries + 1, self.health.aggregation_failures, utc_now(), "")
            return updated

    def record_failure(self, error):
        self.health = AnalyticsHealth(
            False, self.health.processed_summaries,
            self.health.aggregation_failures + 1,
            self.health.last_aggregated_at, type(error).__name__,
        )

    def record_memory_assist(self, event_type, payload, *, occurred_at=None):
        """Incrementally observe Memory Assist without affecting execution."""
        occurred_at = occurred_at or utc_now()
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        lowered = str(event_type).casefold()
        with self.lock:
            updated = None
            for period in ("Daily", "Weekly", "Monthly"):
                key = period_key(occurred_at, period)
                current = self.repository.get_snapshot(period, key) or RuntimeMetrics(period, key)
                changes = {}
                if lowered.endswith("memory_search_started"):
                    changes["memory_searches"] = current.memory_searches + 1
                elif lowered.endswith("memory_search_failed"):
                    changes["memory_search_failures"] = current.memory_search_failures + 1
                elif lowered.endswith("memory_search_completed"):
                    changes.update(
                        memory_search_latency_ms=current.memory_search_latency_ms + float(payload.get("searchLatencyMs", 0)),
                        memory_candidates=current.memory_candidates + int(payload.get("candidateCount", 0)),
                        memory_hints_selected=current.memory_hints_selected + int(payload.get("selectedHintCount", 0)),
                        memory_revalidation_failures=current.memory_revalidation_failures + int(payload.get("revalidationFailed", 0)),
                    )
                elif lowered.endswith("memory_hints_used"):
                    changes["memory_hints_used"] = current.memory_hints_used + int(payload.get("usedHintCount", 0))
                if not changes:
                    return None
                current = replace(current, **changes, updated_at=utc_now())
                self.repository.save_snapshot(current)
                if period == "Daily":
                    updated = current
            return updated

    def record_memory_lifecycle(self, event_type, payload, *, occurred_at=None):
        occurred_at = occurred_at or utc_now()
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        suffix = str(event_type).casefold().rsplit(".", 1)[-1]
        fields = {
            "used": "memory_used", "promoted": "memory_promoted",
            "archived": "memory_archived", "expired": "memory_expired",
            "deleted": "memory_deleted",
            "revalidation_passed": "memory_revalidation_passed",
        }
        field = fields.get(suffix)
        if field is None:
            return None
        with self.lock:
            daily = None
            for period in ("Daily", "Weekly", "Monthly"):
                key = period_key(occurred_at, period)
                current = self.repository.get_snapshot(period, key) or RuntimeMetrics(period, key)
                current = replace(current, **{field: getattr(current, field) + 1}, updated_at=utc_now())
                self.repository.save_snapshot(current)
                if period == "Daily":
                    daily = current
            return daily

    def current(self, now=None):
        now = now or utc_now()
        return self.repository.get_snapshot("Daily", period_key(now)) or RuntimeMetrics("Daily", period_key(now))

    def trends(self, days=7):
        return list(reversed(self.repository.list_snapshots("Daily", int(days))))

    def trend_signals(self, days=7):
        snapshots = self.trends(days)
        if len(snapshots) < 2:
            return []
        signals = []
        provider_names = sorted({name for item in snapshots for name in item.providers})
        for name in provider_names:
            values = [item.providers[name].avg_latency_ms for item in snapshots if name in item.providers]
            signal = _trend_signal("ProviderLatency", name, values, "ms")
            if signal:
                signals.append(signal)
        memory = _trend_signal(
            "MemoryVolume", "Memory", [item.memory_created for item in snapshots], "records",
        )
        if memory:
            signals.append(memory)
        return sorted(signals, key=lambda item: abs(item["changePercent"]), reverse=True)

    def daily_report(self, day=None):
        day = day or utc_now()
        key = day if isinstance(day, str) else period_key(day)
        metrics = self.repository.get_snapshot("Daily", key) or RuntimeMetrics("Daily", key)
        top_provider = max(metrics.providers.values(), key=lambda item: item.calls, default=None)
        top_ability = max(metrics.abilities.values(), key=lambda item: item.executions, default=None)
        return DailyRuntimeReport(
            key, metrics.total_goals, metrics.success_goals,
            metrics.reliability_score, metrics.runtime_score,
            runtime_grade(metrics.runtime_score),
            top_ability.ability if top_ability else "Not observed",
            top_provider.provider_name if top_provider else "Not observed",
            metrics.bottleneck or "Not observed", metrics.total_retries,
        )

    def periodic_review(self, period, key=None):
        normalized = str(period).capitalize()
        if normalized not in {"Weekly", "Monthly"}:
            raise ValueError("Review period must be Weekly or Monthly.")
        now = utc_now()
        key = key or period_key(now, normalized)
        metrics = self.repository.get_snapshot(normalized, key) or RuntimeMetrics(normalized, key)
        snapshots = self.repository.list_snapshots(normalized, 120)
        previous = next((item for item in snapshots if item.period_key < key), None)
        improvement, improvement_percent = phase_improvement(metrics, previous)
        daily = [
            item for item in self.repository.list_snapshots("Daily", 400)
            if _daily_in_period(item.period_key, normalized, key)
        ]
        observed_daily = [item for item in daily if item.runtime_score is not None]
        best = max(observed_daily, key=lambda item: (item.runtime_score, item.success_rate), default=None)
        worst = min(observed_daily, key=lambda item: (item.runtime_score, item.success_rate), default=None)
        top_provider = max(metrics.providers.values(), key=lambda item: item.calls, default=None)
        top_ability = max(metrics.abilities.values(), key=lambda item: item.executions, default=None)
        calls = sum(item.calls for item in metrics.providers.values())
        latency = sum(item.total_latency_ms for item in metrics.providers.values()) / calls if calls else 0.0
        return PeriodicRuntimeReview(
            normalized, key, metrics.total_goals, metrics.success_goals,
            metrics.success_rate, metrics.reliability_score, metrics.runtime_score,
            runtime_grade(metrics.runtime_score),
            top_ability.ability if top_ability else "Not observed",
            top_provider.provider_name if top_provider else "Not observed",
            metrics.bottleneck or "Not observed", improvement, improvement_percent,
            best.period_key if best else "Not observed",
            worst.period_key if worst else "Not observed",
            round(latency, 2), metrics.memory_created, metrics.artifacts_created,
        )

    def achievements(self):
        daily = list(reversed(self.repository.list_snapshots("Daily", 10000)))
        successful_goals = 0
        executions = 0
        total_goals = 0
        weighted_reliability = 0.0
        failure_free_streak = 0
        max_failure_free_streak = 0
        first_goal_100 = first_execution_1000 = first_reliability_99 = None
        first_streak_7 = first_zero_retry = None
        previous_day = None
        for item in daily:
            successful_goals += item.success_goals
            executions += sum(value.executions for value in item.abilities.values())
            total_goals += item.total_goals
            weighted_reliability += (item.reliability_score or 0.0) * item.total_goals
            current_day = datetime.fromisoformat(item.period_key).date()
            if previous_day is not None and (current_day - previous_day).days != 1:
                failure_free_streak = 0
            if item.total_goals and item.failed_goals == 0:
                failure_free_streak += 1
                max_failure_free_streak = max(max_failure_free_streak, failure_free_streak)
            else:
                failure_free_streak = 0
            previous_day = current_day
            reliability = weighted_reliability / total_goals if total_goals else 0.0
            if successful_goals >= 100 and first_goal_100 is None:
                first_goal_100 = item.period_key
            if executions >= 1000 and first_execution_1000 is None:
                first_execution_1000 = item.period_key
            if total_goals >= 10 and reliability >= 99 and first_reliability_99 is None:
                first_reliability_99 = item.period_key
            if failure_free_streak >= 7 and first_streak_7 is None:
                first_streak_7 = item.period_key
            if item.total_goals and item.total_retries == 0 and first_zero_retry is None:
                first_zero_retry = item.period_key
        reliability = weighted_reliability / total_goals if total_goals else 0.0
        return (
            _achievement("goals-100", "100 Goals Completed", "Complete 100 Goals successfully.", successful_goals, 100, first_goal_100),
            _achievement("failure-free-7", "7 Days Without Failure", "Maintain seven consecutive active days without a failed Goal.", max_failure_free_streak, 7, first_streak_7),
            _achievement("reliability-99", "99% Reliability", "Reach 99% aggregate Reliability after at least 10 Goals.", reliability, 99, first_reliability_99),
            _achievement("executions-1000", "First 1000 Executions", "Complete 1,000 Ability executions.", executions, 1000, first_execution_1000),
            _achievement("zero-retry-day", "Zero Retry Day", "Complete an active day without a Retry.", 1 if first_zero_retry else 0, 1, first_zero_retry),
        )


def sample_from_summary(summary, occurred_at):
    return AnalyticsSample(
        summary.session_id, occurred_at, summary.outcome.value,
        summary.duration_seconds, summary.planner_duration_ms,
        summary.verification_duration_seconds, summary.memory_duration_seconds,
        summary.artifact_duration_seconds, summary.retry_count,
        summary.verification_failures, summary.permission_requests,
        summary.memory_created, len(summary.artifacts),
        summary.provider_metrics, summary.ability_metrics,
        classify_failure(summary),
        summary.goal_verification_status
        not in {VerificationStatus.SKIPPED, VerificationStatus.INCONCLUSIVE},
    )


def classify_failure(summary):
    if summary.outcome.value in SUCCESS_OUTCOMES:
        return None
    if summary.outcome == ExecutionOutcome.PERMISSION_DENIED:
        return FailureCategory.PERMISSION
    if summary.outcome == ExecutionOutcome.VERIFICATION_FAILED or summary.verification_failures:
        return FailureCategory.VERIFICATION
    errors = [str(item.get("errorCategory", "")) for item in summary.provider_metrics]
    normalized = {value.replace("_", "").replace(" ", "").lower() for value in errors}
    if "planner" in normalized or "planning" in normalized:
        return FailureCategory.PLANNER
    if "memorypersist" in normalized or "memorypersistence" in normalized:
        return FailureCategory.MEMORY_PERSIST
    if "timeout" in normalized:
        return FailureCategory.TIMEOUT
    if any(value and value != "None" for value in errors):
        return FailureCategory.PROVIDER
    return FailureCategory.UNKNOWN


def apply_sample(metrics, sample, budgets):
    succeeded = sample.outcome in SUCCESS_OUTCOMES
    providers = dict(metrics.providers)
    for item in sample.provider_metrics:
        name = str(item.get("providerName") or "unknown")
        current = providers.get(name, ProviderMetrics(name))
        latency = max(0.0, float(item.get("durationSeconds", 0.0)) * 1000)
        ok = bool(item.get("success", False))
        providers[name] = ProviderMetrics(
            name, current.calls + 1, current.success + int(ok),
            current.failure + int(not ok), current.total_latency_ms + latency,
            max(current.max_latency_ms, latency),
        )
    abilities = dict(metrics.abilities)
    for item in sample.ability_metrics:
        name = str(item.get("ability") or "unknown")
        current = abilities.get(name, AbilityMetrics(name))
        duration = max(0.0, float(item.get("durationSeconds", 0.0)) * 1000)
        ok = bool(item.get("success", False))
        abilities[name] = AbilityMetrics(
            name, current.executions + 1, current.success + int(ok),
            current.failure + int(not ok), current.total_duration_ms + duration,
        )
    failures = dict(metrics.failures)
    if sample.failure_category is not None:
        key = sample.failure_category.value
        failures[key] = failures.get(key, 0) + 1
    total = metrics.total_goals + 1
    success_count = metrics.success_goals + int(succeeded)
    retry_rate = min(1.0, (metrics.total_retries + sample.retry_count) / total)
    timeout_count = failures.get(FailureCategory.TIMEOUT.value, 0)
    verification_rate = max(0.0, 1 - (metrics.verification_failures + sample.verification_failures) / total)
    reliability_components = [((success_count / total), .65), ((1 - retry_rate), .10), (max(0.0, 1 - timeout_count / total), .05)]
    if sample.verification_observed or metrics.total_verification_seconds > 0:
        reliability_components.append((verification_rate, .20))
    reliability_weight = sum(weight for _, weight in reliability_components)
    reliability = 100 * sum(value * weight for value, weight in reliability_components) / reliability_weight
    phase_totals = {
        "Planner": metrics.total_planner_ms + sample.planner_duration_ms,
        "Execution": (metrics.total_execution_seconds + sample.duration_seconds) * 1000,
        "Verification": (metrics.total_verification_seconds + sample.verification_duration_seconds) * 1000,
        "Memory": (metrics.total_memory_seconds + sample.memory_duration_seconds) * 1000,
        "Artifact": (metrics.total_artifact_seconds + sample.artifact_duration_seconds) * 1000,
    }
    bottleneck = max(phase_totals, key=phase_totals.get) if any(phase_totals.values()) else ""
    warnings = budget_warnings(
        providers, (metrics.total_planner_ms + sample.planner_duration_ms) / total,
        (metrics.total_memory_seconds + sample.memory_duration_seconds) * 1000 / total,
        budgets,
    )
    provider_calls = sum(item.calls for item in providers.values())
    provider_success = sum(item.success for item in providers.values())
    provider_score = provider_success / provider_calls if provider_calls else None
    latency_score = latency_budget_score(providers, budgets) if provider_calls else None
    verification_score = max(
        0.0, 1 - (metrics.verification_failures + sample.verification_failures) / total,
    )
    score_components = [((success_count / total), .40), ((1 - retry_rate), .15)]
    if latency_score is not None:
        score_components.append((latency_score, .20))
    if sample.verification_observed or metrics.total_verification_seconds > 0:
        score_components.append((verification_score, .15))
    if provider_score is not None:
        score_components.append((provider_score, .10))
    score_weight = sum(weight for _, weight in score_components)
    runtime_score = 100 * sum(value * weight for value, weight in score_components) / score_weight
    return RuntimeMetrics(
        metrics.period, metrics.period_key, total, success_count,
        metrics.failed_goals + int(not succeeded),
        metrics.total_execution_seconds + sample.duration_seconds,
        metrics.total_planner_ms + sample.planner_duration_ms,
        metrics.total_verification_seconds + sample.verification_duration_seconds,
        metrics.total_memory_seconds + sample.memory_duration_seconds,
        metrics.total_artifact_seconds + sample.artifact_duration_seconds,
        metrics.total_retries + sample.retry_count,
        metrics.verification_failures + sample.verification_failures,
        metrics.permissions_requested + sample.permission_requests,
        metrics.memory_created + sample.memory_created,
        metrics.artifacts_created + sample.artifacts_created,
        metrics.memory_searches,
        metrics.memory_search_failures,
        metrics.memory_search_latency_ms,
        metrics.memory_candidates,
        metrics.memory_hints_selected,
        metrics.memory_hints_used,
        metrics.memory_revalidation_failures,
        providers, abilities, failures, round(reliability, 2), round(runtime_score, 2), bottleneck,
        tuple(warnings), metrics.schema_version, utc_now(),
    )


def latency_budget_score(providers, budgets):
    if not providers:
        return 1.0
    scores = []
    for name, item in providers.items():
        lowered = name.lower()
        key = "weather" if "weather" in lowered else "calendar" if "calendar" in lowered else "openai_stt" if "stt" in lowered else ""
        budget = budgets.get(key)
        if budget is None or item.avg_latency_ms <= 0:
            scores.append(1.0)
        else:
            scores.append(min(1.0, budget.threshold_ms / item.avg_latency_ms))
    return sum(scores) / len(scores)


def _trend_signal(kind, subject, values, unit):
    if len(values) < 2:
        return None
    split = max(1, len(values) // 2)
    earlier = sum(values[:split]) / split
    recent_values = values[split:]
    recent = sum(recent_values) / len(recent_values) if recent_values else values[-1]
    if earlier == 0:
        change = 100.0 if recent > 0 else 0.0
    else:
        change = (recent - earlier) / earlier * 100
    if abs(change) < 5:
        return None
    return {
        "kind": kind, "subject": subject,
        "direction": "Increasing" if change > 0 else "Decreasing",
        "changePercent": round(change, 1), "earlierAverage": round(earlier, 2),
        "recentAverage": round(recent, 2), "unit": unit,
        "sampleCount": len(values),
    }


def runtime_grade(score):
    if score is None:
        return None
    score = float(score)
    if score >= 97:
        return RuntimeGrade("A+", "Excellent")
    if score >= 90:
        return RuntimeGrade("A", "Healthy")
    if score >= 80:
        return RuntimeGrade("B", "Watch")
    if score >= 70:
        return RuntimeGrade("C", "Warning")
    return RuntimeGrade("D", "Critical")


def phase_improvement(current, previous):
    if previous is None or previous.total_goals == 0 or current.total_goals == 0:
        return "Not observed", None
    current_values = _phase_averages(current)
    previous_values = _phase_averages(previous)
    changes = {
        name: (current_values[name] - value) / value * 100
        for name, value in previous_values.items() if value > 0
    }
    improvements = {name: change for name, change in changes.items() if change < 0}
    if not improvements:
        return "Not observed", None
    name = min(improvements, key=improvements.get)
    return name, round(improvements[name], 1)


def _phase_averages(metrics):
    total = max(1, metrics.total_goals)
    return {
        "Planner": metrics.total_planner_ms / total,
        "Execution": metrics.total_execution_seconds * 1000 / total,
        "Verification": metrics.total_verification_seconds * 1000 / total,
        "Memory": metrics.total_memory_seconds * 1000 / total,
        "Artifact": metrics.total_artifact_seconds * 1000 / total,
    }


def _daily_in_period(day_key, period, key):
    try:
        day = datetime.fromisoformat(day_key).replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return period_key(day, period) == key


def _achievement(achievement_id, title, description, progress, target, unlocked_at):
    return RuntimeAchievement(
        achievement_id, title, description, unlocked_at is not None,
        round(min(float(progress), float(target)), 2), float(target), unlocked_at,
    )


def budget_warnings(providers, avg_planner_ms, avg_memory_ms, budgets):
    warnings = []
    if avg_planner_ms > budgets["planner"].threshold_ms:
        warnings.append("planner")
    if avg_memory_ms > budgets["memory"].threshold_ms:
        warnings.append("memory")
    for name, item in providers.items():
        key = "weather" if "weather" in name.lower() else "calendar" if "calendar" in name.lower() else "openai_stt" if "stt" in name.lower() else ""
        if key and item.avg_latency_ms > budgets[key].threshold_ms:
            warnings.append(name)
    return sorted(set(warnings))
