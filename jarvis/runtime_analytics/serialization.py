"""JSON-safe Analytics serialization."""

from datetime import datetime

from .models import AbilityMetrics, DailyRuntimeReport, FailureCategory, PeriodicRuntimeReview, ProviderMetrics, RuntimeAchievement, RuntimeMetrics


def metrics_to_dict(value):
    return {
        "schemaVersion": value.schema_version,
        "period": value.period,
        "periodKey": value.period_key,
        "totalGoals": value.total_goals,
        "successGoals": value.success_goals,
        "failedGoals": value.failed_goals,
        "successRate": value.success_rate,
        "avgExecutionTime": value.avg_execution_seconds,
        "avgPlannerTimeMs": value.avg_planner_ms,
        "avgVerificationTimeMs": value.avg_verification_ms,
        "avgRetries": value.avg_retries,
        "retryCount": value.total_retries,
        "verificationFailures": value.verification_failures,
        "permissions": value.permissions_requested,
        "memoryCreated": value.memory_created,
        "artifactsCreated": value.artifacts_created,
        "memoryAssist": {
            "searches": value.memory_searches,
            "failures": value.memory_search_failures,
            "avgLatencyMs": value.avg_memory_search_latency_ms,
            "candidates": value.memory_candidates,
            "hintsSelected": value.memory_hints_selected,
            "hintsUsed": value.memory_hints_used,
            "revalidationFailures": value.memory_revalidation_failures,
        },
        "memoryLifecycle": {
            "used": value.memory_used,
            "promoted": value.memory_promoted,
            "archived": value.memory_archived,
            "expired": value.memory_expired,
            "deleted": value.memory_deleted,
            "revalidationPassed": value.memory_revalidation_passed,
        },
        "reliabilityScore": value.reliability_score,
        "runtimeScore": value.runtime_score,
        "bottleneck": value.bottleneck,
        "budgetWarnings": list(value.budget_warnings),
        "timeline": timeline_percentages(value),
        "providers": [provider_to_dict(item) for item in value.providers.values()],
        "abilities": [ability_to_dict(item) for item in value.abilities.values()],
        "failures": dict(value.failures),
        "updatedAt": value.updated_at.isoformat(),
    }


def provider_to_dict(value):
    return {
        "providerName": value.provider_name,
        "calls": value.calls,
        "success": value.success,
        "failure": value.failure,
        "successRate": value.success_rate,
        "avgLatency": value.avg_latency_ms,
        "maxLatency": value.max_latency_ms,
    }


def report_to_dict(value):
    return {
        "date": value.date,
        "totalGoals": value.total_goals,
        "successGoals": value.success_goals,
        "reliabilityScore": value.reliability_score,
        "runtimeScore": value.runtime_score,
        "runtimeGrade": value.runtime_grade.grade if value.runtime_grade else None,
        "runtimeGradeLabel": value.runtime_grade.label if value.runtime_grade else None,
        "topAbility": value.top_ability,
        "topProvider": value.top_provider,
        "bottleneck": value.bottleneck,
        "retryCount": value.retry_count,
        "generatedAt": value.generated_at.isoformat(),
    }


def review_to_dict(value):
    return {
        "period": value.period,
        "periodKey": value.period_key,
        "totalGoals": value.total_goals,
        "successGoals": value.success_goals,
        "successRate": value.success_rate,
        "reliabilityScore": value.reliability_score,
        "runtimeScore": value.runtime_score,
        "runtimeGrade": value.runtime_grade.grade if value.runtime_grade else None,
        "runtimeGradeLabel": value.runtime_grade.label if value.runtime_grade else None,
        "topAbility": value.top_ability,
        "topProvider": value.top_provider,
        "bottleneck": value.bottleneck,
        "biggestImprovement": value.biggest_improvement,
        "improvementPercent": value.improvement_percent,
        "bestDay": value.best_day,
        "worstDay": value.worst_day,
        "averageProviderLatencyMs": value.average_provider_latency_ms,
        "memoryCreated": value.memory_created,
        "artifactsCreated": value.artifacts_created,
        "generatedAt": value.generated_at.isoformat(),
    }


def achievement_to_dict(value):
    return {
        "achievementId": value.achievement_id,
        "title": value.title,
        "description": value.description,
        "unlocked": value.unlocked,
        "progress": value.progress,
        "target": value.target,
        "progressPercent": min(100.0, value.progress / value.target * 100) if value.target else 0.0,
        "unlockedAt": value.unlocked_at,
        "icon": value.icon,
    }


def ability_to_dict(value):
    return {
        "ability": value.ability,
        "executions": value.executions,
        "success": value.success,
        "failure": value.failure,
        "avgDuration": value.avg_duration_ms,
    }


