import logging
import re
import unicodedata
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta
from time import perf_counter

from jarvis.date_calculator import elapsed_days_since, format_korean_date, is_iso_date, today
from jarvis.brain.intent_runtime import RuntimeResult
from jarvis.debug_trace import trace_event
from jarvis.runtime.planner import PlanStepResult
from jarvis.runtime.context_merge import merge_context_value
from jarvis.runtime.language import (
    LanguageResolver,
    detect_language,
    response_language_instruction,
)
from jarvis.runtime.follow_up import (
    DEFAULT_FOLLOW_UP_PHRASE_REGISTRY,
)
from jarvis.runtime.task import RuntimeTask, TaskState, TaskStateMachine, TaskStepRecord, TransitionSource
from jarvis.runtime.conversation_task import (
    CALENDAR_TASK_ACTIVE,
    CALENDAR_TASK_CANCELLED,
    CALENDAR_TASK_COMPLETED,
    CALENDAR_TASK_EXPIRED,
    EXECUTE_CALENDAR_TASK,
    FIELD_DATE,
    FIELD_LOCATION,
    FIELD_PARTICIPANTS,
    FIELD_TIME,
    FIELD_TITLE,
    build_calendar_input,
    calendar_conversation_reminder_minutes,
    extract_calendar_fields,
    question_for_field,
    should_start_calendar_conversation,
    start_calendar_conversation_task,
    update_calendar_conversation_task,
)
from jarvis.tools import ToolRequest
from jarvis.voice.conversation import (
    CONVERSATION_FOLLOW_UP,
    CONVERSATION_IDLE,
    FOLLOW_UP_CLARIFICATION,
    FOLLOW_UP_PERMISSION,
)
from jarvis.voice.conversation import CONVERSATION_LISTENING, CONVERSATION_SPEAKING
from jarvis.voice.conversation import CONVERSATION_THINKING, create_conversation_session
from jarvis.voice.semantic import SemanticTranscriptContext, SemanticTranscriptNormalizer
from jarvis.voice.text_normalizer import normalize_tts_text
from jarvis.voice.user_vocabulary import (
    confirmation_no_aliases, confirmation_yes_aliases, format_corrections, normalize_stt_text,
)
from jarvis.privacy import redact_sensitive_text
from jarvis.input import InputManager, InputModality, InputSource, InputType


