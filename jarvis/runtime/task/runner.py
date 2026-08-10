import re
import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import datetime
from time import perf_counter, sleep

from jarvis.debug_trace import trace_event
from jarvis.runtime.planner import (
    HealthReason,
    HealthRecoveryPolicy,
    PlanResult,
    PlanStepResult,
    RecoveryStrategy,
)
from jarvis.runtime.execution_journal import JournalPhase
from jarvis.runtime.task.history import TaskHistory
from jarvis.runtime.task.models import RuntimeTask, TaskState, TaskStepRecord, now_iso
from jarvis.runtime.task.state_machine import TaskStateMachine


@dataclass(frozen=True)
class TaskRunnerResult:
    """Result of running one RuntimeTask."""

    task: RuntimeTask
    plan_result: PlanResult
    context: dict = field(default_factory=dict)


class TaskRunner:
    """Execute an ExecutionPlan as a stateful RuntimeTask."""

    def __init__(
        self,
        execute_step,
        resolve_step_input,
        format_response,
        update_context,
        merge_responses,
        history=None,
        state_machine=None,
        execution_journal=None,
        rollback_step=None,
    ):
        """Create a task runner from dispatcher callbacks."""
        self.execute_step = execute_step
        self.resolve_step_input = resolve_step_input
        self.format_response = format_response
        self.update_context = update_context
        self.merge_responses = merge_responses
        self.history = history or TaskHistory()
        self.state_machine = state_machine or TaskStateMachine()
        self.execution_journal = execution_journal
        self.rollback_step = rollback_step
        from jarvis.runtime.conversation_resolver import ConversationResolver

        self.conversation_resolver = ConversationResolver()
        self.recovery_policy = HealthRecoveryPolicy()
        self._cancelled_task_ids = set()
        self._active_task_id = ""

    def cancel(self, task_id):
        """Mark a task ID as cancelled before the next step starts."""
        self._cancelled_task_ids.add(str(task_id or ""))

    def cancel_current(self):
        """Cancel the currently running task before the next step starts."""
        if self._active_task_id:
            self.cancel(self._active_task_id)

    def run(
        self,
        plan,
        confirmed=False,
        start_index=0,
        initial_context=None,
        pre_step_results=None,
        runtime_task=None,
        observer=None,
    ):
        """Execute a plan and return a TaskRunnerResult."""
        started = perf_counter()
        task = runtime_task
        if task is None:
            task = RuntimeTask(id="", goal=getattr(plan, "raw_text", "") or getattr(plan, "id", ""))
            self.record_journal(
                task,
                JournalPhase.GOAL,
                "GOAL_ACCEPTED",
                "ACCEPTED",
                {"plan_id": getattr(plan, "id", ""), "step_count": getattr(plan, "step_count", 0)},
            )
            self.record_journal(
                task,
                JournalPhase.PLAN,
                "PLAN_CREATED",
                "CREATED",
                {
                    "plan_id": getattr(plan, "id", ""),
                    "plan_version": getattr(plan, "plan_version", 1),
                    "step_count": getattr(plan, "step_count", 0),
                },
            )
            for planned_step in tuple(getattr(plan, "steps", ()) or ()):
                self.record_journal(
                    task,
                    JournalPhase.DISCOVERY,
                    "CAPABILITY_SELECTED",
                    "SELECTED",
                    {
                        "step_id": str(planned_step.index),
                        "capability": planned_step.tool_name,
                        "operation": planned_step.action,
                        "selected_implementation": planned_step.tool_name,
                        "reason": (
                            "DEPENDENCY_ORDER"
                            if tuple(getattr(planned_step, "depends_on", ()) or ())
                            else "DEPENDENCY_ROOT"
                        ),
                    },
                )
            task = self.reflect_compiled_plan(task)
            task = self.state_machine.transition(task, TaskState.RUNNING, reason="execution_started")
        elif task.status != TaskState.RUNNING:
            raise ValueError("RUNTIME_TASK_NOT_READY_FOR_CONTINUATION")
        self._active_task_id = task.id
        trace_event("task.started", task_id=task.id, goal=task.goal, step_count=getattr(plan, "step_count", 0))

        try:
            context = dict(initial_context or {})
            step_results = list(pre_step_results or [])
            completed_steps = list(task.completed_steps)
            failed_steps = list(task.failed_steps)
            step_records = list(task.step_records)
            total_retry_count = int(task.retry_count)

            for step in tuple(getattr(plan, "steps", []))[int(start_index or 0) :]:
                if task.id in self._cancelled_task_ids:
                    task = self.state_machine.transition(
                        task,
                        TaskState.CANCELLED,
                        reason="cancel_requested",
                        current_step=step.index,
                        completed_steps=tuple(completed_steps),
                        failed_steps=tuple(failed_steps),
                        retry_count=total_retry_count,
                        step_records=tuple(step_records),
                        duration_ms=elapsed_ms(started),
                    )
                    return self.finish(task, plan, step_results, context, "cancelled")

                input_data = self.resolve_step_input(step, context)

                if should_suppress_calendar_auto_reminder(plan, step):
                    input_data["_suppress_auto_reminder"] = True

                if confirmed:
                    input_data["_confirmed"] = True

                task = self.state_machine.transition(
                    task,
                    TaskState.RUNNING,
                    reason="step_started",
                    current_step=step.index,
                )
                self.record_journal(
                    task,
                    JournalPhase.EXECUTION,
                    "STEP_STARTED",
                    "RUNNING",
                    {
                        "step_id": str(step.index),
                        "capability": step.tool_name,
                        "operation": step.action,
                    },
                )
                trace_event(
                    "task.step.started",
                    task_id=task.id,
                    step_index=step.index,
                    step_count=getattr(plan, "step_count", 0),
                    tool=step.tool_name,
                    action=step.action,
                )
                if observer is not None:
                    observer.step_started(task, step, input_data)
                def begin_retry(retry_number, decision):
                    nonlocal task
                    self.record_journal(
                        task,
                        JournalPhase.RECOVERY,
                        "RECOVERY_DECIDED",
                        "RETRYING",
                        {
                            "step_id": str(step.index),
                            "retry_count": retry_number,
                            "recovery_strategy": decision.recovery_strategy.value,
                            "resume_mode": decision.resume_mode.value,
                            "reason": decision.action,
                        },
                    )
                    task = self.state_machine.begin_recovery(
                        task,
                        decision,
                        retries_completed=retry_number - 1,
                    )

                def resume_retry(decision):
                    nonlocal task
                    task = self.state_machine.resume_retry(task, decision)

                step_result, record, retry_count, recovery_disposition = self.run_step(
                    step,
                    input_data,
                    getattr(plan, "step_count", 0),
                    task.id,
                    on_retry=begin_retry,
                    on_retry_resume=resume_retry,
                )
                total_retry_count += retry_count
                step_results.append(step_result)
                if observer is not None:
                    observer.step_finished(task, step, step_result, record)

                if recovery_disposition == "PAUSED":
                    step_records.append(replace(record, status=TaskState.PAUSED))
                    task = self.state_machine.update_snapshot(
                        task,
                        current_step=step.index,
                        retry_count=total_retry_count,
                        step_records=tuple(step_records),
                        duration_ms=elapsed_ms(started),
                    )
                    return self.finish(task, plan, step_results, context, "recovery_paused")

                if is_confirm_required_step_result(step_result):
                    wait_record = replace(record, status=TaskState.WAIT_CONFIRM)
                    step_records.append(wait_record)
                    task = self.conversation_resolver.add_artifact(
                        task,
                        f"{step.tool_name}_draft",
                        pending_external_operation_id(step_result) or f"{task.id}:{step.index}",
                        input_data,
                    )
                    task = self.conversation_resolver.set_confirmation(task, "PENDING")
                    task = self.state_machine.transition(
                        task,
                        TaskState.WAIT_CONFIRM,
                        reason="permission_confirmation_required",
                        current_step=step.index,
                        completed_steps=tuple(completed_steps),
                        failed_steps=tuple(failed_steps),
                        retry_count=total_retry_count,
                        step_records=tuple(step_records),
                        step_input_fingerprint=fingerprint_step_input(input_data),
                        external_operation_id=pending_external_operation_id(step_result),
                        confirmation_state="PENDING",
                        draft_version=int(input_data.get("draft_version", 1) or 1),
                        permission_snapshot="confirm_required",
                        duration_ms=elapsed_ms(started),
                    )
                    self.record_journal(
                        task,
                        JournalPhase.PERMISSION,
                        "CONFIRMATION_REQUESTED",
                        "PENDING",
                        {
                            "step_id": str(step.index),
                            "capability": step.tool_name,
                            "operation": step.action,
                            "permission": "confirm_required",
                        },
                    )
                    return self.finish(task, plan, step_results, context, "confirm_required")

                step_records.append(record)

                if step_result.success:
                    self.record_journal(
                        task,
                        JournalPhase.EXECUTION,
                        "STEP_COMPLETED",
                        "SUCCESS",
                        {
                            "step_id": str(step.index),
                            "capability": step.tool_name,
                            "operation": step.action,
                            "duration_ms": record.duration_ms,
                            "retry_count": retry_count,
                        },
                    )
                    completed_steps.append(step.index)
                    self.update_context(context, step, getattr(step_result, "tool_result", None))
                    task = self.state_machine.transition(
                        task,
                        TaskState.VERIFYING,
                        reason="step_result_verified",
                        current_step=step.index,
                        completed_steps=tuple(completed_steps),
                        retry_count=total_retry_count,
                        step_records=tuple(step_records),
                    )
                    self.record_journal(
                        task,
                        JournalPhase.VERIFICATION,
                        "VERIFICATION_SUCCESS",
                        "SUCCESS",
                        {
                            "step_id": str(step.index),
                            "validator": record.validator or "provider_result",
                        },
                    )
                    continue

                failed_steps.append(step.index)
                if (
                    getattr(getattr(step_result, "tool_result", None), "success", False)
                    and step_result.failure_reason == "validation_failed"
                ):
                    self.rollback_failed_verification(
                        task,
                        step,
                        input_data,
                        step_result.tool_result,
                    )
                final_state = TaskState.PARTIAL_SUCCESS if len(completed_steps) > 0 else TaskState.FAILED
                task = self.state_machine.transition(
                    task,
                    final_state,
                    reason="step_failed",
                    completed_steps=tuple(completed_steps),
                    failed_steps=tuple(failed_steps),
                    retry_count=total_retry_count,
                    step_records=tuple(step_records),
                    duration_ms=elapsed_ms(started),
                )
                self.record_journal(
                    task,
                    JournalPhase.EXECUTION,
                    "STEP_FAILED",
                    "FAILED",
                    {
                        "step_id": str(step.index),
                        "capability": step.tool_name,
                        "operation": step.action,
                        "reason": step_result.failure_reason or "execution_failed",
                        "validator": step_result.validator,
                    },
                )
                return self.finish(task, plan, step_results, context, step_result.error)

            if len(step_results) > 0:
                task = self.state_machine.transition(
                    task,
                    TaskState.SUCCESS,
                    reason="verification_passed",
                    duration_ms=elapsed_ms(started),
                )
            else:
                task = self.state_machine.transition(
                    task,
                    TaskState.FAILED,
                    reason="empty_plan",
                    completed_steps=tuple(completed_steps),
                    failed_steps=tuple(failed_steps),
                    retry_count=total_retry_count,
                    step_records=tuple(step_records),
                    duration_ms=elapsed_ms(started),
                )
            return self.finish(task, plan, step_results, context, "")
        finally:
            self._active_task_id = ""

    def rollback_failed_verification(self, task, step, input_data, tool_result):
        """Compensate a side effect whose provider result failed verification."""
        if self.rollback_step is None:
            return False
        try:
            rolled_back = bool(
                self.rollback_step(
                    step,
                    input_data,
                    tool_result,
                    task_id=task.id,
                )
            )
        except Exception:
            rolled_back = False
        self.record_journal(
            task,
            JournalPhase.RECOVERY,
            "ROLLBACK_COMPLETED" if rolled_back else "ROLLBACK_UNAVAILABLE",
            "SUCCESS" if rolled_back else "WARNING",
            {
                "step_id": str(step.index),
                "capability": step.tool_name,
                "operation": step.action,
                "reason": "verification_failed",
            },
        )
        return rolled_back

    def reflect_compiled_plan(self, task):
        """Project already-completed planning phases without re-running them."""
        phases = (
            (TaskState.PLANNING, "planner_completed"),
            (TaskState.VALIDATING, "plan_validation_completed"),
            (TaskState.OPTIMIZING, "plan_optimization_completed"),
            (TaskState.VALIDATING, "optimized_plan_revalidated"),
            (TaskState.READY, "execution_plan_ready"),
        )
        for state, reason in phases:
            task = self.state_machine.transition(task, state, reason=reason)
        return task

    def run_step(
        self,
        step,
        input_data,
        step_count,
        task_id,
        on_retry=None,
        on_retry_resume=None,
    ):
        """Execute one step with retry and validation."""
        started_at = now_iso()
        step_started = perf_counter()
        max_retry = read_retry_count(step, input_data)
        retry_delay = read_retry_delay(step, input_data)
        attempts = 0
        retry_count = 0
        last_result = None
        recovery_decision = recovery_decision_from_input(
            input_data,
            max_retry,
            retry_delay,
            self.recovery_policy,
        )
        if recovery_decision is not None and "_recovery_decision" in input_data:
            max_retry = (
                int(recovery_decision.max_retry)
                if recovery_decision.max_retry is not None
                else max_retry
            )
            retry_delay = float(
                input_data.get(
                    "retry_delay_seconds",
                    recovery_decision.retry_after_seconds or 0,
                )
                or 0
            )

        while True:
            attempts += 1
            tool_result = self.execute_step(step, dict(input_data), step_count, task_id=task_id)
            response = self.format_response(tool_result)
            validation = validate_tool_result(step, tool_result)
            if not validation["success"]:
                response = validation["error"]
            step_result = PlanStepResult(
                step_index=step.index,
                tool_name=step.tool_name,
                success=getattr(tool_result, "success", False) and validation["success"],
                response=response,
                tool_result=tool_result,
                error=getattr(tool_result, "error", "") or validation["error"],
                failure_reason=validation["reason"],
                validator=validation["validator"],
                field=validation["field"],
            )
            last_result = step_result

            if validate_step_result(step_result):
                record = TaskStepRecord(
                    step_index=step.index,
                    tool_name=step.tool_name,
                    action=step.action,
                    status=TaskState.SUCCESS,
                    attempts=attempts,
                    response=response,
                    started_at=started_at,
                    completed_at=now_iso(),
                    duration_ms=elapsed_ms(step_started),
                    provider=provider_from_tool_result(tool_result),
                )
                trace_event(
                    "task.step.completed",
                    task_id=task_id,
                    step_index=step.index,
                    tool=step.tool_name,
                    attempts=attempts,
                    duration_ms=record.duration_ms,
                )
                return step_result, record, retry_count, ""

            if retry_count >= max_retry:
                record = TaskStepRecord(
                    step_index=step.index,
                    tool_name=step.tool_name,
                    action=step.action,
                    status=TaskState.FAILED,
                    attempts=attempts,
                    response=response,
                    error=step_result.error,
                    failure_reason=step_result.failure_reason,
                    validator=step_result.validator,
                    field=step_result.field,
                    started_at=started_at,
                    completed_at=now_iso(),
                    duration_ms=elapsed_ms(step_started),
                    provider=provider_from_tool_result(tool_result),
                )
                trace_event(
                    "task.step.failed",
                    task_id=task_id,
                    step_index=step.index,
                    tool=step.tool_name,
                    attempts=attempts,
                    error=step_result.error,
                    reason=step_result.failure_reason,
                    validator=step_result.validator,
                    field=step_result.field,
                    duration_ms=record.duration_ms,
                )
                if (
                    recovery_decision is not None
                    and recovery_decision.recovery_strategy
                    in {RecoveryStrategy.WAIT, RecoveryStrategy.REAUTH}
                ):
                    if on_retry is not None:
                        on_retry(retry_count + 1, recovery_decision)
                    return last_result, record, retry_count, "PAUSED"
                return last_result, record, retry_count, ""

            retry_count += 1
            if on_retry is not None:
                on_retry(retry_count, recovery_decision)
            trace_event(
                "task.step.retry",
                task_id=task_id,
                step_index=step.index,
                tool=step.tool_name,
                retry_count=retry_count,
                max_retry=max_retry,
            )

            if retry_delay > 0:
                sleep(retry_delay)
            if on_retry_resume is not None:
                on_retry_resume(recovery_decision)

    def finish(self, task, plan, step_results, context, error):
        """Build PlanResult, save history, and return TaskRunnerResult."""
        task = self.conversation_resolver.cleanup_if_terminal(task)
        success = task.status in (TaskState.SUCCESS, TaskState.COMPLETED, TaskState.WAIT_CONFIRM)
        response = self.merge_responses(step_results, plan)

        if task.status == TaskState.PARTIAL_SUCCESS:
            response = partial_success_response(step_results)

        plan_result = PlanResult(
            success=success,
            plan=plan,
            step_results=step_results,
            response=response,
            error=error,
            task=task,
        )
        self.history.add(task)
        self.record_journal(
            task,
            JournalPhase.RESULT,
            "TASK_RESULT",
            task.status.value,
            {
                "status": task.status.value,
                "duration_ms": task.duration_ms,
                "retry_count": task.retry_count,
                "step_count": len(step_results),
            },
        )
        trace_event(
            "task.completed",
            task_id=task.id,
            status=task.status.value,
            duration_ms=task.duration_ms,
            step_count=len(step_results),
            retry_count=task.retry_count,
        )
        trace_event(
            "task.summary",
            task_id=task.id,
            status=task.status.value,
            duration_ms=task.duration_ms,
            step_count=len(step_results),
            retry_count=task.retry_count,
        )
        return TaskRunnerResult(task=task, plan_result=plan_result, context=context)

    def record_journal(self, task, phase, event, status="", metadata=None):
        """Append one operational decision when a Journal is attached."""
        if self.execution_journal is None:
            return None
        return self.execution_journal.record(
            task.id,
            phase,
            event,
            status=status,
            metadata=metadata,
        )