def timeline_percentages(value):
    phases = {
        "Planner": value.total_planner_ms,
        "Execution": value.total_execution_seconds * 1000,
        "Verification": value.total_verification_seconds * 1000,
        "Memory": value.total_memory_seconds * 1000,
        "Artifact": value.total_artifact_seconds * 1000,
    }
    total = sum(phases.values())
    return {key: (amount / total * 100 if total else 0.0) for key, amount in phases.items()}


def metrics_from_dict(value):
    memory_assist = value.get("memoryAssist", {})
    memory_lifecycle = value.get("memoryLifecycle", {})
    return RuntimeMetrics(
        period=value["period"], period_key=value["periodKey"],
        total_goals=int(value.get("totalGoals", 0)),
        success_goals=int(value.get("successGoals", 0)),
        failed_goals=int(value.get("failedGoals", 0)),
        total_execution_seconds=float(value.get("totalExecutionSeconds", value.get("avgExecutionTime", 0) * value.get("totalGoals", 0))),
        total_planner_ms=float(value.get("totalPlannerMs", value.get("avgPlannerTimeMs", 0) * value.get("totalGoals", 0))),
        total_verification_seconds=float(value.get("totalVerificationSeconds", value.get("avgVerificationTimeMs", 0) * value.get("totalGoals", 0) / 1000)),
        total_memory_seconds=float(value.get("totalMemorySeconds", 0)),
        total_artifact_seconds=float(value.get("totalArtifactSeconds", 0)),
        total_retries=int(value.get("retryCount", 0)),
        verification_failures=int(value.get("verificationFailures", 0)),
        permissions_requested=int(value.get("permissions", 0)),
        memory_created=int(value.get("memoryCreated", 0)),
        artifacts_created=int(value.get("artifactsCreated", 0)),
        memory_searches=int(memory_assist.get("searches", 0)),
        memory_search_failures=int(memory_assist.get("failures", 0)),
        memory_search_latency_ms=float(
            value.get(
                "memorySearchLatencyMs",
                memory_assist.get("avgLatencyMs", 0) * memory_assist.get("searches", 0),
            )
        ),
        memory_candidates=int(memory_assist.get("candidates", 0)),
        memory_hints_selected=int(memory_assist.get("hintsSelected", 0)),
        memory_hints_used=int(memory_assist.get("hintsUsed", 0)),
        memory_revalidation_failures=int(memory_assist.get("revalidationFailures", 0)),
        providers={item["providerName"]: ProviderMetrics(item["providerName"], int(item.get("calls", 0)), int(item.get("success", 0)), int(item.get("failure", 0)), float(item.get("totalLatencyMs", item.get("avgLatency", 0) * item.get("calls", 0))), float(item.get("maxLatency", 0))) for item in value.get("providers", ())},
        abilities={item["ability"]: AbilityMetrics(item["ability"], int(item.get("executions", 0)), int(item.get("success", 0)), int(item.get("failure", 0)), float(item.get("totalDurationMs", item.get("avgDuration", 0) * item.get("executions", 0)))) for item in value.get("abilities", ())},
        failures=value.get("failures", {}),
        reliability_score=optional_float(value.get("reliabilityScore")),
        runtime_score=optional_float(value.get("runtimeScore")),
        bottleneck=value.get("bottleneck", ""),
        budget_warnings=tuple(value.get("budgetWarnings", ())),
        schema_version=int(value.get("schemaVersion", 1)),
        updated_at=datetime.fromisoformat(value["updatedAt"]) if value.get("updatedAt") else datetime.now().astimezone(),
        memory_used=int(memory_lifecycle.get("used", 0)),
        memory_promoted=int(memory_lifecycle.get("promoted", 0)),
        memory_archived=int(memory_lifecycle.get("archived", 0)),
        memory_expired=int(memory_lifecycle.get("expired", 0)),
        memory_deleted=int(memory_lifecycle.get("deleted", 0)),
        memory_revalidation_passed=int(memory_lifecycle.get("revalidationPassed", 0)),
    )


def storage_dict(value):
    payload = metrics_to_dict(value)
    payload.update({
        "totalExecutionSeconds": value.total_execution_seconds,
        "totalPlannerMs": value.total_planner_ms,
        "totalVerificationSeconds": value.total_verification_seconds,
        "totalMemorySeconds": value.total_memory_seconds,
        "totalArtifactSeconds": value.total_artifact_seconds,
        "memorySearchLatencyMs": value.memory_search_latency_ms,
    })
    for item in payload["providers"]:
        source = value.providers[item["providerName"]]
        item["totalLatencyMs"] = source.total_latency_ms
    for item in payload["abilities"]:
        source = value.abilities[item["ability"]]
        item["totalDurationMs"] = source.total_duration_ms
    return payload


def optional_float(value):
    return None if value is None else float(value)