class VoicePipeline:
    """Run the wake word, STT, LLM, and TTS pipeline."""

    def __init__(
        self,
        wake_listener,
        stt_provider,
        chat_service,
        tts_provider,
        logger=None,
        diagnostics_collector=None,
        voice_session=None,
        intent_runtime=None,
        runtime_console=None,
        follow_up_timeout=0.0,
        conversation_session=None,
        semantic_normalizer=None,
        input_manager=None,
        language_resolver=None,
        native_planning_coordinator=None,
    ):
        """Create a voice pipeline with replaceable modules."""
        self.wake_listener = wake_listener
        self.stt_provider = stt_provider
        self.chat_service = chat_service
        self.tts_provider = tts_provider
        self.logger = logger or logging.getLogger("jarvis.voice")
        self.diagnostics_collector = diagnostics_collector
        self.voice_session = voice_session
        self.intent_runtime = intent_runtime
        self.runtime_console = runtime_console
        self.follow_up_timeout = float(follow_up_timeout)
        self.conversation_session = conversation_session
        self.semantic_normalizer = semantic_normalizer or SemanticTranscriptNormalizer()
        self.input_manager = input_manager or InputManager()
        self.last_input_envelope = None
        self.last_wake_event = None
        self.language_resolver = language_resolver or LanguageResolver()
        self.native_planning_coordinator = native_planning_coordinator
        self.language_context = None
        self.active_runtime_turn = None
        self.skip_follow_up_for_turn = False
        self.runtime_last_calendar_result = None
        self.runtime_last_calendar_event = None
        self.weather_conversation_context = {}
        self.last_weather_intent = None
        self.configure_conversation_context_provider()

    def configure_conversation_context_provider(self):
        """Let Dispatcher read selections from the active RuntimeTask."""
        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)
        if dispatcher is not None and hasattr(dispatcher, "set_conversation_context_provider"):
            dispatcher.set_conversation_context_provider(self.active_conversation_context)

    def active_conversation_context(self):
        task = getattr(self.conversation_session, "runtime_task", None)
        return getattr(task, "conversation_context", None)

    def run_once(self):
        """Run one complete voice conversation turn."""
        self.skip_follow_up_for_turn = False
        if self.voice_session is not None:
            self.voice_session.start_turn()

        self.logger.info("wake_word.waiting")
        trace_event(
            "voice.wake.state",
            state="WAKE_LISTENING",
            wake_monitor="ON",
        )
        self.set_session_stage("wake")
        self.publish_pipeline(wake="waiting", current_stage="wake")
        self.log_event("Wake waiting")
        wake_event = self.wake_listener.wait_for_wake_word()
        self.last_wake_event = wake_event
        self.logger.info("wake_word.detected")
        wake_method = getattr(wake_event, "method", "voice")
        trace_event(
            "voice.wake.state",
            state="ACTIVATED",
            wake_monitor="OFF",
        )
        trace_event(
            "voice.wake.detected",
            wake_method=str(getattr(wake_method, "value", wake_method)),
            wake_provider=str(getattr(wake_event, "provider_id", "legacy_wake_word")),
        )
        self.publish_pipeline(wake="detected", current_stage="stt")
        self.log_event("Wake detected")
        turn_token = None
        turn_lock = getattr(self, "runtime_turn_lock", None)
        if turn_lock is not None:
            from jarvis.runtime.turn_lock import (
                BusyPolicy,
                RuntimeBusyError,
                TurnOwner,
                TurnPriority,
            )

            try:
                turn_token = turn_lock.acquire(
                    TurnOwner.VOICE,
                    policy=BusyPolicy.REJECT,
                    soft_timeout=30,
                    hard_timeout=60,
                    priority=TurnPriority.USER,
                    source="microphone",
                    conversation_id=str(
                        getattr(self.voice_session, "session_id", "") or ""
                    ),
                )
            except RuntimeBusyError as error:
                trace_event(
                    "voice.wake.rejected",
                    reason="runtime_busy",
                    source="voice",
                    owner=error.current_owner.value,
                )
                return ""
        lock = getattr(self, "interaction_lock", None)
        self.active_runtime_turn = turn_token
        should_run_follow_up = False
        try:
            with lock if lock is not None else nullcontext():
                self.start_conversation_session()
                first_reply = self.process_voice_turn()
                runtime_task = getattr(self.conversation_session, "runtime_task", None)
                if turn_lock is not None and runtime_task is not None:
                    turn_lock.link_task(
                        turn_token,
                        getattr(runtime_task, "id", ""),
                    )
                was_preempted = (
                    turn_lock is not None
                    and turn_lock.cancellation_requested(turn_token)
                )
                if was_preempted:
                    trace_event(
                        "runtime.turn.interrupted",
                        owner="voice",
                        token=turn_token.token,
                    )
                should_run_follow_up = (
                    not self.skip_follow_up_for_turn and not was_preempted
                )
        finally:
            self.active_runtime_turn = None
            if turn_lock is not None and turn_token is not None:
                turn_lock.release(turn_token, reason="voice_turn_completed")
        if should_run_follow_up:
            self.run_follow_up_loop()
        return first_reply

    def process_voice_turn(self):
        """Process one voice turn without requiring a wake word."""
        total_start = perf_counter()
        stt_latency = 0.0
        llm_latency = 0.0
        tts_latency = 0.0

        self.logger.info("stt.started")
        self.set_session_stage("stt")
        self.set_conversation_state(CONVERSATION_LISTENING)
        stt_start = perf_counter()
        self.publish_pipeline(stt="started", current_stage="stt")
        self.log_event("STT started")
        user_message = self.listen_and_normalize_stt()
        self.last_input_envelope = self.create_voice_input_envelope(
            user_message,
            InputType.COMMAND,
            stage="stt",
        )
        user_message = str(self.last_input_envelope.content or "")
        self.resolve_language_context(user_message)
        stt_latency = perf_counter() - stt_start
        trace_event(
            "voice.stt.completed",
            stt_success=not should_skip_voice_message(user_message),
            recognized_text=user_message,
        )
        self.logger.info("stt.finished")
        self.publish_pipeline(stt="finished", current_stage="llm")
        self.log_event("STT finished")

        if should_skip_voice_message(user_message):
            self.logger.info("stt.empty")
            trace_event(
                "voice.stt.skipped",
                stt_success=False,
                recognized_text=user_message,
            )
            self.publish_pipeline(stt="empty", current_stage="idle")
            self.publish_performance(llm_latency, perf_counter() - total_start, stt_latency, tts_latency)
            self.log_event("STT returned empty or failed input")
            return ""

        if is_context_free_confirmation(user_message):
            self.skip_follow_up_for_turn = True
            trace_event(
                "voice.command.skipped",
                reason="context_free_confirmation",
                content_length=len(str(user_message or "")),
            )
            self.close_conversation_session()
            return ""

        self.set_conversation_state(CONVERSATION_THINKING)
        intent_result = None
        reply = self.language_override_control_reply()

        if reply is None:
            reply = self.try_calendar_conversation_task_reply(user_message)

        if reply is None:
            reply = self.try_pending_action_confirmation_reply(user_message)

        if reply is None:
            reply = self.try_pending_clarification_reply(user_message)

        if reply is None:
            reply = self.try_calendar_update_reply(user_message)

        if reply is None:
            reply = self.try_memory_date_elapsed_reply(user_message)

        fallback = ""

        if reply is not None:
            self.publish_pipeline(llm="skipped", current_stage="tts")
        else:
            intent_result = self.try_intent_runtime(
                self.enrich_weather_follow_up(user_message)
            )

        if reply is None and intent_result is not None and intent_result.handled:
            reply = intent_result.response
            reply = self.structured_ability_response(intent_result, reply)
            self.remember_weather_context(intent_result)
            self.remember_runtime_task(intent_result)
            self.remember_pending_action(intent_result)
            self.remember_pending_clarification(intent_result, user_message)
            self.remember_mail_context(intent_result)
            self.remember_mail_reply_offer(intent_result)
            self.remember_recalled_memory(intent_result)
            self.remember_calendar_result(intent_result)
            self.remember_reminder_result(intent_result)
            trace_event(
                "voice.intent.handled",
                routed_ability=getattr(intent_result, "tool", ""),
                ability_result_success=getattr(intent_result, "success", False),
                result_status=getattr(intent_result, "status", ""),
            )
            self.publish_pipeline(llm="skipped", current_stage="tts")
        elif reply is None:
            safe_reply = safe_tool_like_failed_request_reply(user_message)

            if safe_reply is not None:
                reply = safe_reply
                self.publish_pipeline(llm="skipped", current_stage="tts")
            else:
                fallback = self.get_fallback_name()
                self.logger.info("llm.started")
                self.set_session_stage("llm")
                llm_start = perf_counter()
                self.publish_pipeline(llm="started", current_stage="llm")
                self.log_event("LLM started")
                reply = self.generate_conversational_fallback(user_message)
                llm_latency = perf_counter() - llm_start
                self.logger.info("llm.finished")
                self.publish_pipeline(llm="finished", current_stage="tts")
                self.publish_provider_metadata()
                self.log_event("LLM finished")

        reply = self.ensure_response_language(reply, source="voice_turn")
        self.logger.info("tts.started")
        self.set_session_stage("tts")
        self.set_conversation_state(CONVERSATION_SPEAKING)
        tts_start = perf_counter()
        self.publish_pipeline(tts="started", current_stage="tts")
        self.log_event("voice.tts.started")
        self.print_llm_response_debug(reply)
        trace_event(
            "voice.tts.final_text",
            final_tts_text=sanitize_debug_text(redact_sensitive_text(reply)),
            language_context=(
                self.language_context.to_dict() if self.language_context else {}
            ),
        )
        self.speak_reply(reply)
        self.publish_intent_tts_output(intent_result)
        tts_latency = perf_counter() - tts_start
        self.record_task_graph_tts(intent_result, tts_latency)
        self.logger.info("tts.playback.finished")
        self.set_session_stage("idle")
        self.publish_pipeline(tts="finished", current_stage="idle")
        self.publish_performance(llm_latency, perf_counter() - total_start, stt_latency, tts_latency)
        self.log_event("voice.tts.playback.completed")
        self.print_runtime_console(
            intent_result,
            fallback=fallback,
            response=reply,
            provider=self.get_provider_name(),
            conversation=self.conversation_session,
        )

        return reply

    def run_follow_up_loop(self):
        """Listen for follow-up turns until the session timeout expires."""
        if self.conversation_session is None:
            return

        if self.follow_up_timeout <= 0:
            self.close_conversation_session()
            return

        pending_stt_failures = 0
        while True:
            self.enter_follow_up_state()
            follow_up_type = (
                InputType.CONFIRMATION
                if self.should_listen_for_confirmation()
                else InputType.FOLLOW_UP
            )
            follow_up_text = self.listen_for_follow_up()
            self.last_input_envelope = self.create_voice_input_envelope(
                follow_up_text,
                follow_up_type,
                stage="follow_up",
            )
            follow_up_text = str(self.last_input_envelope.content or "")
            follow_up_text = self.normalize_weather_follow_up_stt(follow_up_text)
            required_follow_up = self.is_required_follow_up_input()

            if should_skip_voice_message(follow_up_text):
                if self.has_calendar_conversation_task():
                    self.speak_calendar_conversation_retry()
                    continue

                if self.has_pending_action():
                    if str(follow_up_text or "").strip() == "":
                        self.close_conversation_session()
                        return
                    pending_stt_failures += 1
                    if pending_stt_failures > 1:
                        self.close_conversation_session()
                        return
                    self.speak_pending_action_retry()
                    continue

                self.close_conversation_session()
                return

            if required_follow_up:
                trace_event(
                    "voice.follow_up.accepted",
                    reason="runtime_state_requires_input",
                    follow_up_state=getattr(
                        self.conversation_session,
                        "follow_up_state",
                        "",
                    ),
                    content_length=len(follow_up_text),
                )
            elif self.should_skip_unprompted_follow_up(follow_up_text):
                trace_event("voice.follow_up.skipped", reason="unprompted_short_noise", text=str(follow_up_text or ""))
                self.close_conversation_session()
                return

            follow_up_turn = self.acquire_follow_up_runtime_turn()
            if follow_up_turn is False:
                self.close_conversation_session()
                return
            self.active_runtime_turn = follow_up_turn
            try:
                self.process_follow_up_text(follow_up_text)
            finally:
                self.active_runtime_turn = None
                turn_lock = getattr(self, "runtime_turn_lock", None)
                if turn_lock is not None and follow_up_turn is not None:
                    turn_lock.release(
                        follow_up_turn,
                        reason="voice_follow_up_completed",
                    )

    def acquire_follow_up_runtime_turn(self):
        """Acquire an independent RuntimeTurn for one follow-up utterance."""
        turn_lock = getattr(self, "runtime_turn_lock", None)
        if turn_lock is None:
            return None
        from jarvis.runtime.turn_lock import (
            BusyPolicy,
            RuntimeBusyError,
            TurnOwner,
            TurnPriority,
        )

        try:
            return turn_lock.acquire(
                TurnOwner.VOICE,
                policy=BusyPolicy.REJECT,
                soft_timeout=30,
                hard_timeout=60,
                priority=TurnPriority.USER,
                source="follow_up_microphone",
                conversation_id=str(
                    getattr(self.voice_session, "session_id", "") or ""
                ),
            )
        except RuntimeBusyError as error:
            trace_event(
                "voice.follow_up.rejected",
                reason="runtime_busy",
                source="voice",
                owner=error.current_owner.value,
            )
            return False

    def create_voice_input_envelope(self, content, input_type, stage):
        """Normalize every voice turn through the shared Input Manager."""
        envelope = self.input_manager.create(
            InputSource.VOICE,
            InputModality.TEXT,
            content=content,
            wake_event=self.last_wake_event,
            correlation_id=str(getattr(self.voice_session, "session_id", "") or ""),
            metadata={"stage": str(stage)},
            input_type=input_type,
        )
        activation = envelope.context.activation
        trace_event(
            "voice.input.envelope",
            input_id=envelope.input_id,
            source=envelope.source.value,
            modality=envelope.modality.value,
            turn_type=envelope.context.turn_type.value,
            stage=str(stage),
            activation_type=activation.activation_type.value,
            activation_provider=activation.activation_provider,
            content_fingerprint=envelope.content_fingerprint,
            content_length=len(str(content or "")),
        )
        return envelope

    def process_follow_up_text(self, user_message, speak=True):
        """Process one follow-up text without wake-word detection."""
        self.resolve_language_context(user_message)
        total_start = perf_counter()
        llm_latency = 0.0
        tts_latency = 0.0
        self.set_conversation_state(CONVERSATION_THINKING)
        fallback = ""
        intent_result = None
        reply = self.language_override_control_reply()

        if reply is None:
            reply = self.try_calendar_conversation_task_reply(user_message)

        if reply is None:
            reply = self.try_pending_action_confirmation_reply(user_message)

        if reply is None:
            reply = self.try_pending_clarification_reply(user_message)

        if reply is None:
            reply = self.try_calendar_reminder_follow_up_reply(user_message)

        if (
            reply is None
            and not is_todo_ordinal_or_mutation_text(user_message)
            and not is_calendar_query_command_text(user_message)
            and not is_mail_follow_up_command_text(user_message)
        ):
            reply = self.try_calendar_follow_up_reply(user_message)

        if reply is None:
            reply = self.try_calendar_update_reply(user_message)

        if reply is None:
            reply = self.try_memory_date_elapsed_reply(user_message)
        memory_context_refreshed = False

        if reply is not None:
            self.publish_pipeline(llm="skipped", current_stage="tts")
        else:
            intent_result = self.try_intent_runtime(
                self.enrich_weather_follow_up(user_message)
            )

        if reply is None and intent_result is not None and intent_result.handled:
            reply = intent_result.response
            reply = self.structured_ability_response(intent_result, reply)
            self.remember_weather_context(intent_result)
            self.remember_runtime_task(intent_result)
            self.remember_pending_action(intent_result)
            self.remember_pending_clarification(intent_result, user_message)
            self.remember_mail_context(intent_result)
            self.remember_mail_reply_offer(intent_result)
            memory_context_refreshed = self.remember_recalled_memory(intent_result)
            self.remember_calendar_result(intent_result)
            self.remember_reminder_result(intent_result)
            trace_event(
                "voice.intent.handled",
                routed_ability=getattr(intent_result, "tool", ""),
                ability_result_success=getattr(intent_result, "success", False),
                result_status=getattr(intent_result, "status", ""),
            )
            self.publish_pipeline(llm="skipped", current_stage="tts")
        elif reply is None:
            safe_reply = safe_tool_like_failed_request_reply(user_message)

            if safe_reply is not None:
                reply = safe_reply
                self.publish_pipeline(llm="skipped", current_stage="tts")
            else:
                fallback = self.get_fallback_name()
                self.logger.info("llm.started")
                self.set_session_stage("llm")
                llm_start = perf_counter()
                self.publish_pipeline(llm="started", current_stage="llm")
                self.log_event("LLM started")
                reply = self.generate_conversational_fallback(user_message)
                llm_latency = perf_counter() - llm_start
                self.logger.info("llm.finished")
                self.publish_pipeline(llm="finished", current_stage="tts")
                self.publish_provider_metadata()
                self.log_event("LLM finished")

        reply = self.ensure_response_language(reply, source="voice_follow_up")
        self.logger.info("tts.started")
        self.set_session_stage("tts")
        self.set_conversation_state(CONVERSATION_SPEAKING)
        tts_start = perf_counter()
        self.publish_pipeline(tts="started", current_stage="tts")
        self.log_event("voice.tts.started")
        self.print_llm_response_debug(reply)
        trace_event(
            "voice.tts.final_text",
            final_tts_text=sanitize_debug_text(redact_sensitive_text(reply)),
            language_context=(
                self.language_context.to_dict() if self.language_context else {}
            ),
        )
        if speak:
            self.speak_reply(reply)
        self.publish_intent_tts_output(intent_result)
        tts_latency = perf_counter() - tts_start
        self.record_task_graph_tts(intent_result, tts_latency)
        self.logger.info("tts.playback.finished")
        self.publish_pipeline(tts="finished", current_stage="follow_up")
        self.publish_performance(llm_latency, perf_counter() - total_start, 0.0, tts_latency)
        self.log_event("voice.tts.playback.completed")
        self.print_runtime_console(
            intent_result,
            fallback=fallback,
            response=reply,
            provider=self.get_provider_name(),
            conversation=self.conversation_session,
        )

        if not memory_context_refreshed:
            self.advance_last_memory_result_turn()
        return reply

    def language_override_control_reply(self):
        """Acknowledge a LanguageResolver control command without Planner routing."""
        context = self.language_context
        if context is None or not getattr(context, "override_cleared", False):
            return None
        return {
            "ja": "自動モードに戻しました。これからは入力された言語で返答します。",
            "en": "Automatic language mode is back on. I’ll reply in the input language.",
            "ko": "언어 자동 모드로 돌아왔습니다. 이제 입력한 언어에 맞춰 응답할게요.",
        }.get(
            context.response_language,
            "Automatic language mode is back on.",
        )

    def try_calendar_conversation_task_reply(self, user_message):
        """Continue or start a Calendar-only conversation task."""
        if self.conversation_session is None:
            return None

        task = self.conversation_session.get_conversation_task()

        if task is not None and getattr(task, "task_state", "") == CALENDAR_TASK_ACTIVE:
            reply = update_calendar_conversation_task(task, user_message)

            if reply == EXECUTE_CALENDAR_TASK:
                return self.execute_calendar_conversation_task(task)

            if getattr(task, "task_state", "") in [
                CALENDAR_TASK_COMPLETED,
                CALENDAR_TASK_CANCELLED,
                CALENDAR_TASK_EXPIRED,
            ]:
                self.conversation_session.clear_conversation_task()

            return reply

        if task is not None and getattr(task, "task_state", "") == CALENDAR_TASK_EXPIRED:
            return "일정 등록 요청이 만료되었습니다. 다시 말씀해 주세요."

        if should_start_calendar_conversation(user_message):
            task = start_calendar_conversation_task(user_message)
            self.conversation_session.set_conversation_task(task)
            return question_for_field(getattr(task, "pending_clarification", ""))

        return None

    def execute_calendar_conversation_task(self, task):
        """Execute a collected Calendar conversation task."""
        if self.intent_runtime is None:
            return "실행할 수 있는 런타임이 없습니다."

        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is None or not hasattr(dispatcher, "execute"):
            return "실행할 수 있는 디스패처가 없습니다."

        input_data = build_calendar_input(task, confirmed=True)
        started = perf_counter()
        trace_event("task.started", task_id=task.id, goal=getattr(task, "raw_text", ""), step_count=1)
        trace_event("task.step_started", task_id=task.id, step_index=1, step_count=1, tool_name="calendar", action="create")
        result = dispatcher.execute(ToolRequest(tool_name="calendar", input_data=input_data), task_id=task.id)
        duration_ms = int((perf_counter() - started) * 1000)
        output = getattr(result, "output", None)

        if not getattr(result, "success", False):
            data = getattr(output, "data", None)

            if hasattr(data, "to_natural_language"):
                return data.to_natural_language()

            return getattr(result, "error", "") or "실행에 실패했습니다."

        if not getattr(result, "success", False):
            trace_event(
                "task.step_failed",
                task_id=task.id,
                step_index=1,
                tool_name="calendar",
                attempts=1,
                duration_ms=duration_ms,
                error=getattr(result, "error", ""),
            )
            trace_event("task.completed", task_id=task.id, status="FAILED", step_count=1, retry_count=0, duration_ms=duration_ms)
            trace_event("task.summary", task_id=task.id, status="FAILED", step_count=1, retry_count=0, duration_ms=duration_ms)
            return getattr(result, "error", "일정 등록에 실패했습니다.")

        output = getattr(result, "output", None)
        data = getattr(output, "data", None)
        self.store_calendar_result(data)
        trace_event(
            "task.step_completed",
            task_id=task.id,
            step_index=1,
            tool_name="calendar",
            attempts=1,
            duration_ms=duration_ms,
        )
        task.task_state = CALENDAR_TASK_COMPLETED
        task.state = "COMPLETED"
        trace_event(
            "conversation.task",
            task_id=getattr(task, "id", ""),
            state=getattr(task, "state", ""),
            task_state=getattr(task, "task_state", ""),
            missing="",
            turn=getattr(task, "conversation_turn", 0),
        )
        trace_event("task.completed", task_id=task.id, status="SUCCESS", step_count=1, retry_count=0, duration_ms=duration_ms)
        trace_event("task.summary", task_id=task.id, status="SUCCESS", step_count=1, retry_count=0, duration_ms=duration_ms)
        self.store_calendar_conversation_task_history(dispatcher, task, duration_ms)
        self.conversation_session.clear_conversation_task()
        trace_event("conversation.active_task_cleared", task_id=getattr(task, "id", ""))
        reminder_minutes = calendar_conversation_reminder_minutes(task)

        if is_successful_calendar_create(data) and reminder_minutes is not None:
            return f"일정을 등록했고, {format_reminder_offset(reminder_minutes)} 전 알림도 설정했습니다."

        if hasattr(data, "to_natural_language"):
            return data.to_natural_language()

        return str(data or "일정을 등록했습니다.")

    def store_calendar_conversation_task_history(self, dispatcher, task, duration_ms):
        """Store a lightweight RuntimeTask snapshot for a Conversation Calendar execution."""
        history = getattr(dispatcher, "task_history", None)

        if history is None or not hasattr(history, "add"):
            return

        record = TaskStepRecord(
            step_index=1,
            tool_name="calendar",
            action="create",
            status=TaskState.SUCCESS,
            attempts=1,
            duration_ms=int(duration_ms),
        )
        history.add(
            RuntimeTask(
                id=getattr(task, "id", ""),
                goal=getattr(task, "raw_text", ""),
                status=TaskState.SUCCESS,
                completed_steps=(1,),
                step_records=(record,),
                duration_ms=int(duration_ms),
            )
        )

    def try_intent_runtime(self, user_message):
        """Run the v0.5 intent runtime when one is connected."""
        if self.intent_runtime is None:
            return None

        self.set_session_stage("intent")
        self.publish_pipeline(llm="intent", current_stage="intent")
        native_result = self.try_native_goal_planning(user_message)
        if native_result is not None:
            return native_result
        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is not None and hasattr(dispatcher, "create_plan"):
            plan = dispatcher.create_plan(user_message)

            if getattr(plan, "requires_clarification", False) or getattr(plan, "intent_error", ""):
                trace_event(
                    "voice.clarification.required",
                    question=getattr(plan, "clarification_question", ""),
                    error=getattr(plan, "intent_error", ""),
                )
                return runtime_result_from_plan_result(dispatcher.execute_plan(plan), plan)

            if getattr(plan, "unsupported_reason", "") == "unsupported_conditional":
                return RuntimeResult(
                    handled=True,
                    response="아직 조건부 작업은 지원하지 않습니다.",
                    plan=plan,
                    success=False,
                    error="unsupported_conditional",
                    fallback_used=False,
                )

            if len(getattr(plan, "steps", []) or []) > 0 and hasattr(dispatcher, "execute_plan"):
                return runtime_result_from_plan_result(dispatcher.execute_plan(plan), plan)

        if hasattr(self.intent_runtime, "create_context"):
            return self.intent_runtime.run(
                self.intent_runtime.create_context(
                    user_message,
                    input_source="voice",
                    session_id=self.get_session_id(),
                )
            )

        return self.intent_runtime.run(user_message, input_source="voice")

    def try_native_goal_planning(self, user_message):
        """Plan a goal-oriented request before the legacy execution path."""
        coordinator = self.native_planning_coordinator
        if coordinator is None:
            return None
        session_id = self.get_session_id()
        turn_id = str(
            getattr(self.active_runtime_turn, "turn_id", "") or ""
        )
        outcome = coordinator.plan(
            user_message,
            conversation_id=session_id,
            session_id=session_id,
            turn_id=turn_id,
        )
        if outcome is None:
            return None

        if outcome.result is None:
            resolution = outcome.input_resolution
            if resolution.status.value == "NEEDS_CLARIFICATION":
                return RuntimeResult(
                    handled=True,
                    response=resolution.suggested_question,
                    success=False,
                    error="input_needs_clarification",
                    status="waiting_for_clarification",
                    fallback_used=False,
                    pending_clarification={
                        "kind": "input_resolution",
                        "goal_id": resolution.goal_id,
                        "session_id": resolution.session_id,
                        "field": resolution.field,
                        "question": resolution.suggested_question,
                    },
                )
            return RuntimeResult(
                handled=True,
                response="요청을 안전하게 해석할 수 없습니다.",
                success=False,
                error=f"input_resolution_{resolution.status.value.lower()}",
                fallback_used=False,
            )

        result = outcome.result
        status = result.status.value
        if status == "Planned":
            graph = result.graph
            capabilities = tuple(
                node.capability_id
                for node in getattr(graph, "nodes", ())
                if node.capability_id
            )
            trace_event(
                "voice.native_plan.ready",
                request_route=outcome.request_route,
                planner_status=status,
                graph_id=getattr(graph, "graph_id", ""),
                graph_node_count=len(
                    getattr(graph, "nodes", ()) or ()
                ),
                selected_capabilities=list(capabilities),
                native_execution_enabled=coordinator.native_execution_enabled,
                execution_plan_snapshot_id=(
                    outcome.execution_plan_snapshot.snapshot_id
                    if outcome.execution_plan_snapshot
                    else ""
                ),
                graph_hash=(
                    outcome.execution_plan_snapshot.graph_hash
                    if outcome.execution_plan_snapshot
                    else ""
                ),
                validation_hash=(
                    outcome.execution_plan_snapshot.validation_hash
                    if outcome.execution_plan_snapshot
                    else ""
                ),
                planning_confidence=(
                    outcome.execution_plan_snapshot.planning_confidence
                    if outcome.execution_plan_snapshot
                    else 0.0
                ),
            )
            execution = outcome.execution_result
            if execution is not None:
                if getattr(execution, "requires_replan", False):
                    trigger = execution.replan_trigger
                    question = (
                        "대상이 여러 개입니다. 계속할 대상을 선택해 주세요."
                        if trigger.user_input_required
                        else "실행 계획을 복구하지 못했습니다."
                    )
                    return RuntimeResult(
                        handled=True,
                        tool="native_task_graph",
                        tool_name="native_task_graph",
                        response=question,
                        plan=graph,
                        success=False,
                        error="native_replan_required",
                        status=execution.session.state.value,
                        fallback_used=False,
                        graph_id=getattr(graph, "graph_id", ""),
                        execution_plan_snapshot=outcome.execution_plan_snapshot,
                        graph_execution_result=execution,
                        pending_clarification=(
                            {
                                "kind": "native_graph_replan",
                                "graph": graph,
                                "snapshot": outcome.execution_plan_snapshot,
                                "session": execution.session,
                                "trigger": trigger,
                                "goal": outcome.goal_specification,
                                "mappings": result.success_criteria_mappings,
                                "question": question,
                            }
                            if trigger.user_input_required
                            else None
                        ),
                    )
                if execution.requires_permission:
                    pending_nodes = tuple(
                        execution.pending_node_ids
                    )
                    permission_question = native_permission_question(graph)
                    return RuntimeResult(
                        handled=True,
                        tool="native_task_graph",
                        tool_name="native_task_graph",
                        response=permission_question,
                        plan=graph,
                        success=False,
                        error="native_permission_required",
                        status="waiting_for_permission",
                        fallback_used=False,
                        graph_id=getattr(graph, "graph_id", ""),
                        execution_plan_snapshot=outcome.execution_plan_snapshot,
                        graph_execution_result=execution,
                        pending_clarification={
                            "kind": "native_graph_permission",
                            "graph": graph,
                            "snapshot": outcome.execution_plan_snapshot,
                            "validation_report": outcome.validation_report,
                            "session": execution.session,
                            "goal": outcome.goal_specification,
                            "mappings": result.success_criteria_mappings,
                            "binding_context": {
                                "context_slots": {
                                    key: item.value
                                    for key, item in (
                                        outcome.goal_specification.context.slots.items()
                                    )
                                }
                            },
                            "pending_node_ids": pending_nodes,
                            "question": permission_question,
                        },
                    )
                response = native_execution_response(
                    graph,
                    execution,
                    getattr(self.language_context, "response_language", "ko"),
                )
                if not response:
                    response = native_execution_failure_response(
                        execution.error,
                        getattr(self.language_context, "response_language", "ko"),
                    )
                return RuntimeResult(
                    handled=True,
                    tool="native_task_graph",
                    tool_name="native_task_graph",
                    response=response,
                    plan=graph,
                    success=not bool(execution.error),
                    error=execution.error,
                    status=execution.session.state.value,
                    fallback_used=False,
                    graph_id=getattr(graph, "graph_id", ""),
                    execution_plan_snapshot=outcome.execution_plan_snapshot,
                    graph_execution_result=execution,
                )
            return RuntimeResult(
                handled=True,
                tool="native_task_graph",
                tool_name="native_task_graph",
                response=(
                    "조건부 실행 계획을 만들고 검증했습니다. "
                    "Native Graph 실행은 아직 활성화되지 않아 "
                    "일정과 메일은 변경하지 않았습니다."
                ),
                plan=graph,
                success=False,
                error="native_execution_disabled",
                status="planned_not_executed",
                fallback_used=False,
                graph_id=getattr(graph, "graph_id", ""),
                execution_plan_snapshot=outcome.execution_plan_snapshot,
            )

        if status == "NeedsUserInput":
            fields = ", ".join(
                item.field for item in result.missing_inputs
            )
            question = (
                "실행 계획을 만들려면 다음 정보가 필요합니다: "
                f"{fields}"
            )
            return RuntimeResult(
                handled=True,
                response=question,
                success=False,
                error="native_plan_needs_user_input",
                fallback_used=False,
                pending_clarification={
                    "kind": "native_goal_missing_input",
                    "fields": tuple(
                        item.field for item in result.missing_inputs
                    ),
                    "raw_text": str(user_message or ""),
                    "question": question,
                },
            )

        return RuntimeResult(
            handled=True,
            response="현재 사용할 수 있는 기능만으로는 안전한 실행 계획을 만들 수 없습니다.",
            success=False,
            error=f"native_planner_{status.lower()}",
            fallback_used=False,
        )

    def enrich_weather_follow_up(self, user_message):
        """Carry the last weather location into terse follow-up questions."""
        text = str(user_message or "").strip()
        context = dict(self.weather_conversation_context)
        session = self.conversation_session
        if session is not None and getattr(session, "runtime_task", None) is not None:
            selected = dict(
                getattr(session.runtime_task.conversation_context, "selected_entities", {})
                or {}
            )
            context = dict(selected.get("weather_context", {}) or context)
        location = str(context.get("location", "") or "")
        if not text or not location:
            return text
        from jarvis.abilities.native.weather.parser import (
            WeatherIntentParser,
            contains_precipitation_intent,
            has_weather_intent,
        )

        parsed = WeatherIntentParser().parse(text)
        follow_up_phrase = (
            DEFAULT_FOLLOW_UP_PHRASE_REGISTRY.match(text)
        )
        has_relative_date = follow_up_phrase.has_temporal_reference
        explicit_location = str(parsed.location or "").strip()
        request_is_weather = (
            has_relative_date
            or contains_precipitation_intent(text)
            or has_weather_intent(text)
        )
        if not request_is_weather:
            self.last_weather_intent = None
            return text
        merged_location = merge_context_value(
            explicit=explicit_location,
            conversation=location,
        )
        weather_follow_up = (
            not explicit_location
            and (has_relative_date or contains_precipitation_intent(text))
        )
        date_only = has_relative_date and not any(
            token in text.lower()
            for token in ("\ub0a0\uc528", "\ube44", "weather", "rain", "\u5929\u6c17", "\u96e8")
        )
        self.last_weather_intent = replace(
            parsed,
            location=merged_location.value,
            follow_up=bool(weather_follow_up or date_only),
            location_source=merged_location.source.value,
            date_source="explicit" if has_relative_date else "default",
            utterance=text,
        )
        trace_event(
            "weather.intent.resolved",
            **self.last_weather_intent.to_dict(),
        )
        if explicit_location:
            enriched = f"{text} \ub0a0\uc528" if date_only else text
            trace_event(
                "weather.context.merged",
                location=merged_location.value,
                location_source=merged_location.source.value,
                date=parsed.date,
                date_source="explicit" if has_relative_date else "default",
                context_location=location,
                context_location_used=False,
                original_text=text,
                enriched_text=enriched,
            )
            return enriched
        if not weather_follow_up and not date_only:
            return text
        enriched = f"{location} {text} \ub0a0\uc528" if date_only else f"{location} {text}"
        trace_event(
            "weather.context.applied",
            location=location,
            original_text=text,
            enriched_text=enriched,
        )
        trace_event(
            "weather.context.merged",
            location=location,
            location_source="conversation_context",
            date=parsed.date,
            date_source="explicit" if has_relative_date else "default",
            context_location=location,
            context_location_used=True,
            original_text=text,
            enriched_text=enriched,
        )
        return enriched

    def normalize_weather_follow_up_stt(self, user_message):
        """Correct narrow Korean STT variants only inside a weather context."""
        text = str(user_message or "").strip()
        if not self.weather_conversation_context:
            return text
        compact = re.sub(r"[\s?!.,]+", "", text)
        replacements = {
            "\ubaa8\ub798\uc640": "\ubaa8\ub808\ub294?",
            "\ubaa8\ub798\ub294": "\ubaa8\ub808\ub294?",
            "\ubaa8\ub808\uc640": "\ubaa8\ub808\ub294?",
            "\ubaa8\ub798\ube44\uc640": "\ubaa8\ub808 \ube44 \uc640?",
            "\ubaa8\ub798\ube44\uc640\uc694": "\ubaa8\ub808 \ube44 \uc640\uc694?",
        }
        corrected = replacements.get(compact, text)
        if corrected != text:
            trace_event(
                "weather.context.stt_corrected",
                original_text=text,
                corrected_text=corrected,
                location=self.weather_conversation_context.get("location", ""),
            )
        return corrected

    def remember_weather_context(self, intent_result):
        """Retain the last successful weather location for this conversation."""
        tool = getattr(intent_result, "tool", "") or getattr(intent_result, "tool_name", "")
        output = getattr(intent_result, "tool_output", None)
        data = getattr(output, "data", None)
        location = str(getattr(data, "location", "") or "")
        provider = str(getattr(data, "provider", "") or "")
        if (
            tool != "weather"
            or not getattr(intent_result, "success", False)
            or not location
            or provider.startswith("mock")
        ):
            return
        self.weather_conversation_context = {
            "location": location,
            "date": str(getattr(data, "date", "") or ""),
            "provider": provider,
        }
        session = self.conversation_session
        if session is not None and hasattr(session, "ensure_runtime_task"):
            session.runtime_task = session.resolver.select(
                session.ensure_runtime_task(),
                "weather_context",
                dict(self.weather_conversation_context),
            )
        trace_event(
            "weather.context.updated",
            **self.weather_conversation_context,
        )

    def structured_ability_response(self, intent_result, fallback):
        """Format structured Ability output directly in the response language."""
        tool = getattr(intent_result, "tool", "") or getattr(intent_result, "tool_name", "")
        output = getattr(intent_result, "tool_output", None)
        data = getattr(output, "data", None)
        if tool != "weather" or not hasattr(data, "to_natural_language"):
            return fallback
        language = str(
            getattr(self.language_context, "response_language", "ko") or "ko"
        )
        return data.to_natural_language(language=language)

    def speak_reply(self, reply):
        """Apply the final response-language guard, then send text to TTS."""
        guarded_reply = self.ensure_response_language(
            reply,
            source="final_tts_guard",
        )
        tts_text = normalize_tts_text(guarded_reply)
        if not str(tts_text or "").strip():
            tts_text = empty_response_fallback(
                getattr(self.language_context, "response_language", "ko")
            )
            trace_event(
                "voice.tts.empty_input_recovered",
                response_language=getattr(
                    self.language_context, "response_language", "ko"
                ),
            )
        self.print_tts_input_debug(tts_text)
        streaming_enabled = getattr(self.tts_provider, "streaming_enabled", True)
        original_voice = getattr(self.tts_provider, "voice", None)
        selected_voice = self.selected_tts_voice()
        if original_voice is not None and selected_voice:
            self.tts_provider.voice = selected_voice
        try:
            if streaming_enabled and hasattr(self.tts_provider, "speak_stream"):
                self.tts_provider.speak_stream(tts_text, session=self.voice_session)
                print(len(tts_text))
                return True

            self.tts_provider.speak(tts_text)
            print(len(tts_text))
            return True
        except Exception as error:
            trace_event(
                "voice.tts.failed",
                error_type=type(error).__name__,
                empty_input=False,
            )
            print(f"[TTS] failed error={type(error).__name__}")
            return False
        finally:
            if original_voice is not None:
                self.tts_provider.voice = original_voice

    def selected_tts_voice(self):
        """Return the provider-native voice segment from LanguageContext."""
        value = str(
            getattr(self.language_context, "tts_voice", "") or ""
        )
        parts = value.split(":")
        return parts[1] if len(parts) >= 2 and parts[1] else ""

    def resolve_language_context(self, text, stt_provider=""):
        """Resolve and attach one LanguageContext for the active turn."""
        conversation_id = self.get_language_conversation_id()
        stage = str(
            getattr(getattr(self.last_input_envelope, "metadata", {}), "get", lambda *_: "")(
                "stage",
                "",
            )
        )
        preserve_conversation = stage == "follow_up"
        self.language_context = self.language_resolver.resolve(
            text,
            conversation_id=conversation_id,
            stt_provider=stt_provider or self.get_stt_provider_name(),
            preserve_conversation=preserve_conversation,
        )
        if self.active_runtime_turn is not None:
            self.active_runtime_turn.language_context = self.language_context
        return self.language_context

    def language_aware_prompt(self, user_message):
        """Constrain the response language without altering Planner input."""
        context = self.language_context
        if context is None:
            return user_message
        return (
            f"{response_language_instruction(context.response_language)}\n"
            f"User request:\n{user_message}"
        )

    def generate_conversational_fallback(self, user_message):
        """Use the grounding-aware fallback while preserving legacy test providers."""
        grounded = getattr(self.chat_service, "generate_fallback_reply", None)
        if callable(grounded):
            return grounded(
                user_message,
                prompt_message=self.language_aware_prompt(user_message),
            )
        return self.chat_service.generate_reply(self.language_aware_prompt(user_message))

    def ensure_response_language(self, reply, source="response"):
        """Translate a tool or fallback response when it violates turn policy."""
        text = str(reply or "")
        context = self.language_context
        if not text or context is None:
            return reply
        detected, confidence = detect_language(text)
        if confidence <= 0:
            return reply
        if detected == context.response_language:
            return reply
        trace_event(
            "runtime.language.response_mismatch",
            expected=context.response_language,
            actual=detected,
            source=str(source or "response"),
            tts_voice=context.tts_voice,
        )
        translated = self.chat_service.generate_reply(
            f"{response_language_instruction(context.response_language)} "
            "Translate the following response. Preserve facts, dates, names, "
            f"and formatting. Output only the translated response:\n{text}"
        )
        trace_event(
            "runtime.language.response_normalized",
            from_language=detected,
            to_language=context.response_language,
            source=str(source or "response"),
            tts_voice=context.tts_voice,
        )
        return translated

    def get_stt_provider_name(self):
        return str(
            getattr(self.stt_provider, "provider_name", "")
            or getattr(self.stt_provider, "name", "")
            or self.stt_provider.__class__.__name__
            if self.stt_provider is not None
            else ""
        )

    def record_task_graph_tts(self, intent_result, tts_latency):
        """Correlate user-perceived playback completion with its TaskGraph."""
        graph_id = str(getattr(intent_result, "graph_id", "") or "")
        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)
        executor = getattr(dispatcher, "graph_executor", None)
        coordinator = getattr(executor, "coordinator", None)
        if not graph_id or coordinator is None:
            return
        checkpoint = coordinator.checkpoint_store.load(graph_id)
        if checkpoint is None:
            return
        coordinator.record_tts(
            checkpoint.graph,
            "COMPLETED",
            provider=self.get_provider_name(),
            latency_ms=round(float(tts_latency or 0) * 1000, 3),
        )

    def print_llm_response_debug(self, response):
        """Print the response text before it is sent to TTS."""
        text = str(response)
        redacted_text = sanitize_debug_text(redact_sensitive_text(text))
        print(DEBUG_SEPARATOR)
        print("LLM Response")
        print("")
        print(redacted_text)
        print("")
        print(f"(전체 길이 : {len(text)} chars)")
        print(DEBUG_SEPARATOR)

    def print_tts_input_debug(self, tts_text):
        """Print the exact text sent into TTS."""
        redacted_text = sanitize_debug_text(redact_sensitive_text(tts_text))
        print(DEBUG_SEPARATOR)
        print("TTS Input")
        print("")
        print(redacted_text)
        print("")
        print("Length")
        print("")
        print(len(tts_text))
        print(DEBUG_SEPARATOR)

    def set_session_stage(self, stage):
        """Update the voice session stage when a session exists."""
        turn_lock = getattr(self, "runtime_turn_lock", None)
        turn = getattr(self, "active_runtime_turn", None)
        normalized = str(stage or "").lower()
        if turn_lock is not None and turn is not None:
            if normalized == "stt":
                turn_lock.set_timeout_stage(
                    turn,
                    "PROCESSING",
                    soft_timeout=30,
                    hard_timeout=60,
                )
            elif normalized == "tts":
                turn_lock.set_timeout_stage(
                    turn,
                    "TTS_PLAYBACK",
                    soft_timeout=30,
                    hard_timeout=60,
                )
            elif normalized == "idle":
                turn_lock.set_timeout_stage(
                    turn,
                    "FOLLOW_UP_WAIT",
                    soft_timeout=None,
                    hard_timeout=None,
                )

        if self.voice_session is not None:
            self.voice_session.set_stage(stage)

    def publish_pipeline(self, wake=None, stt=None, llm=None, tts=None, current_stage=None):
        """Publish voice pipeline status when diagnostics is available."""
        if self.diagnostics_collector is None:
            return

        current_pipeline = self.diagnostics_collector.get_snapshot().pipeline
        self.diagnostics_collector.publish_pipeline(
            wake=choose_status(wake, current_pipeline.wake),
            stt=choose_status(stt, current_pipeline.stt),
            llm=choose_status(llm, current_pipeline.llm),
            tts=choose_status(tts, current_pipeline.tts),
            current_stage=choose_status(current_stage, current_pipeline.current_stage),
        )

    def publish_performance(self, llm_latency, total_latency, stt_latency, tts_latency):
        """Publish voice pipeline timing when diagnostics is available."""
        if self.diagnostics_collector is None:
            return

        self.diagnostics_collector.publish_performance(
            llm_latency=llm_latency,
            total_latency=total_latency,
            stt_latency=stt_latency,
            tts_latency=tts_latency,
        )

    def publish_provider_metadata(self):
        """Publish ChatProvider metadata when diagnostics is available."""
        if self.diagnostics_collector is None:
            return

        provider = self.chat_service.provider
        metadata = getattr(provider, "last_metadata", None)

        if metadata is None:
            return

        self.diagnostics_collector.publish_provider(
            provider_name=getattr(metadata, "provider_name", ""),
            model=getattr(metadata, "model", ""),
            finish_reason=getattr(metadata, "finish_reason", ""),
            usage=getattr(metadata, "usage", None),
            created_at=getattr(metadata, "created_at", ""),
        )

    def publish_intent_tts_output(self, intent_result):
        """Publish whether a handled intent reached TTS."""
        if intent_result is None or not intent_result.handled:
            return

        if hasattr(self.intent_runtime, "publish_tts_output"):
            self.intent_runtime.publish_tts_output(True)

    def print_runtime_console(self, intent_result, fallback="", response=None, provider="", conversation=None):
        """Print a readable runtime summary when enabled."""
        if self.runtime_console is None:
            return

        print(
            self.runtime_console.render(
                intent_result,
                fallback=fallback,
                response=response,
                provider=provider,
                conversation=conversation,
            )
        )

    def start_conversation_session(self):
        """Start a wake-word conversation session."""
        pending_runtime_task = None
        if self.conversation_session is not None and self.conversation_session.get_pending_action() is not None:
            pending_runtime_task = self.conversation_session.runtime_task
        self.conversation_session = create_conversation_session(
            follow_up_timeout=self.follow_up_timeout,
        )
        if pending_runtime_task is not None:
            self.conversation_session.runtime_task = pending_runtime_task
        self.conversation_session.start()
        self.seed_conversation_runtime_memory()
        self.publish_conversation_event("conversation.started")

    def seed_conversation_runtime_memory(self):
        """Seed a fresh wake session with recent runtime references."""
        if self.conversation_session is None:
            return

        if self.runtime_last_calendar_result is not None:
            self.conversation_session.set_last_calendar_result(self.runtime_last_calendar_result)

        if self.runtime_last_calendar_event is not None:
            self.conversation_session.set_last_calendar_event(self.runtime_last_calendar_event)

    def enter_follow_up_state(self):
        """Enter follow-up listening state."""
        trace_event(
            "voice.wake.state",
            state="FOLLOW_UP",
            wake_monitor="OFF",
        )
        self.conversation_session.enter_follow_up()
        self.set_session_stage("follow_up")
        self.publish_pipeline(current_stage="follow_up")
        self.publish_conversation_event("conversation.follow_up")

    def close_conversation_session(self):
        """Close the current conversation session and return to idle."""
        if self.conversation_session is None:
            return

        self.conversation_session.close(preserve_context=self.has_pending_action())
        trace_event(
            "voice.wake.state",
            state="IDLE",
            wake_monitor="OFF",
        )
        self.set_session_stage("idle")
        self.publish_pipeline(current_stage="idle")
        self.publish_conversation_event("conversation.closed")

    def set_conversation_state(self, state):
        """Set conversation state when a session exists."""
        if self.conversation_session is None:
            return

        self.conversation_session.transition(state)

    def listen_for_follow_up(self):
        """Listen for follow-up speech during the configured timeout."""
        if self.conversation_session is None:
            return ""

        remaining = self.conversation_session.remaining_follow_up_seconds()

        if remaining <= 0:
            return ""

        if self.should_listen_for_confirmation() and hasattr(self.stt_provider, "listen_for_confirmation"):
            return self.listen_and_normalize_stt(remaining=remaining, confirmation=True)

        if hasattr(self.stt_provider, "listen_for_follow_up"):
            return self.listen_and_normalize_stt(remaining=remaining)

        return self.listen_and_normalize_stt()

    def listen_and_normalize_stt(self, remaining=None, confirmation=False):
        """Listen once and apply user vocabulary corrections before routing."""
        self.configure_stt_language_hint()
        self.configure_stt_prompt_context(confirmation=confirmation)

        if confirmation and hasattr(self.stt_provider, "listen_for_confirmation"):
            raw_text = self.stt_provider.listen_for_confirmation(remaining)
        elif remaining is not None and hasattr(self.stt_provider, "listen_for_follow_up"):
            raw_text = self.stt_provider.listen_for_follow_up(remaining)
        else:
            raw_text = self.stt_provider.listen()

        # A pending decision must see what the speaker said, including mixed negation.
        session = self.conversation_session
        if confirmation or (session is not None and (
            self.has_pending_action() or self.has_calendar_conversation_task()
            or session.get_pending_clarification() is not None
            or session.follow_up_state == FOLLOW_UP_PERMISSION
        )):
            return str(raw_text or "").strip()

        normalization = normalize_stt_text(raw_text)
        trace_event(
            "voice.stt.normalized",
            raw_text=normalization.raw_text,
            normalized_text=normalization.normalized_text,
            corrections=format_corrections(normalization.corrections),
        )
        semantic = self.semantic_normalizer.normalize(
            normalization.raw_text,
            normalization.normalized_text,
            self.create_semantic_transcript_context(),
        )
        return semantic.semantic_text

    def configure_stt_language_hint(self):
        """Apply the active conversation language to providers before recording."""
        provider = self.stt_provider
        if provider is None:
            return "auto"
        conversation_id = self.get_language_conversation_id()
        language = self.language_resolver.stt_language_hint(conversation_id)
        attribute = ""
        if hasattr(provider, "openai_language"):
            attribute = "openai_language"
        elif hasattr(provider, "language") and "OpenAI" in provider.__class__.__name__:
            attribute = "language"
        if attribute:
            setattr(provider, attribute, language)
        trace_event(
            "runtime.language.stt_hint_applied",
            conversation_id=conversation_id,
            language=language,
            source="conversation_override" if language != "auto" else "auto",
            provider=self.get_stt_provider_name(),
            applied=bool(attribute),
        )
        return language

    def get_language_conversation_id(self):
        """Return the stable conversation identifier shared by STT and resolver."""
        return str(
            getattr(self.voice_session, "session_id", "")
            or getattr(self.conversation_session, "session_id", "")
            or ""
        )

    def should_skip_unprompted_follow_up(self, message):
        """Return whether an unprompted follow-up looks like STT noise."""
        if self.has_pending_action() or self.has_calendar_conversation_task():
            return False

        if self.conversation_session is not None and self.conversation_session.get_pending_clarification() is not None:
            return False

        return is_unprompted_short_follow_up_noise(message)

    def is_required_follow_up_input(self):
        """Return whether Runtime state must consume the next non-empty STT."""
        session = self.conversation_session
        if session is None:
            return False
        if getattr(session, "follow_up_state", "") in {
            FOLLOW_UP_CLARIFICATION,
            FOLLOW_UP_PERMISSION,
        }:
            return True
        pending = session.get_pending_clarification()
        if pending is not None and pending.get("kind") in {
            "input_resolution",
            "native_goal_missing_input",
            "native_graph_permission",
        }:
            return True
        return session.get_pending_action() is not None

    def configure_stt_prompt_context(self, confirmation=False):
        """Pass short runtime context to STT providers that support it."""
        if not hasattr(self.stt_provider, "set_prompt_context"):
            return

        self.stt_provider.set_prompt_context(self.create_stt_prompt_context(confirmation=confirmation))

    def create_stt_prompt_context(self, confirmation=False):
        """Return compact context for speech transcription biasing."""
        parts = []

        if confirmation:
            parts.append("confirmation=yes_no")

        pending_action = self.conversation_session.get_pending_action() if self.conversation_session is not None else None

        if pending_action is not None:
            ability = str(pending_action.get("ability", "") or "")
            action = str(pending_action.get("action", "") or "")
            parts.append(f"pending_action={ability}.{action}")
            title = str((pending_action.get("input_data", {}) or {}).get("title", "") or "")

            if title:
                parts.append(f"pending_title={title}")

        task = self.conversation_session.get_conversation_task() if self.conversation_session is not None else None
        pending_field = str(getattr(task, "pending_clarification", "") or "")

        if pending_field:
            parts.append(f"pending_field={pending_field}")

        if self.runtime_last_calendar_event is not None:
            title = str(getattr(self.runtime_last_calendar_event, "title", "") or "")

            if title:
                parts.append(f"last_calendar={title}")

        parts.append("known_people=아야,유이,유리")
        parts.append("known_places=서울역,잠실,롯데월드,강릉 고용보험공단")
        parts.append("todo_words=할일,우유 사기,약 사기,장보기")
        return "; ".join(parts)

    def create_semantic_transcript_context(self):
        """Build semantic transcript context from the active voice session."""
        task = None

        if self.conversation_session is not None:
            task = self.conversation_session.get_conversation_task()

        pending_field = str(getattr(task, "pending_clarification", "") or "")
        return SemanticTranscriptContext(
            conversation_state=str(getattr(task, "state", "") or ""),
            pending_field=pending_field,
            last_question=question_for_field(pending_field) if pending_field else "",
            last_task_id=str(getattr(task, "id", "") or ""),
            last_calendar_event=self.runtime_last_calendar_event,
            known_people=("아야", "유이", "유리"),
            known_places=("서울역", "롯데월드", "강릉 고용보험공단"),
        )

    def remember_pending_action(self, intent_result):
        """Store confirm-required actions for follow-up confirmation."""
        pending_action = extract_pending_action(intent_result)

        if pending_action is None or self.conversation_session is None:
            return False

        self.conversation_session.set_pending_action(pending_action)
        trace_event(
            "voice.pending_action.saved",
            ability=pending_action.get("ability", ""),
            action=pending_action.get("action", ""),
            expires_turns=self.conversation_session.pending_action_turns_remaining,
        )
        return True

    def remember_pending_clarification(self, intent_result, user_message):
        """Store clarification context for follow-up completion."""
        pending = extract_pending_clarification(intent_result, user_message)

        if pending is None or self.conversation_session is None:
            return False

        self.conversation_session.set_pending_clarification(pending)
        trace_event(
            "voice.pending_clarification.saved",
            kind=pending.get("kind", ""),
            title=pending.get("title", ""),
            expires_turns=self.conversation_session.pending_clarification_turns_remaining,
        )
        return True

    def try_pending_clarification_reply(self, user_message):
        """Complete a pending clarification from a follow-up answer."""
        if self.conversation_session is None:
            return None

        pending = self.conversation_session.get_pending_clarification()

        if pending is None:
            return None

        if pending.get("kind", "") == "input_resolution":
            self.conversation_session.clear_pending_clarification()
            result = self.try_native_goal_planning(str(user_message or "").strip())
            if result is None:
                return "선택 내용을 기존 목표에 반영하지 못했습니다."
            self.remember_pending_clarification(result, str(user_message or ""))
            self.remember_runtime_task(result)
            self.remember_pending_action(result)
            return result.response

        if pending.get("kind", "") == "contact_ambiguous":
            return self.try_contact_ambiguous_clarification_reply(pending, user_message)

        if pending.get("kind", "") == "mail_reply_offer":
            decision = mail_reply_offer_decision(user_message)
            if decision == "no":
                self.conversation_session.clear_pending_clarification()
                return "알겠습니다."
            if decision == "yes":
                self.conversation_session.set_pending_clarification({"kind": "mail_reply_body"})
                return "어떤 내용으로 답장할까요?"
            self.conversation_session.clear_pending_clarification()
            return None

        if pending.get("kind", "") == "mail_reply_body":
            if rejection_decision(user_message) == "no":
                self.conversation_session.clear_pending_clarification()
                return "취소했습니다."
            self.conversation_session.clear_pending_clarification()
            result = self.try_intent_runtime(f"{str(user_message or '').strip()}라고 답장해줘")
            if result is None or not getattr(result, "handled", False):
                return "답장 내용을 처리하지 못했습니다."
            self.remember_pending_action(result)
            return result.response

        if pending.get("kind", "") == "mail_calendar_recipient":
            raw_recipient = str(user_message or "").strip()
            if rejection_decision(raw_recipient) == "no":
                self.conversation_session.clear_pending_clarification()
                return "취소했습니다."
            recipient = normalize_mail_recipient_answer(raw_recipient)
            if not is_mail_recipient_answer(recipient):
                self.conversation_session.advance_pending_clarification_turn()
                return "일정을 누구에게 메일로 보낼까요?"

            original_text = str(pending.get("raw_text", "") or "").strip()
            self.conversation_session.clear_pending_clarification()
            result = self.try_intent_runtime(f"{recipient}에게 {original_text}")
            if result is None or not getattr(result, "handled", False):
                return "수신자를 확인하지 못했습니다."
            self.remember_runtime_task(result)
            self.remember_pending_action(result)
            self.remember_mail_context(result)
            return result.response

        if pending.get("kind", "") == "native_goal_missing_input":
            answer = str(user_message or "").strip()
            if rejection_decision(answer) == "no":
                self.conversation_session.clear_pending_clarification()
                return "취소했습니다."
            original_text = str(pending.get("raw_text", "") or "").strip()
            self.conversation_session.clear_pending_clarification()
            result = self.try_intent_runtime(
                f"{original_text} {answer}".strip()
            )
            if result is None or not getattr(result, "handled", False):
                return "추가 정보를 실행 계획에 반영하지 못했습니다."
            self.remember_pending_clarification(result, original_text)
            self.remember_runtime_task(result)
            self.remember_pending_action(result)
            return result.response

        if pending.get("kind", "") == "native_graph_replan":
            answer = str(user_message or "").strip()
            if rejection_decision(answer) == "no":
                self.conversation_session.clear_pending_clarification()
                return "실행을 취소했습니다."
            coordinator = self.native_planning_coordinator
            executor = getattr(coordinator, "graph_executor", None)
            if executor is None:
                self.conversation_session.clear_pending_clarification()
                return "Native Graph 실행기를 찾지 못했습니다."
            from jarvis.graph_execution import ReplanController

            controller = ReplanController(
                coordinator.planner,
                validator=coordinator.execution_snapshot_factory.validator,
                snapshot_factory=coordinator.execution_snapshot_factory,
                event_bus=getattr(executor, "event_bus", None),
            )
            decision = controller.build_request(
                goal=pending["goal"],
                graph=pending["graph"],
                snapshot=pending["snapshot"],
                session=pending["session"],
                trigger=pending["trigger"],
                capability_snapshot=coordinator.capability_snapshot,
                conversation_context=pending["goal"].context,
                correlation_id=self.get_session_id(),
                user_supplied_clarification=answer,
            )
            replanned = controller.replan(decision)
            if not replanned.succeeded:
                self.conversation_session.advance_pending_clarification_turn()
                return "선택 내용을 반영한 실행 계획을 만들지 못했습니다."
            binding_context = {
                "context_slots": {
                    key: item.value
                    for key, item in pending["goal"].context.slots.items()
                },
                **replanned.binding_context,
            }
            execution = executor.execute(
                replanned.graph,
                replanned.snapshot,
                replanned.validation_report,
                session=replanned.session,
                correlation_id=self.get_session_id(),
                binding_context=binding_context,
                goal=pending["goal"],
                success_criteria_mappings=(
                    replanned.planner_result.success_criteria_mappings
                ),
            )
            if execution.requires_permission:
                permission_question = native_permission_question(replanned.graph)
                self.conversation_session.set_pending_clarification(
                    {
                        "kind": "native_graph_permission",
                        "graph": replanned.graph,
                        "snapshot": replanned.snapshot,
                        "validation_report": replanned.validation_report,
                        "session": execution.session,
                        "pending_node_ids": tuple(
                            execution.pending_node_ids
                        ),
                        "goal": pending["goal"],
                        "mappings": (
                            replanned.planner_result.success_criteria_mappings
                        ),
                        "binding_context": binding_context,
                        "question": permission_question,
                    }
                )
                return permission_question
            if getattr(execution, "requires_replan", False):
                updated = dict(pending)
                updated.update(
                    {
                        "graph": replanned.graph,
                        "snapshot": replanned.snapshot,
                        "session": execution.session,
                        "trigger": execution.replan_trigger,
                        "mappings": (
                            replanned.planner_result.success_criteria_mappings
                        ),
                    }
                )
                self.conversation_session.set_pending_clarification(updated)
                return "추가 선택 정보가 필요합니다."
            self.conversation_session.clear_pending_clarification()
            if (
                getattr(getattr(execution, "summary", None), "outcome", None)
                and execution.summary.outcome.value == "PermissionDenied"
            ):
                return "사용자 요청에 따라 실행을 취소했습니다."
            if execution.error:
                return f"Native Graph 실행 복구에 실패했습니다: {execution.error}"
            return native_execution_response(
                pending.get("graph"), execution,
                getattr(self.language_context, "response_language", "ko"),
            )

        if pending.get("kind", "") == "native_graph_permission":
            decision = confirmation_decision(user_message)
            consent_stage = str(
                pending.get("calendar_consent_stage", "schedule")
            )
            invitation_candidate = graph_has_invitation_candidate(
                pending.get("graph")
            )
            if (
                consent_stage == "schedule"
                and invitation_candidate
                and decision == "yes"
            ):
                updated = dict(pending)
                updated["calendar_consent_stage"] = "invitation"
                updated["question"] = native_invitation_question(
                    pending.get("graph")
                )
                self.conversation_session.set_pending_clarification(updated)
                return updated["question"]
            if decision not in {"yes", "no"}:
                self.conversation_session.advance_pending_clarification_turn()
                return str(
                    pending.get("question")
                    or "외부 변경 작업을 진행할까요?"
                )
            coordinator = self.native_planning_coordinator
            executor = getattr(coordinator, "graph_executor", None)
            if executor is None:
                self.conversation_session.clear_pending_clarification()
                return "Native Graph 실행기를 찾지 못했습니다."
            graph = pending["graph"]
            snapshot = pending["snapshot"]
            validation_report = pending["validation_report"]
            session = pending["session"]
            pending_node_ids = tuple(pending.get("pending_node_ids", ()))
            if consent_stage == "invitation":
                desired_invitation = decision == "yes"
                if graph_sends_calendar_invitations(graph) != desired_invitation:
                    graph, snapshot, validation_report = calendar_invitation_variant(
                        self.native_planning_coordinator,
                        pending,
                        desired_invitation,
                    )
                    session = None
                    pending_node_ids = tuple(
                        node.node_id
                        for node in graph.nodes
                        if node.capability_id == "calendar.create_event"
                    )
            execution = executor.execute(
                graph,
                snapshot,
                validation_report,
                confirmed_node_ids=tuple(
                    pending_node_ids if decision == "yes" or consent_stage == "invitation" else ()
                ),
                rejected_node_ids=tuple(
                    pending_node_ids
                    if decision == "no" and consent_stage != "invitation"
                    else ()
                ),
                session=session,
                correlation_id=self.get_session_id(),
                goal=pending.get("goal"),
                success_criteria_mappings=tuple(
                    pending.get("mappings", ())
                ),
                binding_context=dict(
                    pending.get("binding_context", {}) or {}
                ),
            )
            if execution.requires_permission:
                updated = dict(pending)
                updated["session"] = execution.session
                updated["pending_node_ids"] = tuple(
                    execution.pending_node_ids
                )
                self.conversation_session.set_pending_clarification(
                    updated
                )
                return "다음 외부 변경 작업도 진행할까요?"
            if getattr(execution, "requires_replan", False):
                trigger = execution.replan_trigger
                if trigger.user_input_required:
                    self.conversation_session.set_pending_clarification(
                        {
                            "kind": "native_graph_replan",
                            "graph": pending["graph"],
                            "snapshot": pending["snapshot"],
                            "session": execution.session,
                            "trigger": trigger,
                            "goal": pending.get("goal"),
                            "mappings": tuple(
                                pending.get("mappings", ())
                            ),
                            "binding_context": dict(
                                pending.get("binding_context", {}) or {}
                            ),
                            "question": "계속할 대상을 선택해 주세요.",
                        }
                    )
                    return "계속할 대상을 선택해 주세요."
                self.conversation_session.clear_pending_clarification()
                return "남은 실행 계획을 자동으로 복구하지 못했습니다."
            self.conversation_session.clear_pending_clarification()
            if execution.error:
                return f"Native Graph 실행에 실패했습니다: {execution.error}"
            return native_execution_response(
                graph,
                execution,
                getattr(self.language_context, "response_language", "ko"),
            )

        if pending.get("kind", "") != "reminder_time":
            return None

        minutes = parse_relative_minutes(user_message)

        if minutes is None:
            self.conversation_session.advance_pending_clarification_turn()
            return "몇 분 뒤에 알려드릴까요?"

        self.conversation_session.clear_pending_clarification()
        return self.execute_pending_reminder_clarification(pending, minutes, user_message)

    def remember_mail_context(self, intent_result):
        """Make a successful mail read the active ordinal follow-up context."""
        if self.conversation_session is None:
            return False

        tool = getattr(intent_result, "tool", "") or getattr(intent_result, "tool_name", "")
        output = getattr(intent_result, "tool_output", None)
        data = getattr(output, "data", None)

        if (
            tool != "mail"
            or not getattr(data, "success", False)
            or getattr(data, "action", "") not in ["list", "get"]
        ):
            return False

        task = self.conversation_session.ensure_runtime_task()
        if getattr(data, "action", "") == "list":
            task = self.conversation_session.resolver.select(
                task,
                "mail_messages",
                tuple(getattr(data, "messages", ()) or ()),
            )
        elif getattr(data, "action", "") == "get" and getattr(data, "message", None) is not None:
            task = self.conversation_session.resolver.select(
                task,
                "mail_selected_message",
                data.message,
            )
        self.conversation_session.runtime_task = task
        self.conversation_session.clear_last_calendar_result()
        trace_event("voice.context.focused", ability="mail")
        return True

    def remember_mail_reply_offer(self, intent_result):
        """Offer a reply after a selected mail message has been read."""
        if self.conversation_session is None:
            return False

        tool = getattr(intent_result, "tool", "") or getattr(intent_result, "tool_name", "")
        output = getattr(intent_result, "tool_output", None)
        data = getattr(output, "data", None)

        if tool != "mail" or not getattr(data, "success", False) or getattr(data, "action", "") != "get":
            return False

        self.conversation_session.set_pending_clarification({"kind": "mail_reply_offer"})
        trace_event("voice.pending_clarification.saved", kind="mail_reply_offer")
        return True

    def try_contact_ambiguous_clarification_reply(self, pending, user_message):
        """Resolve a pending ambiguous contact candidate with a follow-up answer."""
        decision = confirmation_decision(user_message)
        contacts = list(pending.get("contacts", []) or [])
        ordinal = contact_candidate_ordinal(user_message)
        trace_event(
            "voice.pending_clarification.contact_ambiguous",
            decision=decision,
            candidates=len(contacts),
        )

        if decision == "no":
            self.conversation_session.answer_pending_clarification("cancelled")
            return "痍⑥냼?덉뒿?덈떎."

        if ordinal > 0:
            if ordinal > len(contacts):
                self.conversation_session.advance_pending_clarification_turn()
                return pending.get("question", "") or "연락처 번호를 다시 말씀해 주세요."
            self.conversation_session.answer_pending_clarification("ordinal")
            return format_confirmed_contact_candidate(
                contacts[ordinal - 1],
                pending.get("attribute", "contact"),
            )

        if decision != "yes":
            self.conversation_session.advance_pending_clarification_turn()
            return pending.get("question", "") or "?대뼡 ?곕씫泥섎? 留먯??섏떊 嫄닿???"

        if len(contacts) != 1:
            self.conversation_session.advance_pending_clarification_turn()
            return pending.get("question", "") or "?대뼡 ?곕씫泥섎? 留먯??섏떊 嫄닿???"

        self.conversation_session.answer_pending_clarification("confirmed")
        return format_confirmed_contact_candidate(contacts[0], pending.get("attribute", "contact"))

    def execute_pending_reminder_clarification(self, pending, minutes, user_message):
        """Create a reminder after the user supplies the missing delay."""
        if self.intent_runtime is None:
            return "알림을 등록할 수 없습니다."

        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is None:
            return "알림을 등록할 수 없습니다."

        title = pending.get("title", "") or "알림"
        reminder_time = (datetime.now() + timedelta(minutes=int(minutes))).isoformat(timespec="seconds")
        trace_event(
            "voice.pending_clarification.resolved",
            kind=pending.get("kind", ""),
            title=title,
            minutes=minutes,
        )
        result = dispatcher.execute(
            ToolRequest(
                tool_name="reminder",
                input_data={
                    "action": "create",
                    "title": title,
                    "datetime": reminder_time,
                    "remind_before": 0,
                    "raw_text": user_message,
                },
            )
        )

        if not getattr(result, "success", False):
            return getattr(result, "error", "알림 등록에 실패했습니다.")

        output = getattr(result, "output", None)

        if hasattr(output, "to_natural_language"):
            return output.to_natural_language()

        return str(output)

    def has_pending_action(self):
        """Return whether a confirmation action is pending."""
        return self.conversation_session is not None and self.conversation_session.get_pending_action() is not None

    def has_calendar_conversation_task(self):
        """Return whether a Calendar conversation task is active."""
        if self.conversation_session is None:
            return False

        task = self.conversation_session.get_conversation_task()
        return task is not None and getattr(task, "task_state", "") == CALENDAR_TASK_ACTIVE

    def should_listen_for_confirmation(self):
        """Return whether the next follow-up expects a short yes/no answer."""
        if self.has_pending_action():
            return True

        if self.conversation_session is None:
            return False

        pending = self.conversation_session.get_pending_clarification() or {}
        if pending.get("kind", "") == "mail_reply_offer":
            return True

        task = self.conversation_session.get_conversation_task()
        return (
            task is not None
            and getattr(task, "task_state", "") == CALENDAR_TASK_ACTIVE
            and getattr(task, "state", "") == "WAIT_CONFIRMATION"
        )

    def speak_calendar_conversation_retry(self):
        """Ask the current Calendar clarification again after STT failure."""
        task = self.conversation_session.get_conversation_task() if self.conversation_session is not None else None

        if task is None:
            return

        field = getattr(task, "pending_clarification", "")
        reply = "다시 한 번 말씀해 주세요."

        if field:
            reply = f"다시 한 번 말씀해 주세요. {question_for_field(field)}"
        elif getattr(task, "state", "") == "WAIT_CONFIRMATION":
            reply = "다시 한 번 말씀해 주세요. 등록할까요?"

        trace_event(
            "conversation.retry",
            task_id=getattr(task, "id", ""),
            state=getattr(task, "state", ""),
            pending_clarification=field,
            reason="stt_failed",
        )
        self.speak_reply(reply)

    def advance_pending_action_turn(self):
        """Age the pending confirmation action."""
        if self.conversation_session is None:
            return

        self.conversation_session.advance_pending_action_turn()

    def speak_pending_action_retry(self):
        """Ask for confirmation again after STT failure."""
        pending_action = self.conversation_session.get_pending_action() if self.conversation_session is not None else None
        reply = f"다시 한 번 말씀해 주세요. {pending_action_confirmation_question(pending_action)}"
        trace_event("voice.pending_action.retry", reason="stt_failed")
        self.speak_reply(reply)

    def try_pending_action_confirmation_reply(self, user_message):
        """Execute or cancel a pending action from short confirmation text."""
        if self.conversation_session is None:
            return None

        pending_action = self.conversation_session.get_pending_action()

        if pending_action is None:
            return None

        action_name = format_pending_action_name(pending_action)
        decision = confirmation_decision(user_message)
        trace_event(
            "voice.confirmation.decision",
            pending_action=action_name,
            text=user_message,
            decision=decision,
        )

        if decision == "yes":
            trace_event("voice.confirmation.execute", pending_action=action_name)
            self.conversation_session.answer_pending_action("yes")
            reply = self.execute_pending_action(pending_action)
            self.conversation_session.complete_pending_action()
            return reply

        if decision == "no":
            self.cancel_pending_runtime_task(pending_action)
            self.conversation_session.answer_pending_action("no")
            self.conversation_session.cleanup_conversation_context()
            return "취소했습니다."

        return pending_action_confirmation_question(pending_action)

    def execute_pending_action(self, pending_action):
        """Execute a confirmed pending action."""
        if self.intent_runtime is None:
            return "실행할 수 있는 런타임이 없습니다."

        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is None:
            return "실행할 수 있는 도구가 없습니다."

        task = self.resume_pending_runtime_task(dispatcher, pending_action)
        started = perf_counter()
        result = dispatcher.execute(
            ToolRequest(
                tool_name=pending_action.get("ability", ""),
                input_data=dict(pending_action.get("input_data", {}), _confirmed=True),
            )
        )
        duration_ms = int((perf_counter() - started) * 1000)

        if not getattr(result, "success", False):
            self.finalize_pending_runtime_task(
                dispatcher,
                task,
                pending_action,
                result,
                int((perf_counter() - started) * 1000),
            )
            return getattr(result, "error", "실행에 실패했습니다.")

        output = getattr(result, "output", None)
        self.remember_calendar_tool_output(pending_action, output)
        continuation_task = self.prepare_pending_continuation_task(
            dispatcher,
            task,
            pending_action,
            result,
        )
        if continuation_task is None:
            self.finalize_pending_runtime_task(
                dispatcher,
                task,
                pending_action,
                result,
                duration_ms,
            )

        continuation_reply = self.execute_pending_plan_continuation(
            pending_action,
            result,
            runtime_task=continuation_task,
        )

        if continuation_reply:
            return continuation_reply

        if hasattr(output, "to_natural_language"):
            return output.to_natural_language()

        return str(output)

    def prepare_pending_continuation_task(
        self,
        dispatcher,
        task,
        pending_action,
        result,
    ):
        plan = pending_action.get("plan")
        step_index = int(pending_action.get("step_index", 0) or 0)
        if (
            task is None
            or plan is None
            or step_index <= 0
            or step_index >= len(getattr(plan, "steps", []) or [])
            or should_skip_embedded_google_calendar_reminder_continuation(
                pending_action,
                result,
            )
        ):
            return None
        machine = dispatcher.task_runner.state_machine
        completed = tuple(dict.fromkeys(task.completed_steps + (step_index,)))
        records = tuple(
            replace(record, status=TaskState.SUCCESS)
            if record.step_index == step_index
            else record
            for record in task.step_records
        )
        task = machine.transition(
            task,
            TaskState.VERIFYING,
            reason="confirmed_step_verified",
            completed_steps=completed,
            step_records=records,
        )
        return machine.transition(
            task,
            TaskState.RUNNING,
            reason="next_step_ready",
        )

    def pending_runtime_task(self, dispatcher, pending_action):
        task_id = str(pending_action.get("task_id", "") or "")
        history = getattr(dispatcher, "task_history", None)
        return history.get(task_id) if task_id and hasattr(history, "get") else None

    def resume_pending_runtime_task(self, dispatcher, pending_action):
        task = self.pending_runtime_task(dispatcher, pending_action)
        if task is None or task.status != TaskState.WAIT_CONFIRM:
            return None
        return dispatcher.task_runner.state_machine.resume_confirmed(task)

    def cancel_pending_runtime_task(self, pending_action):
        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)
        if dispatcher is None:
            return None
        task = self.pending_runtime_task(dispatcher, pending_action)
        if task is None or task.status != TaskState.WAIT_CONFIRM:
            return None
        cancelled = dispatcher.task_runner.state_machine.transition(
            task,
            TaskState.CANCELLED,
            reason="user_rejected",
            source=TransitionSource.USER,
        )
        dispatcher.task_history.add(cancelled)
        if self.conversation_session is not None:
            self.conversation_session.set_last_task(cancelled.to_dict())
        return cancelled

    def finalize_pending_runtime_task(
        self,
        dispatcher,
        task,
        pending_action,
        result,
        duration_ms,
    ):
        if task is None:
            return self.store_pending_action_task_history(
                dispatcher,
                pending_action,
                result,
                duration_ms,
            )
        machine = dispatcher.task_runner.state_machine
        if getattr(result, "success", False):
            task = machine.transition(
                task,
                TaskState.VERIFYING,
                reason="confirmed_action_result_received",
            )
            task = machine.transition(
                task,
                TaskState.SUCCESS,
                reason="confirmed_action_verified",
                duration_ms=int(duration_ms),
            )
        else:
            task = machine.transition(
                task,
                TaskState.FAILED,
                reason="confirmed_action_failed",
                duration_ms=int(duration_ms),
            )
        dispatcher.task_history.add(task)
        if self.conversation_session is not None:
            self.conversation_session.set_last_task(task.to_dict())
        return True

    def store_pending_action_task_history(self, dispatcher, pending_action, result, duration_ms):
        """Store a lightweight RuntimeTask for confirmed one-step mutations."""
        ability = str(pending_action.get("ability", "") or "")
        action = str(pending_action.get("action", "") or "")

        if ability == "":
            return False

        status = TaskState.SUCCESS if getattr(result, "success", False) else TaskState.FAILED
        record = TaskStepRecord(
            step_index=1,
            tool_name=ability,
            action=action,
            status=status,
            attempts=1,
            duration_ms=int(duration_ms),
            error=getattr(result, "error", ""),
        )
        task_runner = getattr(dispatcher, "task_runner", None)
        machine = getattr(task_runner, "state_machine", None) or TaskStateMachine()
        task = RuntimeTask(id="", goal=f"{ability}.{action}")
        if task_runner is not None:
            task = task_runner.reflect_compiled_plan(task)
        else:
            for state, reason in (
                (TaskState.PLANNING, "legacy_plan_completed"),
                (TaskState.VALIDATING, "legacy_validation_completed"),
                (TaskState.OPTIMIZING, "legacy_optimization_completed"),
                (TaskState.VALIDATING, "legacy_revalidation_completed"),
                (TaskState.READY, "legacy_plan_ready"),
            ):
                task = machine.transition(task, state, reason=reason)
        task = machine.transition(task, TaskState.RUNNING, reason="legacy_confirmed_action_started")
        if status == TaskState.SUCCESS:
            task = machine.transition(
                task,
                TaskState.VERIFYING,
                reason="legacy_confirmed_action_result_received",
                completed_steps=(1,),
                step_records=(record,),
            )
            task = machine.transition(
                task,
                TaskState.SUCCESS,
                reason="legacy_confirmed_action_verified",
                duration_ms=int(duration_ms),
            )
        else:
            task = machine.transition(
                task,
                TaskState.FAILED,
                reason="legacy_confirmed_action_failed",
                failed_steps=(1,),
                step_records=(record,),
                duration_ms=int(duration_ms),
            )
        history = getattr(dispatcher, "task_history", None)

        if history is not None and hasattr(history, "add"):
            history.add(task)

        if self.conversation_session is not None:
            self.conversation_session.set_last_task(task.to_dict())

        return True

    def execute_pending_plan_continuation(
        self,
        pending_action,
        confirmed_tool_result,
        runtime_task=None,
    ):
        """Resume remaining plan steps after a confirm-required step succeeds."""
        plan = pending_action.get("plan")
        step_index = int(pending_action.get("step_index", 0) or 0)

        if plan is None or step_index <= 0 or step_index >= len(getattr(plan, "steps", []) or []):
            return ""

        if should_skip_embedded_google_calendar_reminder_continuation(pending_action, confirmed_tool_result):
            trace_event(
                "voice.pending_plan.continuation_skipped",
                reason="google_calendar_reminder_embedded",
                remind_before=pending_action.get("input_data", {}).get("remind_before_minutes", ""),
            )
            return ""

        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is None:
            return ""

        context = {}
        confirmed_step = list(getattr(plan, "steps", []) or [])[step_index - 1]
        dispatcher.task_runner.update_context(context, confirmed_step, confirmed_tool_result)
        confirmed_step_result = PlanStepResult(
            step_index=confirmed_step.index,
            tool_name=confirmed_step.tool_name,
            success=getattr(confirmed_tool_result, "success", False),
            response=get_tool_result_response(confirmed_tool_result),
            tool_result=confirmed_tool_result,
            error=getattr(confirmed_tool_result, "error", ""),
        )
        plan_result = dispatcher.execute_plan(
            plan,
            confirmed=True,
            start_index=step_index,
            initial_context=context,
            pre_step_results=[confirmed_step_result],
            runtime_task=runtime_task,
        )
        return getattr(plan_result, "response", "")

    def remember_calendar_tool_output(self, pending_action, output):
        """Store confirmed Calendar create/list results for follow-up reminders."""
        if self.conversation_session is None:
            return False

        if str(pending_action.get("ability", "")) != "calendar":
            return False

        data = getattr(output, "data", None)
        return self.store_calendar_result(data)

    def remember_recalled_memory(self, intent_result):
        """Store the last recalled memory entry for follow-up questions."""
        entry = extract_recalled_memory_entry(intent_result)

        if entry is None or self.conversation_session is None:
            return False

        memory_date = extract_memory_date(entry)

        if memory_date == "":
            return False

        self.conversation_session.set_last_memory_result({
            "key": getattr(entry, "key", ""),
            "value": getattr(entry, "value", ""),
            "date": memory_date,
            "category": getattr(entry, "category", ""),
            "scope": getattr(entry, "scope", ""),
        })
        return True

    def try_memory_date_elapsed_reply(self, user_message):
        """Answer elapsed-date follow-ups from the last recalled memory."""
        if self.conversation_session is None:
            return None

        if not is_memory_date_elapsed_question(user_message):
            return None

        memory = self.conversation_session.get_last_memory_result() or {}
        source = "last_memory_result"

        if not is_valid_memory_date_payload(memory):
            inferred_key = infer_memory_date_elapsed_key(user_message)
            memory = self.recall_memory_date_by_key(inferred_key)
            source = "direct_key" if memory else ""

        trace_event(
            "memory.elapsed_intent",
            matched=bool(memory),
            source=source,
        )
        memory_date = str(memory.get("date", ""))

        if not is_iso_date(memory_date):
            return None

        current_date = today()
        elapsed_days = elapsed_days_since(memory_date, current_date=current_date)
        trace_event(
            "memory.date_elapsed",
            key=memory.get("key", ""),
            start_date=memory_date,
            current_date=current_date,
            elapsed_days=elapsed_days,
        )
        return f"{format_korean_date(current_date)} 기준 {elapsed_days}일 지났습니다."

    def remember_calendar_result(self, intent_result):
        """Store the last listed calendar events for follow-up questions."""
        calendar_result = extract_calendar_result(intent_result)

        if calendar_result is None:
            return False

        return self.store_calendar_result(calendar_result)

    def remember_reminder_result(self, intent_result):
        """Store the last Reminder result for relative follow-ups."""
        if self.conversation_session is None:
            return False

        reminder = extract_reminder_result(intent_result)

        if reminder is None:
            return False

        self.conversation_session.set_last_reminder(reminder)
        return True

    def remember_runtime_task(self, intent_result):
        """Store the last RuntimeTask summary for relative task references."""
        if self.conversation_session is None:
            return False

        task = getattr(intent_result, "task", None)

        if task is None:
            return False

        self.conversation_session.bind_runtime_task(task)

        if hasattr(task, "to_dict"):
            self.conversation_session.set_last_task(task.to_dict())
        else:
            self.conversation_session.set_last_task({"id": getattr(task, "id", ""), "status": str(getattr(task, "status", ""))})

        return True

    def store_calendar_result(self, calendar_result):
        """Store CalendarResult events for follow-up questions."""
        if calendar_result is None:
            return False

        events = [
            {
                "id": getattr(event, "id", ""),
                "title": getattr(event, "title", ""),
                "date": getattr(event, "date", ""),
                "time": getattr(event, "time", ""),
                "location": getattr(event, "location", ""),
                "participants": list(getattr(event, "participants", []) or []),
            }
            for event in getattr(calendar_result, "events", [])
        ]

        if len(events) == 0:
            return False

        self.runtime_last_calendar_result = {"events": events}
        self.runtime_last_calendar_event = events[0]

        if self.conversation_session is not None:
            self.conversation_session.set_last_calendar_result(self.runtime_last_calendar_result)
            self.conversation_session.set_last_calendar_event(self.runtime_last_calendar_event)

        return True

    def try_calendar_reminder_follow_up_reply(self, user_message):
        """Create a reminder for the last calendar event from a short follow-up."""
        if self.conversation_session is None or self.intent_runtime is None:
            return None

        remind_before = parse_reminder_before_follow_up(user_message)

        if remind_before is None:
            return None

        calendar = self.conversation_session.get_last_calendar_result() or {}
        events = calendar.get("events", [])

        if len(events) == 0:
            return None

        event = events[0]
        event_date = event.get("date", "")
        event_time = event.get("time", "") or "00:00"

        if event_date == "":
            return None

        if len(event_time.split(":")) == 2:
            event_time = f"{event_time}:00"

        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is None:
            return None

        trace_event(
            "reminder.follow_up",
            source="last_calendar_result",
            title=event.get("title", ""),
            remind_before=remind_before,
        )
        result = dispatcher.execute(
            ToolRequest(
                tool_name="reminder",
                input_data={
                    "action": "create",
                    "title": event.get("title", ""),
                    "datetime": f"{event_date}T{event_time}",
                    "remind_before": remind_before,
                    "raw_text": user_message,
                },
            )
        )

        if not getattr(result, "success", False):
            return getattr(result, "error", "알림 등록에 실패했습니다.")

        output = getattr(result, "output", None)

        if hasattr(output, "to_natural_language"):
            return output.to_natural_language()

        return "알림을 등록했습니다."

    def try_calendar_follow_up_reply(self, user_message):
        """Answer follow-up questions about the last calendar result."""
        if self.conversation_session is None:
            return None

        index = parse_calendar_follow_up_index(user_message)

        if index < 0:
            return None

        calendar = self.conversation_session.get_last_calendar_result() or {}
        events = calendar.get("events", [])

        if len(events) == 0:
            return None

        if index >= len(events):
            return "해당 순서의 일정은 없습니다."

        event = events[index]
        time_text = event.get("time", "")
        title = event.get("title", "")

        if time_text:
            return f"{index + 1}번째 일정은 {time_text} {title}입니다."

        return f"{index + 1}번째 일정은 {title}입니다."

    def try_calendar_update_reply(self, user_message):
        """Patch or delete the last referenced Calendar event."""
        if self.conversation_session is None or self.intent_runtime is None:
            return None

        calendar_event = self.get_last_calendar_event_context()
        update_input = build_calendar_update_input(user_message, calendar_event)

        if update_input is None:
            return None

        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is None:
            return None

        trace_event(
            "conversation.update",
            source="last_calendar_event",
            action=update_input.get("action", ""),
            event_id=update_input.get("event_id", ""),
            patch={key: value for key, value in update_input.items() if key not in ["action", "event_id", "raw_text"]},
        )
        result = dispatcher.execute(ToolRequest(tool_name="calendar", input_data=update_input))

        if not getattr(result, "success", False):
            return getattr(result, "error", "일정 수정에 실패했습니다.")

        output = getattr(result, "output", None)
        metadata = getattr(output, "metadata", {}) or {}

        if metadata.get("permission") == "confirm_required":
            self.conversation_session.set_pending_action(
                {
                    "ability": "calendar",
                    "action": update_input.get("action", ""),
                    "input_data": update_input,
                }
            )
            data = getattr(output, "data", None)
            return data.to_natural_language() if hasattr(data, "to_natural_language") else "확인이 필요합니다."

        data = getattr(output, "data", None)
        self.store_calendar_result(data)

        if hasattr(data, "to_natural_language"):
            return data.to_natural_language()

        return str(data or "")

    def get_last_calendar_event_context(self):
        """Return the most recent Calendar event from session or runtime memory."""
        if self.conversation_session is not None:
            calendar_event = self.conversation_session.get_last_calendar_event() or {}

            if calendar_event:
                return calendar_event

        return self.runtime_last_calendar_event or {}

    def recall_memory_date_by_key(self, key):
        """Recall one date memory by inferred key through the Memory Ability path."""
        if key == "" or self.intent_runtime is None:
            return {}

        dispatcher = getattr(self.intent_runtime, "tool_dispatcher", None)

        if dispatcher is None:
            return {}

        result = dispatcher.execute(
            ToolRequest(
                tool_name="memory",
                input_data={
                    "action": "recall",
                    "key": key,
                    "scope": "long_term",
                },
            )
        )

        if not getattr(result, "success", False):
            return {}

        output = getattr(result, "output", None)
        data = getattr(output, "data", None)
        entry = getattr(data, "entry", None)

        if not getattr(data, "found", False) or entry is None:
            return {}

        memory_date = extract_memory_date(entry)

        if memory_date == "":
            return {}

        return {
            "key": getattr(entry, "key", ""),
            "value": getattr(entry, "value", ""),
            "date": memory_date,
            "category": getattr(entry, "category", ""),
            "scope": getattr(entry, "scope", ""),
        }

    def advance_last_memory_result_turn(self):
        """Age session-scoped memory context after a follow-up turn."""
        if self.conversation_session is None:
            return

        self.conversation_session.advance_memory_result_turn()

    def publish_conversation_event(self, event_type):
        """Publish conversation lifecycle events."""
        if self.diagnostics_collector is None:
            return

        if not hasattr(self.diagnostics_collector, "publish"):
            return

        self.diagnostics_collector.publish(
            event_type,
            {
                "conversation": self.conversation_session.to_dict()
                if self.conversation_session is not None
                else None,
            },
        )

    def get_fallback_name(self):
        """Return a readable fallback provider name."""
        provider_name = self.get_provider_name()

        if provider_name == "mock":
            return "mock_llm"

        if provider_name.endswith("_llm"):
            return provider_name

        return f"{provider_name}_llm"

    def get_provider_name(self):
        """Return a readable active chat provider name."""
        provider = getattr(self.chat_service, "provider", None)
        metadata = getattr(provider, "last_metadata", None)
        provider_name = getattr(metadata, "provider_name", "")

        if provider_name == "":
            provider_name = getattr(provider, "provider_name", "")

        if provider_name == "":
            provider_name = provider.__class__.__name__ if provider is not None else "llm"

        return provider_name

    def get_session_id(self):
        """Return the current voice session ID when available."""
        if self.voice_session is None:
            return ""

        return getattr(self.voice_session, "session_id", "")

    def log_event(self, message):
        """Publish a diagnostics event when diagnostics is available."""
        if self.diagnostics_collector is None:
            return

        self.diagnostics_collector.log_event(message)