def validate_step_result(step_result):
    """Return whether one step result is valid enough to continue."""
    return bool(getattr(step_result, "success", False))


def provider_from_tool_result(tool_result):
    output = getattr(tool_result, "output", None)
    metadata = getattr(output, "metadata", None)
    if isinstance(metadata, dict):
        return str(metadata.get("provider") or "")
    data = getattr(output, "data", None)
    return str(getattr(data, "provider", "") or "")


def validate_tool_result(step, tool_result):
    """Return structured validation for one executed tool result."""
    if getattr(tool_result, "verification_success", True) is False:
        return invalid_validation(
            "validation_failed",
            str(getattr(tool_result, "verification_validator", "") or "ProviderResultValidator"),
            str(getattr(tool_result, "verification_field", "") or "provider_result"),
            str(getattr(tool_result, "verification_error", "") or "Provider result verification failed."),
        )

    if getattr(step, "tool_name", "") == "reminder":
        return validate_reminder_tool_result(tool_result)

    return valid_validation()


def validate_reminder_tool_result(tool_result):
    """Validate ReminderResult before a task step is marked successful."""
    if not getattr(tool_result, "success", False):
        return valid_validation()

    output = getattr(tool_result, "output", None)
    data = getattr(output, "data", output)

    if getattr(data, "action", "") != "create":
        return valid_validation()

    reminders = list(getattr(data, "reminders", []) or [])

    if len(reminders) == 0:
        return invalid_validation("validation_failed", "ReminderValidator", "reminders", "알림 생성 결과가 비어 있습니다.")

    for reminder in reminders:
        issue = validate_one_reminder(reminder)

        if not issue["success"]:
            return issue

    return valid_validation()


