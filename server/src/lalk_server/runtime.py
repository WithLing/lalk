"""Single-session Lalk runtime."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

import bumblehive

from lalk import (
    ConversationInactivityPolicy,
    InactivityAction,
    RealtimeSession,
    VoiceSession,
)
from lalk.agent import BumblehiveAgent
from lalk.asr import QwenAudioASR, VolcengineASR
from lalk.audio import LocalAudio
from lalk.audio.filters import RNNoiseFilter
from lalk.observability import (
    ErrorEvent,
    MetricsEvent,
    PlaybackEvent,
    SessionEvent,
    SessionState,
    ToolCallFinishedEvent,
    TranscriptEvent,
    VoiceEvent,
    VoiceObserver,
)
from lalk.observability.events import BackgroundTaskEvent, RealtimeResponseEvent
from lalk.realtime import (
    BackgroundMessage,
    HistoryMessage,
    OpenAIRealtime,
    QwenRealtime,
)
from lalk.tts import TTS, QwenAudioTTS, VolcengineTTS
from lalk.turn_detection import SmartTurnV3
from lalk.vad import AdaptiveInputLevelGate, SileroVAD

from .config import AppConfig, load_config, save_config
from .history import ConversationHistory, load_history, save_history
from .proactive import (
    ProactiveNotFoundError,
    ProactiveService,
    ProactiveStateError,
    register_proactive_tools,
)
from .protocol import RuntimeView
from .realtime_prompts import build_realtime_instructions, build_router_instructions
from .subagents import SubagentSessions

SessionBuilder = Callable[
    [AppConfig, VoiceObserver, bumblehive.MessageHistory, ProactiveService],
    VoiceSession,
]


class CommandError(Exception):
    """Expected command rejection returned to the desktop client."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def build_tts(config: AppConfig) -> TTS:
    """Construct the selected speech synthesis provider."""
    assert config.tts is not None
    if config.tts.provider == "qwen_audio":
        settings = config.tts.settings
        return QwenAudioTTS(
            api_key=settings.api_key,
            workspace_id=settings.workspace_id or None,
            voice=settings.voice,
            sample_rate=settings.sample_rate,
        )
    settings = config.tts.settings
    return VolcengineTTS(
        api_key=settings.api_key,
        voice=settings.voice,
        resource_id=settings.resource_id,
        sample_rate=settings.sample_rate,
    )