def choose_status(new_status, current_status):
    """Return the new status when provided, otherwise keep the current status."""
    if new_status is None:
        return current_status

    return new_status


def should_skip_voice_message(message):
    """Return whether STT output should stop before LLM or TTS."""
    text = str(message).strip()

    if text == "":
        return True

    lowered = text.lower()
    skipped_prefixes = [
        "speech recognition failed:",
        "microphone input failed:",
        "speechrecognition package is not installed.",
        "openai stt provider is not implemented yet.",
    ]

    return any(lowered.startswith(prefix) for prefix in skipped_prefixes)


def sanitize_debug_text(text):
    """Remove invalid control characters that can break console encoders."""
    return "".join(
        char if (ord(char) >= 32 or char in "\n\r\t") and not (0x80 <= ord(char) <= 0x9F) else "?"
        for char in str(text or "")
    )


def is_unprompted_short_follow_up_noise(message):
    """Return whether a free follow-up transcript is too weak to be a new command."""
    raw_text = str(message or "").strip()
    has_question_mark = "?" in raw_text or "\uff1f" in raw_text
    text = raw_text.strip(" .?!,\uff1f")

    if text == "":
        return True

    normalized = text.replace(" ", "")
    weak_subjects = {"내일", "할일", "일정", "알림", "사람", "리마인더"}

    if normalized in weak_subjects:
        return True

    if len(normalized) <= 2 and confirmation_decision(text) != "yes" and rejection_decision(text) != "no":
        return True

    if has_question_mark and len(normalized) >= 3:
        return False

    if " " not in text and len(normalized) >= 3:
        intentional_tokens = (
            "알려",
            "해줘",
            "보여",
            "등록",
            "삭제",
            "읽어",
            "답장",
            "보내",
            "찾아",
            "뭐",
            "어때",
            "언제",
            "어디",
            "누구",
            "왜",
            "계속",
            "다시",
        )
        referential_endings = ("은", "는", "도", "까", "지")
        if not contains_any(text, intentional_tokens) and not text.endswith(referential_endings):
            return True

    return False