def validate_one_reminder(reminder):
    """Validate one scheduled reminder entry."""
    title = str(getattr(reminder, "title", "") or "").strip()
    trigger_time = str(getattr(reminder, "trigger_time", "") or "").strip()
    event_time = str(getattr(reminder, "datetime", "") or "").strip()

    if title == "":
        return invalid_validation("validation_failed", "ReminderValidator", "title", "알림 제목이 비어 있습니다.")

    if is_time_only_title(title):
        return invalid_validation("validation_failed", "ReminderValidator", "title", "알림 제목이 시간 표현만으로 되어 있습니다.")

    try:
        trigger = datetime.fromisoformat(trigger_time)
    except ValueError:
        return invalid_validation("validation_failed", "ReminderValidator", "trigger_time", "알림 시간이 올바르지 않습니다.")

    try:
        datetime.fromisoformat(event_time)
    except ValueError:
        return invalid_validation("validation_failed", "ReminderValidator", "datetime", "기준 시간이 올바르지 않습니다.")

    if trigger <= comparable_now(trigger):
        return invalid_validation("validation_failed", "ReminderValidator", "trigger_time", "알림 시간이 이미 지났습니다.")

    return valid_validation()


def is_time_only_title(title):
    """Return whether a title is only a duration/time expression."""
    normalized = re.sub(r"\s+", "", str(title or "")).lower()
    return bool(
        re.fullmatch(
            r"\d+(\uCD08|\uBD84|\uC2DC\uAC04|\uC2DC|\uC77C|s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hour|hours)",
            normalized,
        )
    )