def build_session(
    config: AppConfig,
    observer: VoiceObserver,
    history: bumblehive.MessageHistory,
    proactive: ProactiveService,
    *,
    subagents: SubagentSessions | None = None,
) -> VoiceSession:
    """Construct the concrete Lalk session described by the config."""

    assert config.asr is not None
    tts = build_tts(config)
    audio_config = config.audio
    vad_config = config.vad
    turn_detection_config = config.turn_detection
    interruption_config = config.interruption
    if config.asr.provider == "volcengine":
        asr = VolcengineASR(
            api_key=config.asr.settings.api_key,
            resource_id=config.asr.settings.resource_id,
        )
    else:
        asr = QwenAudioASR(
            api_key=config.asr.settings.api_key,
            workspace_id=config.asr.settings.workspace_id,
        )
    inactivity_config = config.inactivity_policy
    multi = config.pipeline_execution == "multi"
    agent_config = bumblehive.BumblehiveConfig.from_mapping(
        config.pipeline_router if multi else config.bumblehive
    )
    collaboration_tools = ()
    if multi:
        assert subagents is not None
        collaboration_tools = subagents.tools(
            history.conversation_id, include_read_tools=False
        )
        allowed = bumblehive.BumblehiveConfig.from_mapping(
            config.bumblehive
        ).agent.tool_names
        read_tools = tuple(
            name
            for name in ("read_file", "list_dir", "find_files", "grep")
            if allowed is None or name in allowed
        )
        agent_config = replace(
            agent_config,
            agent=replace(
                agent_config.agent,
                instructions=build_router_instructions(
                    agent_config.agent.instructions or ""
                ),
                tool_names=(*read_tools, *(t.name for t in collaboration_tools)),
            ),
        )
    if agent_config.agent.tool_names is not None:
        agent_config = replace(
            agent_config,
            agent=replace(
                agent_config.agent,
                tool_names=tuple(
                    dict.fromkeys(
                        (
                            *agent_config.agent.tool_names,
                            "schedule_proactive",
                            "cancel_proactive",
                            "end_voice_session",
                        )
                    )
                ),
            ),
        )
    agent = BumblehiveAgent(agent_config)
    register_proactive_tools(agent, proactive)
    for tool in collaboration_tools:
        agent.tools.tool(
            name=tool.name,
            description=tool.description,
            parameters=tool.parameters,
            parallel_safe=True,
        )(tool.handler)

    async def deliver_background() -> None:
        assert subagents is not None
        await subagents.flush(history.conversation_id)

    session = VoiceSession(
        on_context_ready=deliver_background if subagents is not None else None,
        audio=LocalAudio(
            input_device=audio_config.input_device,
            output_device=audio_config.output_device,
            input_sample_rate=16_000,
            output_sample_rate=tts.output_format.sample_rate,
            block_ms=audio_config.block_ms,
            capture_buffer_ms=audio_config.capture_buffer_ms,
            latency=audio_config.latency,
            echo_cancellation=audio_config.echo_cancellation,
            input_filter=RNNoiseFilter() if audio_config.noise_suppression else None,
        ),
        vad=SileroVAD(
            threshold=vad_config.threshold,
            min_input_level=(
                0.0 if vad_config.adaptive_input_level else vad_config.min_input_level
            ),
            speech_start_ms=vad_config.speech_start_ms,
            speech_end_ms=vad_config.speech_end_ms,
        ),
        turn_analyzer=SmartTurnV3(),
        incomplete_turn_timeout_seconds=(
            turn_detection_config.incomplete_timeout_ms / 1_000
        ),
        backchannel_filter_enabled=(interruption_config.backchannel_filter_enabled),
        backchannel_phrases=interruption_config.backchannel_phrases,
        asr=asr,
        agent=agent,
        tts=tts,
        history=history,
        observers=[observer],
        opening_enabled=config.opening_enabled,
        send_audio_to_llm=config.send_audio_to_llm,
        input_level_gate=(
            AdaptiveInputLevelGate(minimum_level=vad_config.min_input_level)
            if vad_config.adaptive_input_level
            else None
        ),
        inactivity_policy=(
            ConversationInactivityPolicy(
                timeout_seconds=inactivity_config.timeout_seconds,
                max_followups=inactivity_config.max_followups,
                on_exhausted=InactivityAction(inactivity_config.on_exhausted),
            )
            if inactivity_config is not None
            else None
        ),
    )
    register_session_tools(agent, session)
    return session


def register_session_tools(
    agent: BumblehiveAgent,
    session: VoiceSession,
) -> None:
    """Register the voice-session control available to the agent."""

    @agent.tools.tool(
        name="end_voice_session",
        description=(
            "End the current voice session. You must call this tool when either "
            "(1) the user explicitly asks to stop speaking, disable voice, or end "
            "the session; or (2) the agent instructions define a session goal and "
            "completion criteria that have been confirmed, and all necessary "
            "confirmation, summary, or next-step guidance is complete. "
            "Do not call it when intent is unclear, the goal is only partially "
            "complete, necessary information or questions remain unresolved, or "
            "the user merely interrupts an answer to continue the conversation. "
            "This is a terminal tool: call it directly without any spoken preamble, "
            "acknowledgement, or farewell. After success, give exactly one short, "
            "natural closing sentence. Do not ask more questions, repeat farewells, "
            "or introduce new topics. Voice closes after this reply finishes "
            "playing; the desktop application and background reminders remain active."
        ),
    )
    async def end_voice_session() -> dict[str, bool]:
        session.request_stop_after_turn()
        return {"ending": True}