def native_permission_question(graph):
    """Ask only for the Calendar mutation; invitation consent is separate."""
    calendar_nodes = tuple(
        node
        for node in getattr(graph, "nodes", ())
        if getattr(node, "capability_id", "") == "calendar.create_event"
    )
    if calendar_nodes:
        return (
            "일정 등록에는 사용자 확인이 필요합니다. 내 캘린더에만 "
            "일정을 생성하며 상대방에게 초대 메일은 아직 보내지 "
            "않습니다. 일정을 등록할까요?"
        )
    return "외부 변경을 계속하려면 사용자 확인이 필요합니다."


def native_execution_response(graph, execution, language="ko"):
    """Return a concise user response while preserving structured execution data."""
    primary = next(iter(getattr(execution, "graph_outputs", {}).values()), "")
    automation_node = next(
        (
            node for node in getattr(graph, "nodes", ())
            if getattr(node, "capability_id", "") == "automation.workflow.run"
        ),
        None,
    )
    if automation_node is None:
        return str(primary or "완료했습니다.")

    result = primary if isinstance(primary, dict) else {}
    execution_id = str(result.get("execution_id", "") or "").strip()
    status = result.get("status")
    verified = (
        not getattr(execution, "error", "")
        and bool(execution_id)
        and getattr(status, "value", status) == "SUCCESS"
        and result.get("verified") is True
    )
    binding = getattr(automation_node, "inputs", {}).get("workflow_name")
    workflow_name = str(getattr(binding, "value", "") or "").strip()
    language = str(language or "ko").lower()
    if language.startswith("en"):
        label = workflow_name or "the requested automation"
        suffix = f" Execution ID: {execution_id}." if execution_id else ""
        if not verified:
            return f"Couldn't verify that {label} completed successfully.{suffix}"
        return f"Ran {label}.{suffix} The result was verified."
    if language.startswith("ja"):
        label = workflow_name or "リクエストされた自動化"
        suffix = f" 実行 ID は {execution_id} です。" if execution_id else ""
        if not verified:
            return f"{label}が正常に完了したことを確認できませんでした。{suffix}"
        return f"{label}を実行しました。{suffix}結果の検証も完了しました。"
    label = workflow_name or "요청한 자동화"
    suffix = f" n8n 실행 ID는 {execution_id}입니다." if execution_id else ""
    if not verified:
        return f"{label}: 정상 완료를 확인하지 못했습니다.{suffix}"
    return f"{label}를 실행했습니다.{suffix} 결과 검증도 완료했습니다."