def comparable_now(value):
    """Return now with timezone awareness matching value."""
    if getattr(value, "tzinfo", None) is not None:
        return datetime.now(value.tzinfo)

    return datetime.now()


def valid_validation():
    """Return a successful validation payload."""
    return {"success": True, "reason": "", "validator": "", "field": "", "error": ""}


def invalid_validation(reason, validator, field, error):
    """Return a failed validation payload."""
    return {"success": False, "reason": reason, "validator": validator, "field": field, "error": error}


def is_confirm_required_step_result(step_result):
    """Return whether a step is waiting for user confirmation."""
    tool_result = getattr(step_result, "tool_result", None)
    output = getattr(tool_result, "output", None)
    metadata = getattr(output, "metadata", {}) or {}
    return metadata.get("permission") == "confirm_required"


def fingerprint_step_input(input_data):
    """Hash confirmed input without persisting raw values in task state."""
    safe = {
        str(key): value
        for key, value in dict(input_data or {}).items()
        if not str(key).startswith("_")
    }
    encoded = json.dumps(
        safe,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def pending_external_operation_id(step_result):
    tool_result = getattr(step_result, "tool_result", None)
    output = getattr(tool_result, "output", None)
    metadata = getattr(output, "metadata", {}) or {}
    query = metadata.get("query")
    return str(getattr(query, "pending_action_id", "") or "")


def should_suppress_calendar_auto_reminder(plan, step):
    """Return whether an explicit later Reminder step owns reminder creation."""
    if getattr(step, "tool_name", "") != "calendar":
        return False

    for later_step in getattr(plan, "steps", []) or []:
        if getattr(later_step, "tool_name", "") != "reminder":
            continue

        if int(getattr(step, "index", 0) or 0) in tuple(getattr(later_step, "depends_on", ()) or ()):
            return True

    return False


def read_retry_count(step, input_data):
    """Return max retry count from step input."""
    for key in ["max_retry", "max_retries"]:
        try:
            return max(0, int(input_data.get(key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    return 0


def read_retry_delay(step, input_data):
    """Return retry delay seconds from step input."""
    try:
        return max(0.0, float(input_data.get("retry_delay_seconds", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def recovery_decision_from_input(input_data, max_retry, retry_delay, policy):
    """Adapt explicit or legacy retry input into a RecoveryDecision."""
    explicit = input_data.get("_recovery_decision")
    if explicit is not None:
        return explicit
    if max_retry <= 0:
        return None
    return replace(
        policy.evaluate(HealthReason.TIMEOUT),
        max_retry=max_retry,
        retry_after_seconds=int(max(0, retry_delay)),
    )


def partial_success_response(step_results):
    """Return a concise partial success response."""
    successes = [result for result in step_results if result.success]
    failures = [result for result in step_results if not result.success]

    success_text = "일부 작업은 완료했습니다."
    failure_text = "일부 작업은 완료하지 못했습니다."

    mail_failure = next((result for result in failures if result.tool_name == "mail" and result.response), None)
    if mail_failure is not None:
        return mail_failure.response

    if any(result.tool_name == "calendar" for result in successes):
        success_text = "일정은 등록했습니다."

    if any(result.tool_name == "reminder" for result in failures):
        failure_text = "알림은 등록하지 못했습니다."

    return f"{success_text} {failure_text}"


def elapsed_ms(started):
    """Return elapsed milliseconds."""
    return int((perf_counter() - started) * 1000)