def _with_default_workspace(config: AppConfig, workspace: Path) -> AppConfig:
    bumblehive_config = dict(config.bumblehive)
    runtime_config = dict(bumblehive_config.get("runtime") or {})
    if not runtime_config.get("workspace"):
        runtime_config["workspace"] = str(workspace)
    bumblehive_config["runtime"] = runtime_config
    updates = {"bumblehive": bumblehive_config}
    if config.pipeline_router is not None:
        # Router and Worker must interpret relative paths in the same workspace.
        router = dict(config.pipeline_router)
        router["runtime"] = {
            **(router.get("runtime") or {}),
            "workspace": runtime_config["workspace"],
        }
        updates["pipeline_router"] = router
    return config.model_copy(update=updates)


class RuntimeController:
    """Own one local VoiceSession, configuration, and conversation history."""

    def __init__(
        self,
        config_path: Path,
        *,
        session_builder: SessionBuilder = build_session,
    ) -> None:
        self._config_path = config_path
        self._history_path = config_path.parent / "history.json"
        self._default_workspace = config_path.parent / "workspace"
        self._session_builder = session_builder
        self._lock = asyncio.Lock()
        self._session: VoiceSession | RealtimeSession | None = None
        self._session_task: asyncio.Task[None] | None = None
        self._config: AppConfig | None = None
        self._config_error: str | None = None

        try:
            self._config = load_config(config_path)
        except (OSError, ValueError, TypeError) as error:
            self._config_error = str(error)

        stored_history = load_history(self._history_path)
        if stored_history is None:
            self._message_history = bumblehive.MessageHistory()
            turns = None
        else:
            self._message_history = bumblehive.MessageHistory(
                stored_history.messages,
                conversation_id=stored_history.conversation_id,
            )
            turns = stored_history.turns

        self._realtime_messages = (
            stored_history.realtime_messages if stored_history else []
        )
        self._history_lock = asyncio.Lock()
        self._realtime_response_text: dict[str, str] = {}
        self._realtime_turn_messages: dict[int, dict[str, str]] = {}
        state = "idle" if self._config is not None else "unconfigured"
        self.view = RuntimeView(state, turns=turns)
        self.proactive = ProactiveService(
            config_path.parent / "proactive.json",
            self.view.set_proactive_offer,
        )
        self._session_ready = asyncio.Event()
        self.subagents = SubagentSessions(
            config_path.parent / "workers",
            self.view.worker_event,
            self._deliver_report,
        )
        self.view.workers = self.subagents.snapshot(
            self._message_history.conversation_id
        )

    @property
    def conversation_id(self) -> str:
        return self._message_history.conversation_id

    async def start_background(self) -> None:
        """Start services that must outlive individual voice sessions."""

        await self.subagents.compact_legacy_storage()
        await self.proactive.start()

    async def close(self) -> None:
        """Stop background services and the active voice session."""

        await self.proactive.close()
        await self.stop()
        await self.subagents.close()

    def config_response(self) -> dict[str, object]:
        return {
            "config": (
                self._config.model_dump(mode="json")
                if self._config is not None
                else None
            ),
            "error": self._config_error,
        }

    async def update_config(self, incoming: AppConfig) -> dict[str, object]:
        async with self._lock:
            if self._session_task is not None or self.subagents.busy:
                raise CommandError(
                    "session_active",
                    "Configuration cannot change while voice or workers are active",
                )
            await save_config(self._config_path, incoming)
            self._config = incoming
            self._config_error = None
            self.view.set_runtime_state("idle")
            return self.config_response()

    async def start(self) -> str:
        return await self._start_session()

    async def _start_session(self, *, skip_opening: bool = False) -> str:
        async with self._lock:
            if self._session_task is not None:
                raise CommandError("session_active", "A session is already active")
            if self._config is None:
                raise CommandError("config_missing", "Server configuration is missing")

            try:
                session_config = _with_default_workspace(
                    self._config,
                    self._default_workspace,
                )
                if skip_opening:
                    session_config = session_config.model_copy(
                        update={"opening_enabled": False}
                    )
                self.view.realtime_mode = session_config.mode == "realtime"
                if session_config.mode == "realtime":
                    await self.subagents.configure(session_config.bumblehive)
                    session = self._build_realtime(session_config)
                elif session_config.pipeline_execution == "multi":
                    await self.subagents.configure(session_config.bumblehive)
                    session = build_session(
                        session_config,
                        self,
                        self._message_history,
                        self.proactive,
                        subagents=self.subagents,
                    )
                else:
                    session = self._session_builder(
                        session_config,
                        self,
                        self._message_history,
                        self.proactive,
                    )
            except Exception as error:
                self.view.set_runtime_state(
                    "failed",
                    error={"type": type(error).__name__, "message": str(error)},
                )
                raise

            self._session = session
            self._session_ready.clear()
            self.view.set_runtime_state("starting")
            self._session_task = asyncio.create_task(
                self._run_session(session),
                name="lalk-server-session",
            )
            return session.session_id

    async def stop(self) -> bool:
        async with self._lock:
            session = self._session
            task = self._session_task
            if session is None or task is None:
                return False
            self.view.set_runtime_state("stopping")

        try:
            await session.stop()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            try:
                await self._save_history()
            finally:
                async with self._lock:
                    if self._session is session:
                        self._session = None
                        self._session_task = None
                        self._session_ready.clear()
                        if self.view.runtime_state != "failed":
                            self.view.set_runtime_state("idle")
        return True

    async def on_event(self, event: VoiceEvent) -> None:
        """Update the desktop projection and persist completed turn state."""

        late_turn = self.view.pending_realtime_transcript
        self.view.on_event(event)
        if self._config and self._config.mode == "realtime":
            if isinstance(event, SessionEvent) and event.state is SessionState.STARTING:
                self._realtime_response_text.clear()
                self._realtime_turn_messages.clear()
            elif isinstance(event, TranscriptEvent) and event.is_final:
                message = {"role": "user", "content": event.text}
                answer = self._realtime_turn_messages.get(late_turn)
                if answer is not None:
                    self._realtime_messages.insert(
                        next(
                            i
                            for i, m in enumerate(self._realtime_messages)
                            if m is answer
                        ),
                        message,
                    )
                else:
                    self._realtime_messages.append(message)
            elif isinstance(event, ToolCallFinishedEvent):
                # Live delivery uses the native function result. Preserve a textual
                # execution record here for a fresh connection's history.
                self._realtime_messages.append(
                    {
                        "role": "user",
                        "content": "[Background task data]\n"
                        + json.dumps(
                            {
                                "kind": "tool_execution",
                                "call_id": event.call_id,
                                "name": event.name,
                                "succeeded": event.succeeded,
                                "result": event.result,
                            },
                            ensure_ascii=False,
                        ),
                    }
                )
            elif isinstance(event, RealtimeResponseEvent) and event.kind == "text":
                previous = self._realtime_response_text.get(event.response_id, "")
                self._realtime_response_text[event.response_id] = previous + event.text
            elif isinstance(event, RealtimeResponseEvent) and event.kind == "done":
                text = self._realtime_response_text.pop(event.response_id, "")
                if text:
                    message = {"role": "assistant", "content": text}
                    self._realtime_messages.append(message)
                    self._realtime_turn_messages[self.view.realtime_turn_id] = message
        if isinstance(event, SessionEvent) and event.state is SessionState.READY:
            self._session_ready.set()
            await self.subagents.flush(self._message_history.conversation_id)
        if (
            isinstance(
                event,
                (
                    SessionEvent,
                    RealtimeResponseEvent,
                    BackgroundTaskEvent,
                    ToolCallFinishedEvent,
                    TranscriptEvent,
                    PlaybackEvent,
                ),
            )
            and self._config
            and self._config.mode == "realtime"
            and not (isinstance(event, RealtimeResponseEvent) and event.kind != "done")
            and not (
                isinstance(event, PlaybackEvent) and event.state.value == "progress"
            )
        ):
            await self._save_history()
        if isinstance(event, MetricsEvent) or (
            isinstance(event, ErrorEvent) and event.turn_id is not None
        ):
            await self._save_history()

    async def new_conversation(self) -> str:
        """End voice activity and replace the current conversation."""

        await self.stop()
        await self.subagents.delete_conversation(self._message_history.conversation_id)
        async with self._lock:
            self._realtime_messages = []
            self.view.workers = []
            self._message_history = bumblehive.MessageHistory()
            self.view.new_conversation()
            await self._save_history()
            return self._message_history.conversation_id

    async def interrupt(self) -> bool:
        session = self._running_session()
        if isinstance(session, RealtimeSession):
            await session.interrupt()
            return True
        return session.interrupt()

    async def submit_text(self, text: str) -> None:
        session = self._running_session()
        try:
            if isinstance(session, RealtimeSession):
                if not text.strip():
                    raise ValueError("Text must not be blank")
                await session.submit_text(text)
                self.view.realtime_input(text, "text")
                self._realtime_messages.append({"role": "user", "content": text})
                await self._save_history()
            else:
                session.submit_text(text)
        except asyncio.QueueFull as error:
            raise CommandError(
                "input_busy",
                "Another input is already queued",
            ) from error
        except ValueError as error:
            raise CommandError("invalid_text", str(error)) from error
        except RuntimeError as error:
            raise CommandError("session_not_ready", str(error)) from error

    async def answer_proactive(self, request_id: str) -> str:
        """Accept an offer and start its hidden agent-initiated turn."""

        if self._config and self._config.mode == "realtime":
            raise CommandError("unsupported_mode", "主动来电暂仅支持管道模式")
        try:
            request = await self.proactive.get_offered(request_id)
        except (ProactiveNotFoundError, ProactiveStateError) as error:
            raise CommandError("proactive_stale", str(error)) from error

        task = self._session_task
        if task is None:
            await self._start_session(skip_opening=True)
            task = self._session_task
        if task is None:
            raise CommandError("session_not_running", "No session is running")

        if self.view.runtime_state == "starting":
            await self._wait_until_ready(task)
        if self.view.runtime_state != "running" or self.view.stage != "listening":
            raise CommandError(
                "session_busy",
                "Wait for the current voice turn to finish before answering",
            )

        session = self._running_session()
        try:
            assert not isinstance(session, RealtimeSession)
            session.submit_proactive(request.instruction)
        except asyncio.QueueFull as error:
            raise CommandError(
                "session_busy",
                "Another input is already queued",
            ) from error
        except RuntimeError as error:
            code = (
                "session_busy"
                if str(error) == "VoiceSession is busy"
                else "session_not_ready"
            )
            raise CommandError(code, str(error)) from error
        await self.proactive.remove(request.id)
        return session.session_id

    async def dismiss_proactive(self, request_id: str) -> None:
        """Dismiss the currently offered request."""

        try:
            await self.proactive.get_offered(request_id)
            await self.proactive.remove(request_id)
        except (ProactiveNotFoundError, ProactiveStateError) as error:
            raise CommandError("proactive_stale", str(error)) from error

    async def snooze_proactive(self, request_id: str, minutes: int) -> None:
        """Delay the currently offered request by a small user-selected interval."""

        try:
            await self.proactive.snooze(
                request_id,
                datetime.now(UTC) + timedelta(minutes=minutes),
            )
        except (ProactiveNotFoundError, ProactiveStateError) as error:
            raise CommandError("proactive_stale", str(error)) from error

    async def _run_session(self, session: VoiceSession | RealtimeSession) -> None:
        try:
            await session.run()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self.view.runtime_state != "failed":
                self.view.set_runtime_state(
                    "failed",
                    error={"type": type(error).__name__, "message": str(error)},
                )
        finally:
            await self._save_history()
            async with self._lock:
                if self._session is session:
                    self._session = None
                    self._session_task = None
                    self._session_ready.clear()
                    if self.view.runtime_state != "failed":
                        self.view.set_runtime_state("idle")

    def _running_session(self) -> VoiceSession | RealtimeSession:
        session = self._session
        if session is None or self._session_task is None:
            raise CommandError("session_not_running", "No session is running")
        return session

    async def _wait_until_ready(self, session_task: asyncio.Task[None]) -> None:
        ready = asyncio.create_task(
            self._session_ready.wait(),
            name="lalk-wait-session-ready",
        )
        done, _ = await asyncio.wait(
            {ready, session_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if ready in done:
            return
        ready.cancel()
        await asyncio.gather(ready, return_exceptions=True)
        await asyncio.gather(session_task, return_exceptions=True)
        raise CommandError("session_start_failed", "The voice session did not start")

    async def _save_history(self) -> None:
        async with self._history_lock:
            await save_history(
                self._history_path,
                ConversationHistory(
                    conversation_id=self._message_history.conversation_id,
                    messages=self._message_history.get_history(),
                    turns=self.view.persisted_turns(),
                    realtime_messages=list(self._realtime_messages),
                ),
            )

    async def _deliver_report(self, parent_id: str, message: BackgroundMessage) -> bool:
        session = self._session
        if parent_id != self._message_history.conversation_id:
            return False
        child = self.subagents.children.get(message.task_id)
        if self.view.add_worker_report(message, child.title if child else "后台任务"):
            await self._save_history()
        content = "[Background task data]\n" + json.dumps(
            {
                "task_id": message.task_id,
                "kind": message.kind,
                "content": message.content,
            },
            ensure_ascii=False,
        )
        if isinstance(session, RealtimeSession):
            try:
                await session.post_background(message)
            except RuntimeError:
                return False
            self._realtime_messages.append({"role": "user", "content": content})
        elif (
            isinstance(session, VoiceSession)
            and self._config is not None
            and self._config.pipeline_execution == "multi"
        ):
            if not await session.post_background(
                content, request_reply=message.request_reply
            ):
                return False
        else:
            return False
        await self._save_history()
        return True

    def _build_realtime(self, config: AppConfig) -> RealtimeSession:
        settings = config.realtime
        assert settings is not None
        parent_id = self._message_history.conversation_id
        # Runtime facts are context data, never part of the base instructions.
        context = HistoryMessage(
            "user",
            "[Background task data]\n"
            + json.dumps(
                {
                    "kind": "session_context",
                    "workspace": config.bumblehive.get("runtime", {}).get(
                        "workspace", ""
                    ),
                    "worker_tools": config.bumblehive.get("agent", {}).get(
                        "tool_names"
                    ),
                },
                ensure_ascii=False,
            ),
        )
        common = {
            "api_key": settings.api_key,
            "model": settings.model,
            "instructions": build_realtime_instructions(settings.instructions),
            "proxy": settings.proxy,
        }
        if settings.url:
            common["url"] = settings.url
        if settings.voice:
            common["voice"] = settings.voice
        model = (
            QwenRealtime(
                **common,
                speech_rate=settings.speech_rate,
                enable_speech_emotion=settings.enable_speech_emotion,
                output_language=settings.output_language,
            )
            if settings.provider == "qwen"
            else OpenAIRealtime(
                **common, input_transcription={"model": settings.transcription_model}
            )
        )
        audio = config.audio

        return RealtimeSession(
            audio=LocalAudio(
                input_device=audio.input_device,
                output_device=audio.output_device,
                input_sample_rate=16_000,
                output_sample_rate=48_000,
                block_ms=audio.block_ms,
                capture_buffer_ms=audio.capture_buffer_ms,
                latency=audio.latency,
                echo_cancellation=audio.echo_cancellation,
                input_filter=RNNoiseFilter() if audio.noise_suppression else None,
            ),
            model=model,
            tools=self.subagents.tools(parent_id),
            history=[
                HistoryMessage(
                    cast(Literal["user", "assistant", "system"], m["role"]),
                    m["content"],
                )
                for m in self._realtime_messages
            ]
            + [context],
            observers=[self],
        )