def native_invitation_question(graph):
    """Ask for the invitation as a second, independent external action."""
    return (
        "일정을 등록한 뒤 상대방에게 Google Calendar 초대장도 "
        "보낼까요?"
    )


def graph_has_invitation_candidate(graph):
    """Return whether a Calendar create has a resolved attendee candidate."""
    return any(
        node.capability_id == "calendar.create_event"
        and "participants" in node.inputs
        for node in getattr(graph, "nodes", ())
    )


def graph_sends_calendar_invitations(graph):
    """Return the immutable plan's explicit invitation choice."""
    for node in getattr(graph, "nodes", ()):
        if node.capability_id != "calendar.create_event":
            continue
        binding = node.inputs.get("send_invitations")
        if binding is not None:
            return bool(binding.value)
    return False


def calendar_invitation_variant(coordinator, pending, enabled):
    """Create and validate a new immutable graph version for invitation consent."""
    from datetime import timezone
    from uuid import uuid4

    from jarvis.capability_planning.execution_snapshot import (
        canonical_hash,
        validation_projection,
    )
    from jarvis.native_task_graph import NativeTaskGraphSerializer

    graph = pending["graph"]
    nodes = []
    for node in graph.nodes:
        if node.capability_id != "calendar.create_event":
            nodes.append(node)
            continue
        inputs = dict(node.inputs)
        invitation = inputs.get("send_invitations")
        if invitation is None:
            raise ValueError("Calendar invitation choice is not represented in the graph.")
        inputs["send_invitations"] = replace(invitation, value=bool(enabled))
        nodes.append(replace(node, inputs=inputs))
    now = datetime.now(timezone.utc)
    variant = replace(
        graph,
        graph_id=f"{graph.graph_id}-invitation-{uuid4()}",
        version=graph.version + 1,
        nodes=tuple(nodes),
        metadata={
            **dict(graph.metadata),
            "calendarInvitationApproved": str(bool(enabled)).lower(),
        },
        updated_at=now,
    )
    mappings = tuple(pending.get("mappings", ()))
    report = coordinator.execution_snapshot_factory.validator.validate(
        variant,
        coordinator.capability_snapshot,
        goal=pending.get("goal"),
        mappings=mappings,
    )
    if not report.is_valid:
        raise ValueError("Calendar invitation graph variant is invalid.")
    original_snapshot = pending["snapshot"]
    snapshot = replace(
        original_snapshot,
        graph_hash=canonical_hash(NativeTaskGraphSerializer.to_dict(variant)),
        validation_hash=canonical_hash(validation_projection(report)),
        snapshot_id=f"execution-plan-{uuid4()}",
        created_at=now,
    )
    return variant, snapshot, report


def is_context_free_confirmation(message):
    """Reject yes/no transcripts when no action has asked for confirmation."""
    text = normalize_confirmation_text(message).replace(" ", "")
    return text in {
        "응",
        "예",
        "네",
        "어",
        "그래",
        "좋아",
        "아니",
        "아니요",
        "싫어",
        "취소",
        "no",
        "yes",
    }


def contains_any(text, tokens):
    """Return whether any token is present in text."""
    return any(token in str(text or "") for token in tokens)


def safe_tool_like_failed_request_reply(message):
    """Return a clarification instead of free-form LLM text for failed tool-like requests."""
    text = str(message or "").strip()

    if text == "":
        return None

    if is_alarm_like_request(text):
        return "알림 시간을 다시 말씀해 주세요."

    if is_todo_like_failed_request(text):
        return "할 일 내용과 추가 여부를 다시 말씀해 주세요."

    if is_mail_like_failed_request(text):
        return "메일을 찾으려는 건가요? 예를 들어 최근 메일 알려줘처럼 말씀해 주세요."

    if is_contact_like_failed_request(text):
        return "연락처에서 어떤 정보를 찾을지 다시 말씀해 주세요."

    if is_calendar_like_failed_request(text):
        return "일정에서 어떤 내용을 확인할지 다시 말씀해 주세요."

    if is_current_info_like_failed_request(text):
        return "실시간 정보 요청을 정확히 해석하지 못했습니다. 무엇을 확인할지 다시 말씀해 주세요."

    return None


def build_calendar_update_input(message, calendar_event):
    """Return Calendar update/delete input for relative event references."""
    if not calendar_event:
        return None

    text = str(message or "").strip()

    if text == "":
        return None

    event_id = str(calendar_event.get("id", "") or "").strip()

    if event_id == "" and str(calendar_event.get("title", "") or "").strip() == "":
        return None

    if is_calendar_delete_update_text(text):
        return {
            "action": "delete",
            "event_id": event_id,
            "title": "" if event_id else calendar_event.get("title", ""),
            "raw_text": text,
        }

    if not is_calendar_patch_update_text(text):
        return None

    patch = extract_calendar_update_patch(text, calendar_event)

    if len(patch) == 0:
        return None

    patch.update(
        {
            "action": "update",
            "event_id": event_id,
            "raw_text": text,
        }
    )

    if event_id == "":
        patch["title"] = patch.get("title") or calendar_event.get("title", "")

    return patch


def is_calendar_delete_update_text(text):
    """Return whether text asks to delete the referenced calendar event."""
    return contains_any(text, ["삭제", "지워", "취소"]) and contains_any(
        text,
        ["그거", "그 일정", "그 약속", "방금", "일정", "약속"],
    )


def is_calendar_patch_update_text(text):
    """Return whether text asks to patch a referenced calendar event."""
    return contains_any(text, ["바꿔", "변경", "수정", "말고", "아니고", "추가", "빼", "제외"])


def extract_calendar_update_patch(text, calendar_event):
    """Extract a partial Calendar patch from a short correction utterance."""
    patch = {}
    fields = extract_calendar_fields(text)
    date_value = parse_calendar_update_date(text) or fields.get(FIELD_DATE, "")
    time_value = parse_calendar_update_time(text) or fields.get(FIELD_TIME, "")
    location = parse_calendar_update_location(text)
    participants = parse_calendar_update_participants(text, calendar_event)

    if date_value:
        patch[FIELD_DATE] = date_value
    if time_value:
        patch[FIELD_TIME] = time_value
    if location:
        patch[FIELD_LOCATION] = location
    if participants:
        patch[FIELD_PARTICIPANTS] = participants

    title = parse_calendar_update_title(text, patch)

    if title:
        patch[FIELD_TITLE] = title

    return patch


def parse_calendar_update_date(text):
    """Parse compact Korean date corrections."""
    current = date.today()

    if "모레" in text:
        return (current + timedelta(days=2)).isoformat()
    if "내일" in text:
        return (current + timedelta(days=1)).isoformat()
    if "오늘" in text:
        return current.isoformat()

    month_day = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", text)

    if month_day:
        return date(current.year, int(month_day.group(1)), int(month_day.group(2))).isoformat()

    day_only = re.search(r"(\d{1,2})\s*일", text)

    if not day_only:
        return ""

    day = int(day_only.group(1))
    month = current.month
    year = current.year

    if day < current.day:
        month += 1

        if month > 12:
            month = 1
            year += 1

    return date(year, month, day).isoformat()


def parse_calendar_update_time(text):
    """Parse compact Korean time corrections."""
    match = re.search(r"(오전|오후)?\s*(\d{1,2})\s*시(?:\s*(\d{1,2})\s*분)?", text)

    if not match:
        return ""

    period = match.group(1) or ""
    hour = int(match.group(2))
    minute = int(match.group(3) or 0)

    if period == "오후" and hour < 12:
        hour += 12
    elif period == "오전" and hour == 12:
        hour = 0
    elif period == "" and 1 <= hour <= 6:
        hour += 12

    return f"{hour:02d}:{minute:02d}"


def parse_calendar_update_location(text):
    """Parse location patch text."""
    normalized_text = str(text or "").replace("설립", "서울역")
    explicit = re.search(r"(?:장소는|장소|위치는|위치|에서)\s*([가-힣A-Za-z0-9 ]+)", normalized_text)

    if explicit:
        return clean_calendar_update_fragment(explicit.group(1))

    directional = re.search(r"([가-힣A-Za-z0-9 ]+?)(?:으로|로)\s*(?:바꿔|변경|수정)", normalized_text)

    if not directional:
        return ""

    candidate = clean_calendar_update_fragment(directional.group(1))

    if any(token in candidate for token in ["역", "월드", "공단", "센터", "병원", "카페", "회사", "집"]):
        return candidate

    return ""


def parse_calendar_update_participants(text, calendar_event):
    """Parse participant additions/removals while preserving existing participants."""
    is_add = "추가" in text
    is_remove = contains_any(text, ["빼", "빼줘", "빼 줘", "제외", "제외해"])

    if not is_add and not is_remove:
        return []

    known_people = ["아야", "유이", "유리"]
    current = list(calendar_event.get("participants", []) or [])

    if is_remove:
        return [person for person in current if person not in text]

    for person in known_people:
        if person in text and person not in current:
            current.append(person)

    return current


def parse_calendar_update_title(text, patch):
    """Parse title patch when the update is not clearly date/time/location/participants."""
    if any(field in patch for field in [FIELD_DATE, FIELD_TIME, FIELD_LOCATION, FIELD_PARTICIPANTS]):
        return ""

    cleaned = re.split(r"(?:아니고|말고)", text)[-1]
    cleaned = clean_calendar_update_fragment(cleaned)

    if cleaned in ["", "그거", "그 일정", "그 약속", "일정", "약속"]:
        return ""

    return cleaned


def clean_calendar_update_fragment(text):
    """Remove update command suffixes from a patch fragment."""
    cleaned = str(text or "")

    for token in [
        "그거",
        "그 일정",
        "그 약속",
        "방금 만든 거",
        "방금",
        "으로",
        "로",
        "바꿔줘",
        "바꿔 줘",
        "바꿔",
        "변경해줘",
        "변경해 줘",
        "변경",
        "수정해줘",
        "수정해 줘",
        "수정",
        "추가해줘",
        "추가해 줘",
        "추가",
        "해줘",
        "해 줘",
    ]:
        cleaned = cleaned.replace(token, " ")

    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip(" .,?!")


def is_successful_calendar_create(data):
    """Return whether CalendarResult represents a successful create."""
    return (
        getattr(data, "action", "") == "create"
        and bool(getattr(data, "success", False))
        and len(getattr(data, "events", []) or []) > 0
    )


def extract_recalled_memory_entry(intent_result):
    """Return a recalled MemoryEntry from a runtime result when present."""
    output = getattr(intent_result, "tool_output", None)
    data = getattr(output, "data", None)

    if getattr(data, "action", "") != "recall":
        return None

    if not getattr(data, "found", False):
        return None

    return getattr(data, "entry", None)


def runtime_result_from_plan_result(plan_result, plan):
    """Adapt Runtime Dispatcher PlanResult to the legacy Voice RuntimeResult shape."""
    step_results = list(getattr(plan_result, "step_results", []) or [])
    selected_step = next(
        (
            step
            for step in reversed(step_results)
            if step_requires_confirmation(step)
        ),
        step_results[0] if step_results else None,
    )
    selected_tool_result = (
        getattr(selected_step, "tool_result", None)
        if selected_step is not None
        else None
    )
    tool_name = (
        getattr(selected_step, "tool_name", "")
        if selected_step is not None
        else ""
    )
    tool_output = unwrap_tool_output(selected_tool_result)

    return RuntimeResult(
        handled=True,
        tool=tool_name,
        tool_name=tool_name,
        response=getattr(plan_result, "response", ""),
        plan=plan,
        success=bool(getattr(plan_result, "success", False)),
        error=getattr(plan_result, "error", ""),
        fallback_used=False,
        tool_output=tool_output,
        task=getattr(plan_result, "task", None),
        graph_id=getattr(plan_result, "graph_id", ""),
    )


def step_requires_confirmation(step):
    """Return whether a plan step produced a frozen confirmation request."""
    tool_result = getattr(step, "tool_result", None)
    output = unwrap_tool_output(tool_result)
    metadata = getattr(output, "metadata", {}) or {}
    return metadata.get("permission") == "confirm_required"


def unwrap_tool_output(tool_result):
    """Return the AbilityResult stored inside a ToolResult when present."""
    if tool_result is None:
        return None

    output = getattr(tool_result, "output", None)

    if output is not None:
        return output

    return tool_result


def extract_calendar_result(intent_result):
    """Return CalendarResult from a handled runtime result when present."""
    if getattr(intent_result, "tool", "") != "calendar" and getattr(intent_result, "tool_name", "") != "calendar":
        return None

    output = getattr(intent_result, "tool_output", None)
    data = getattr(output, "data", None)

    if getattr(data, "action", "") not in ["list", "create"]:
        return None

    if len(getattr(data, "events", [])) == 0:
        return None

    return data


def extract_reminder_result(intent_result):
    """Return the last ReminderEntry from a handled runtime result when present."""
    if getattr(intent_result, "tool", "") != "reminder" and getattr(intent_result, "tool_name", "") != "reminder":
        return None

    output = getattr(intent_result, "tool_output", None)
    data = getattr(output, "data", None)
    reminders = list(getattr(data, "reminders", []) or [])

    if len(reminders) == 0:
        return None

    reminder = reminders[0]

    if hasattr(reminder, "to_dict"):
        return reminder.to_dict()

    return {
        "id": getattr(reminder, "id", ""),
        "title": getattr(reminder, "title", ""),
        "datetime": getattr(reminder, "datetime", ""),
        "trigger_time": getattr(reminder, "trigger_time", ""),
        "status": getattr(reminder, "status", ""),
    }


def extract_pending_action(intent_result):
    """Return pending action data from a confirm-required AbilityResult."""
    output = getattr(intent_result, "tool_output", None)
    metadata = getattr(output, "metadata", {}) or {}

    if metadata.get("permission") != "confirm_required":
        return None

    query = metadata.get("query")
    action = getattr(query, "action", "")
    ability = metadata.get("ability_id", getattr(intent_result, "tool", ""))

    if ability == "":
        ability = getattr(intent_result, "tool_name", "")

    pending_action = {
        "ability": ability,
        "action": action,
        "input_data": query_to_input_data(query),
    }

    plan = getattr(intent_result, "plan", None)

    if plan is not None:
        pending_action["plan"] = plan
        step_index = pending_step_index(plan, ability)
        pending_action["step_index"] = step_index
        pending_action["input_data"] = merge_pending_step_input_data(
            pending_action["input_data"],
            plan,
            step_index,
        )

        if should_suppress_pending_calendar_auto_reminder(plan, step_index, ability):
            pending_action["input_data"]["_suppress_auto_reminder"] = True

    task = getattr(intent_result, "task", None)
    if task is not None and getattr(task, "status", None) == TaskState.WAIT_CONFIRM:
        pending_action["task_id"] = getattr(task, "id", "")

    return pending_action


def merge_pending_step_input_data(input_data, plan, step_index):
    """Preserve planner-only fields when a confirm-required query is serialized."""
    merged = dict(input_data or {})

    if step_index <= 0:
        return merged

    for step in getattr(plan, "steps", []) or []:
        try:
            current_index = int(getattr(step, "index", 0))
        except (TypeError, ValueError):
            current_index = 0

        if current_index != step_index:
            continue

        for key, value in dict(getattr(step, "input_data", {}) or {}).items():
            if value in [None, ""]:
                continue

            if key not in merged or merged.get(key) in [None, ""]:
                merged[key] = value

        return merged

    return merged


def pending_step_index(plan, ability):
    """Return the one-based step index that is waiting for confirmation."""
    for step in getattr(plan, "steps", []) or []:
        step_tool = getattr(step, "tool_name", getattr(step, "tool", ""))

        if step_tool == ability:
            try:
                return int(getattr(step, "index", 0))
            except (TypeError, ValueError):
                return 0

    return 0


def should_suppress_pending_calendar_auto_reminder(plan, step_index, ability):
    """Return whether a pending Calendar action has an explicit Reminder continuation."""
    if ability != "calendar" or step_index <= 0:
        return False

    for step in getattr(plan, "steps", []) or []:
        if getattr(step, "tool_name", getattr(step, "tool", "")) != "reminder":
            continue

        if step_index in tuple(getattr(step, "depends_on", ()) or ()):
            return True

    return False


def should_skip_embedded_google_calendar_reminder_continuation(pending_action, confirmed_tool_result):
    """Return whether Google Calendar already stored the dependent reminder."""
    if str(pending_action.get("ability", "") or "") != "calendar":
        return False

    input_data = dict(pending_action.get("input_data", {}) or {})

    if not bool(input_data.get("_suppress_auto_reminder", False)):
        return False

    expected = input_data.get("remind_before_minutes")

    if expected in [None, ""]:
        return False

    try:
        expected = int(expected)
    except (TypeError, ValueError):
        return False

    output = getattr(confirmed_tool_result, "output", None)
    data = getattr(output, "data", None)

    if not bool(getattr(data, "success", False)):
        return False

    if str(getattr(data, "provider", "") or "").lower() != "google":
        return False

    if str(getattr(data, "action", "") or "") != "create":
        return False

    for event in list(getattr(data, "events", []) or []):
        try:
            reminder_values = [int(value) for value in list(getattr(event, "reminder_minutes", []) or [])]
        except (TypeError, ValueError):
            reminder_values = []

        if expected in reminder_values:
            return True

    return False


def get_tool_result_response(tool_result):
    """Return a stable response string for a ToolResult."""
    output = getattr(tool_result, "output", None)

    if hasattr(output, "to_natural_language"):
        return output.to_natural_language()

    if output is not None:
        return str(output)

    return getattr(tool_result, "error", "")


def query_to_input_data(query):
    """Serialize a confirmable query to Tool input."""
    if hasattr(query, "to") and hasattr(query, "subject") and hasattr(query, "body"):
        return query.to_input_data()

    if hasattr(query, "workflow_key"):
        return integration_query_to_input_data(query)

    if hasattr(query, "due_at") and hasattr(query, "date_scope"):
        return todo_query_to_input_data(query)

    if hasattr(query, "display_name") and hasattr(query, "attribute"):
        return contact_query_to_input_data(query)

    return calendar_query_to_input_data(query)


def integration_query_to_input_data(query):
    """Serialize an IntegrationQuery-like object to Tool input."""
    return {
        "workflow_key": getattr(query, "workflow_key", ""),
        "action": getattr(query, "action", ""),
        "payload": dict(getattr(query, "payload", {}) or {}),
        "raw_text": getattr(query, "raw_text", ""),
        "conversation_id": getattr(query, "conversation_id", ""),
        "session_id": getattr(query, "session_id", ""),
        "workflow_id": getattr(query, "workflow_id", ""),
        "idempotency_key": getattr(query, "idempotency_key", ""),
        "max_retry": getattr(query, "max_retry", 0),
        "retry_delay_seconds": getattr(query, "retry_delay_seconds", 0.0),
        "metadata": dict(getattr(query, "metadata", {}) or {}),
    }


def extract_pending_clarification(intent_result, user_message):
    """Return clarification state to keep for the next user turn."""
    native_pending = getattr(
        intent_result, "pending_clarification", None
    )
    if native_pending:
        return dict(native_pending)

    contact_pending = extract_contact_ambiguous_clarification(intent_result)

    if contact_pending is not None:
        return contact_pending

    plan = getattr(intent_result, "plan", None)

    if plan is None:
        return None

    if not getattr(plan, "requires_clarification", False):
        return None

    question = str(getattr(plan, "clarification_question", "") or getattr(intent_result, "response", "") or "")
    raw_text = str(user_message or "")

    if question == "일정을 누구에게 메일로 보낼까요?":
        return {
            "kind": "mail_calendar_recipient",
            "raw_text": raw_text,
            "question": question,
        }

    if not is_reminder_time_clarification(question, raw_text):
        return None

    title = extract_pending_reminder_title(raw_text)

    return {
        "kind": "reminder_time",
        "title": title,
        "raw_text": raw_text,
        "question": question,
    }


def extract_contact_ambiguous_clarification(intent_result):
    """Return pending clarification for ambiguous Contact search results."""
    output = getattr(intent_result, "tool_output", None)
    data = getattr(output, "data", None)

    if getattr(data, "action", "") != "get":
        return None

    if getattr(data, "error_code", "") != "contact_ambiguous":
        return None

    contacts = tuple(contact_to_pending_dict(contact) for contact in list(getattr(data, "contacts", []) or ()))
    contacts = tuple(contact for contact in contacts if contact.get("display_name", ""))

    if not contacts:
        return None

    return {
        "kind": "contact_ambiguous",
        "attribute": contact_attribute_from_fields(getattr(data, "changed_fields", ()) or ()),
        "contacts": contacts,
        "question": getattr(data, "message", "") or getattr(intent_result, "response", ""),
    }


def contact_to_pending_dict(contact):
    """Serialize a Contact candidate for pending clarification."""
    return {
        "id": str(getattr(contact, "id", "") or ""),
        "display_name": str(getattr(contact, "display_name", "") or ""),
        "aliases": list(getattr(contact, "aliases", ()) or ()),
        "emails": list(getattr(contact, "emails", ()) or ()),
        "phones": list(getattr(contact, "phones", ()) or ()),
        "birthday": str(getattr(contact, "birthday", "") or ""),
        "metadata": dict(getattr(contact, "metadata", {}) or {}),
        "revision": int(getattr(contact, "revision", 0) or 0),
    }


def contact_attribute_from_fields(fields):
    """Return a Contact get attribute from changed_fields."""
    for field in fields or ():
        if field in {"email", "phone", "birthday", "contact"}:
            return field
    return "contact"


def contact_candidate_ordinal(text):
    """Return a 1-based candidate number from a short clarification answer."""
    normalized = str(text or "").strip().replace(" ", "")
    words = {
        "첫번째": 1,
        "첫째": 1,
        "두번째": 2,
        "둘째": 2,
        "세번째": 3,
        "셋째": 3,
    }
    for token, value in words.items():
        if token in normalized:
            return value
    matched = re.search(r"([1-9])(?:번|번째)?", normalized)
    return int(matched.group(1)) if matched else 0


def is_mail_recipient_answer(value):
    """Return whether a short clarification can safely identify a recipient."""
    text = str(value or "").strip()
    if not text or len(text) > 120:
        return False
    if "@" in text:
        return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text))
    return bool(re.fullmatch(r"[0-9A-Za-z가-힣._ -]{1,40}", text))


def normalize_mail_recipient_answer(value):
    """Extract a recipient from a natural clarification reply."""
    text = str(value or "").strip().rstrip(".?!")
    if "@" in text:
        return text

    send_suffix = re.search(
        r"\s*(?:메일(?:로)?\s*)?(?:보내\s*줘|보내줘|보내러|보내|전송해\s*줘|전송해줘|전송해)\s*$",
        text,
    )
    if send_suffix:
        text = text[: send_suffix.start()].strip()
        text = re.sub(r"(?:에게|한테|으로|로|에)$", "", text).strip()
    return text


def format_confirmed_contact_candidate(contact_data, attribute):
    """Format a confirmed ambiguous Contact candidate as a normal get result."""
    from jarvis.abilities.native.contacts.result import ContactResult
    from jarvis.core.contacts import contact_from_dict

    data = dict(contact_data or {})
    metadata = dict(data.get("metadata", {}) or {})
    contact = contact_from_dict(data)
    result = ContactResult(
        success=True,
        action="get",
        contact=contact,
        contacts=(contact,),
        changed_fields=(str(attribute or "contact"),),
        revision=getattr(contact, "revision", 0),
        provider=str(metadata.get("provider") or "google_contacts"),
        external_id=str(metadata.get("external_id") or metadata.get("google_resource_name") or ""),
    )
    return result.to_natural_language()


def is_reminder_time_clarification(question, raw_text):
    """Return whether the clarification asks for a missing reminder delay."""
    text = f"{question} {raw_text}"
    reminder_tokens = ["\uc54c\ub824", "\uc54c\ub9bc", "\uc54c\ub78c", "\ucc59\uaca8", "\ub9ac\ub9c8\uc778\ub354"]
    time_question_tokens = ["\uba87 \ubd84", "\uba87\ubd84", "\uc5b8\uc81c", "\uc774\ub530\uac00", "\uc870\uae08"]
    return any(token in text for token in reminder_tokens) and any(token in text for token in time_question_tokens)


def extract_pending_reminder_title(raw_text):
    """Extract a reminder title from the original ambiguous request."""
    text = str(raw_text or "").strip()

    if "\ubb3c" in text and ("\ub9c8\uc2dc" in text or "\uba39" in text):
        return "\ubb3c \ub9c8\uc2dc\uae30"

    cleaned = text

    for token in [
        "\uc870\uae08",
        "\uc774\ub530\uac00",
        "\uc774\ub530",
        "\uc7a0\uc2dc \ud6c4",
        "\ub098\uc911\uc5d0",
        "\uc54c\ub824\uc918",
        "\uc54c\ub824 \uc918",
        "\ucc59\uaca8\uc918",
        "\ucc59\uaca8 \uc918",
        "\ud574\uc918",
        "\ud574 \uc918",
        "\ub9d0\ud574\uc918",
        "\ub9d0\ud574 \uc918",
    ]:
        cleaned = cleaned.replace(token, " ")

    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .?!")
    cleaned = re.sub(r"\s*(\ub77c\uace0|\ud558\ub77c\uace0)$", "", cleaned).strip()
    return cleaned or "\uc54c\ub9bc"


def parse_relative_minutes(text):
    """Parse a minute delay from a follow-up answer."""
    match = re.search(r"(\d+)\s*\ubd84", str(text or ""))

    if not match:
        return None

    try:
        minutes = int(match.group(1))
    except ValueError:
        return None

    if minutes <= 0:
        return None

    return minutes


def is_alarm_like_request(message):
    """Return whether failed routing should stay away from LLM fake success."""
    text = str(message or "").strip()

    if text == "":
        return False

    alarm_tokens = ["알람", "알림", "리마인더", "깨워"]
    reminder_action_tokens = ["등록", "설정", "예약", "알려줘", "알려 줘"]
    time_tokens = ["분 뒤", "분 후", "시간 뒤", "시간 후", "분 전", "시간 전", "내일", "오늘", "오후", "오전"]

    if any(token in text for token in alarm_tokens):
        return True

    if any(token in text for token in reminder_action_tokens) and any(token in text for token in time_tokens):
        return True

    return False


def is_todo_like_failed_request(message):
    """Return whether failed routing should stay away from LLM fake success for Todo-like text."""
    text = str(message or "").strip()

    if text == "":
        return False

    todo_objects = [
        "\uc6b0\uc720",
        "\uc57d",
        "\uc7a5\ubcf4\uae30",
        "\uc0ac\uae30",
        "\ud560 \uc77c",
        "\ud560\uc77c",
        "\ud22c\ub450",
    ]
    todo_actions = [
        "\ucd94\uac00",
        "\ucd95\ud558",
        "\ub4f1\ub85d",
        "\ub123\uc5b4",
        "\uc0ad\uc81c",
        "\uc9c0\uc6cc",
        "\uc644\ub8cc",
    ]

    return any(token in text for token in todo_objects) and any(token in text for token in todo_actions)


def is_mail_like_failed_request(message):
    """Return whether an unresolved request is probably about mailbox lookup."""
    text = str(message or "").strip()
    lowered = text.lower()

    if text == "":
        return False

    mail_tokens = ["메일", "이메일", "매일", "gmail", "깃허브", "구글", "오픈ai", "오픈 AI"]
    mail_context_tokens = ["최근", "오늘", "안 읽", "읽지 않은", "퇴근", "택배", "github", "openai", "google"]
    lookup_tokens = ["알려", "보여", "조회", "검색", "찾아", "읽어"]

    has_mail_token = any(token in lowered for token in ["gmail", "github", "openai", "google"]) or any(token in text for token in mail_tokens)
    has_contextual_mail_stt = any(token in text for token in ["최근 일", "퇴근 매일", "택배 매일"])

    return (has_mail_token or has_contextual_mail_stt) and (
        any(token in text for token in lookup_tokens)
        or any(token in text for token in mail_context_tokens)
        or any(token in lowered for token in ["github", "openai", "google"])
    )


def is_contact_like_failed_request(message):
    """Return whether an unresolved request is probably about contacts."""
    text = str(message or "").strip()
    contact_tokens = ["연락처", "전화번호", "이메일", "메일 주소", "주소록", "생일"]
    lookup_tokens = ["알려", "보여", "조회", "검색", "찾아", "뭐", "언제"]
    mutation_tokens = ["저장", "등록", "바꿔", "변경", "수정", "삭제", "지워"]

    return any(token in text for token in contact_tokens) and any(token in text for token in lookup_tokens + mutation_tokens)


def is_calendar_like_failed_request(message):
    """Return whether an unresolved request is probably about calendar lookup or changes."""
    text = str(message or "").strip()
    calendar_tokens = ["일정", "약속", "예약", "회의", "미팅", "캘린더"]
    action_tokens = ["알려", "보여", "조회", "검색", "잡아", "등록", "추가", "바꿔", "변경", "삭제", "지워"]

    return any(token in text for token in calendar_tokens) and any(token in text for token in action_tokens)


def is_current_info_like_failed_request(message):
    """Return whether a failed request should not be answered with unsupported facts."""
    text = str(message or "").strip()
    current_tokens = ["최근", "오늘", "지금", "현재", "최신", "뉴스", "날씨", "비", "주가", "환율"]
    lookup_tokens = ["알려", "보여", "조회", "검색", "찾아", "어때", "뭐"]
    recommendation_tokens = ["먹을까", "먹지", "먹으면", "추천", "할까", "하면 좋"]

    if any(token in text for token in recommendation_tokens):
        return False

    return any(token in text for token in current_tokens) and any(token in text for token in lookup_tokens)


def parse_reminder_before_follow_up(message):
    """Return remind-before minutes from a Calendar follow-up request."""
    text = str(message or "").strip()

    if text == "":
        return None

    if "알려" not in text and "알림" not in text and "알람" not in text and "리마인더" not in text:
        return None

    if "한 시간" in text or "한시간" in text:
        return 60

    hour_match = re.search(r"(\d+)\s*시간\s*전", text)

    if hour_match:
        return int(hour_match.group(1)) * 60

    minute_match = re.search(r"(\d+)\s*분\s*전", text)

    if minute_match:
        return int(minute_match.group(1))

    return None


def calendar_query_to_input_data(query):
    """Serialize a CalendarQuery-like object to Tool input."""
    return {
        "action": getattr(query, "action", ""),
        "date": getattr(query, "date", ""),
        "time": getattr(query, "time", ""),
        "title": getattr(query, "title", ""),
        "description": getattr(query, "description", ""),
        "location": getattr(query, "location", ""),
        "participants": list(getattr(query, "participants", [])),
        "raw_text": getattr(query, "raw_text", ""),
        "event_id": getattr(query, "event_id", ""),
        "remind_before_minutes": getattr(query, "remind_before_minutes", None),
    }


def contact_query_to_input_data(query):
    """Serialize a ContactQuery-like object to Tool input."""
    return {
        "action": getattr(query, "action", ""),
        "contact_id": getattr(query, "contact_id", ""),
        "display_name": getattr(query, "display_name", ""),
        "aliases": list(getattr(query, "aliases", [])),
        "email": getattr(query, "email", ""),
        "phone": getattr(query, "phone", ""),
        "birthday": getattr(query, "birthday", ""),
        "attribute": getattr(query, "attribute", "contact"),
        "source": getattr(query, "source", "user"),
        "raw_text": getattr(query, "raw_text", ""),
    }


def todo_query_to_input_data(query):
    """Serialize a TodoQuery-like object to Tool input."""
    return {
        "action": getattr(query, "action", ""),
        "todo_id": getattr(query, "todo_id", ""),
        "title": getattr(query, "title", ""),
        "due_at": getattr(query, "due_at", ""),
        "priority": getattr(query, "priority", "normal"),
        "status": getattr(query, "status", ""),
        "date_scope": getattr(query, "date_scope", ""),
        "raw_text": getattr(query, "raw_text", ""),
    }


def is_confirmation_yes(message):
    """Return whether the text confirms a pending action."""
    text = normalize_confirmation_text(message)
    return text in ["응", "예", "네", "그래", "좋아", "등록해", "해줘", "맞아", "ㅇㅇ", "yes"]


def is_confirmation_no(message):
    """Return whether the text rejects a pending action."""
    text = normalize_confirmation_text(message)
    return text in ["아니", "취소", "하지마", "됐어", "no"]


def normalize_confirmation_text(message):
    """Normalize short confirmation text."""
    return str(message or "").strip().lower().strip(".?! ")


def format_pending_action_name(pending_action):
    """Return a readable pending action name for trace logs."""
    ability = str(pending_action.get("ability", "")).strip()
    action = str(pending_action.get("action", "")).strip()

    if ability and action:
        return f"{ability}.{action}"

    return ability or action or "unknown"


def pending_action_confirmation_question(pending_action):
    """Return a short Korean confirmation question for a pending action."""
    action = ""

    if pending_action is not None:
        action = str(pending_action.get("action", "") or "").strip()
        input_data = dict(pending_action.get("input_data", {}) or {})

        if action in {"send", "reply"}:
            recipient = str(input_data.get("recipient_name", "") or "").strip()
            if not recipient:
                addresses = tuple(input_data.get("to", ()) or ())
                recipient = redact_sensitive_text(addresses[0]) if addresses else "수신자"
            subject = str(input_data.get("subject", "") or "")
            body = str(input_data.get("body", "") or "")
            action_label = "답장" if action == "reply" else "메일"
            return f"{recipient}에게 '{subject}'라는 제목의 {action_label}을 보낼까요? 내용은 '{body}'입니다."

    if action == "update":
        return "수정할까요?"

    if action == "delete":
        return "삭제할까요?"

    if action == "create":
        return "등록할까요?"

    return "진행할까요?"


def confirmation_decision(message):
    """Return yes, no, or unknown for a pending confirmation reply."""
    text = normalize_confirmation_text(message)

    if text == "":
        return "unknown"

    if confirmation_text_matches(text, confirmation_no_aliases()):
        return "no"

    if confirmation_text_matches(text, confirmation_yes_aliases()):
        return "yes"

    return "unknown"


def rejection_decision(message):
    """Return no or unknown for compatibility with older rejection checks."""
    decision = confirmation_decision(message)
    return "no" if decision == "no" else "unknown"


def mail_reply_offer_decision(message):
    """Resolve reply-offer confirmation, including a narrow Korean STT false negative."""
    decision = confirmation_decision(message)

    if decision != "unknown":
        return decision

    compact = normalize_confirmation_text(message).replace(" ", "")
    if compact in {"약사기"}:
        return "no"

    return "unknown"


def is_confirmation_yes(message):
    """Return whether the text confirms a pending action."""
    return confirmation_decision(message) == "yes"


def is_confirmation_no(message):
    """Return whether the text rejects a pending action."""
    return confirmation_decision(message) == "no"


def confirmation_text_matches(text, aliases):
    """Return whether normalized confirmation text contains an alias."""
    compact_text = text.replace(" ", "")

    for alias in aliases:
        normalized_alias = normalize_confirmation_text(alias)
        compact_alias = normalized_alias.replace(" ", "")

        if text == normalized_alias or compact_text == compact_alias:
            return True

        if len(compact_alias) <= 1:
            continue

        if normalized_alias and normalized_alias in text:
            return True

        if compact_alias and compact_alias in compact_text:
            return True

    return False


def normalize_confirmation_text(message):
    """Normalize short confirmation text."""
    text = " ".join(str(message or "").strip().lower().strip(".?! ").split())
    return strip_latin_diacritics(text)


def strip_latin_diacritics(text):
    """Remove Latin diacritics from short STT confirmation artifacts."""
    normalized = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(char for char in normalized if not unicodedata.combining(char))
    return unicodedata.normalize("NFC", stripped)


def parse_calendar_follow_up_index(message):
    """Return zero-based event index from Korean follow-up text."""
    text = str(message or "").strip()

    if text == "":
        return -1

    if any(token in text for token in ["첫 번째", "첫번째", "1번째", "1번"]):
        return 0

    if any(token in text for token in ["두 번째", "두번째", "2번째", "2번", "다음"]):
        return 1

    return -1


def is_calendar_query_command_text(message):
    """Return whether a follow-up should be treated as a fresh calendar query."""
    text = str(message or "").strip()

    if text == "":
        return False

    if "\ub2e4\uc74c \uc8fc" in text or "\ub2e4\uc74c\uc8fc" in text:
        return "\uc77c\uc815" in text

    next_schedule_tokens = [
        "\ub2e4\uc74c \uc77c\uc815",
        "\ub2e4\uc74c\uc77c\uc815",
        "\ub2e4\uc74c \uc77c\uc815\uc744",
        "\ub2e4\uc74c \uc77c\uc815\uc740",
    ]
    command_tokens = [
        "\uc54c\ub824",
        "\ubcf4\uc5ec",
        "\uc870\ud68c",
        "\ucc3e\uc544",
        "\uac80\uc0c9",
        "\ubb50",
        "\uc788",
    ]

    return any(token in text for token in next_schedule_tokens) and any(
        token in text for token in command_tokens
    )


def is_mail_follow_up_command_text(message):
    """Keep ordinal mail reads and replies out of Calendar follow-up handling."""
    text = str(message or "").strip()

    if text == "":
        return False

    has_mail_subject = any(token in text for token in ["메일", "이메일"])
    has_mail_action = any(token in text for token in ["읽어", "본문", "내용", "답장"])
    return (has_mail_subject and has_mail_action) or "답장" in text


def is_todo_ordinal_or_mutation_text(message):
    """Return whether an ordinal/mutation follow-up should route to Todo instead of Calendar."""
    text = str(message or "").strip()

    if text == "":
        return False

    todo_subject_tokens = [
        "\ud560 \uc77c",
        "\ud560\uc77c",
        "\ud22c\ub450",
        "\uc7a5\ubcf4\uae30",
        "\uc6b0\uc720",
    ]
    todo_action_tokens = [
        "\uc644\ub8cc",
        "\ub05d\ub0c8",
        "\ub05d\ub0ac",
        "\ucc98\ub9ac",
        "\uc0ad\uc81c",
        "\uc9c0\uc6cc",
        "\ucde8\uc18c",
        "\ubcf5\uc6d0",
    ]

    if any(token in text for token in todo_action_tokens):
        return True

    return any(token in text for token in todo_subject_tokens) and parse_calendar_follow_up_index(text) >= 0


def extract_memory_date(entry):
    """Return the best date value from a memory entry."""
    event = getattr(entry, "event", {}) or {}
    event_date = str(event.get("date", ""))

    if is_iso_date(event_date):
        return event_date

    value = str(getattr(entry, "value", ""))

    if is_iso_date(value):
        return value

    return ""


def is_memory_date_elapsed_question(message):
    """Return whether a follow-up asks elapsed days from a recalled date."""
    text = str(message or "").strip()

    if text == "":
        return False

    return contains_elapsed_phrase(text) or infer_memory_date_elapsed_key(text) != ""


def is_valid_memory_date_payload(memory):
    """Return whether a memory payload contains a usable date."""
    if not isinstance(memory, dict):
        return False

    return is_iso_date(str(memory.get("date", "")))


def infer_memory_date_elapsed_key(message):
    """Infer a memory date key from direct elapsed-date questions."""
    text = str(message or "").strip()

    if text == "":
        return ""

    if contains_person_alias(text, ["아야", "아야랑", "아야와"]) and contains_event_phrase(text) and contains_elapsed_phrase(text):
        return "relationship.aya.first_meeting_date"

    return ""


def contains_person_alias(text, aliases):
    """Return whether text mentions a known person alias."""
    return any(alias in text for alias in aliases)


def contains_event_phrase(text):
    """Return whether text mentions an event relation."""
    return any(
        phrase in text
        for phrase in [
            "만난 날",
            "만난 날짜",
            "만난 지",
            "만난",
            "지난 지",
        ]
    )


def contains_elapsed_phrase(text):
    """Return whether text asks about elapsed time."""
    return any(
        phrase in text
        for phrase in [
            "며칠이나 됐어",
            "며칠 됐어",
            "며칠",
            "몇 일",
            "얼마나 됐어",
            "얼마나 돼",
            "얼마나 지났",
            "지난 지",
            "지났어",
            "됐어",
            "오늘 기준",
        ]
    )


def format_reminder_offset(minutes):
    """Return a natural Korean reminder offset label."""
    minutes = int(minutes)

    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours}시간"

    return f"{minutes}분"


def native_execution_failure_response(error, language="ko"):
    error_text = str(error or "").upper()
    language = str(language or "ko").lower()
    if "PERMISSION_DENIED" in error_text or "AUTHENTICATION" in error_text:
        return {
            "ko": "Google 연락처 사용 권한이 없어 작업을 완료하지 못했습니다. Google 인증 권한을 확인해 주세요.",
            "ja": "Google 連絡先の権限がないため、処理を完了できませんでした。Google の認証権限を確認してください。",
            "en": "I couldn't complete the task because Google Contacts permission is unavailable. Please check Google authorization.",
        }.get(language, "Google Contacts permission is unavailable.")
    return {
        "ko": "요청을 실행하지 못했습니다. 실행 기록에서 실패 원인을 확인해 주세요.",
        "ja": "リクエストを実行できませんでした。実行履歴で原因を確認してください。",
        "en": "I couldn't complete the request. Please check the execution history for details.",
    }.get(language, "I couldn't complete the request.")


def empty_response_fallback(language="ko"):
    return {
        "ko": "응답을 생성하지 못했습니다. 실행 기록을 확인해 주세요.",
        "ja": "応答を生成できませんでした。実行履歴を確認してください。",
        "en": "I couldn't generate a response. Please check the execution history.",
    }.get(str(language or "ko").lower(), "I couldn't generate a response.")


DEBUG_SEPARATOR = "\u2501" * 18
