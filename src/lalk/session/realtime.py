"""Realtime audio, ordinary tools and independent background task delivery."""

import asyncio
import json
import time
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import numpy as np
import soxr
from jsonschema import Draft202012Validator

from ..agent.subagent import ROUTER_INSTRUCTIONS, SubAgentTool
from ..audio import AudioChunk, AudioFormat, AudioIO
from ..observability import (
    Component,
    ErrorEvent,
    PlaybackEvent,
    PlaybackState,
    SessionEvent,
    SessionState,
    SpeechEvent,
    SpeechState,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
    TranscriptEvent,
    VoiceObserver,
)
from ..observability._dispatcher import _EventDispatcher
from ..observability.events import BackgroundTaskEvent, RealtimeResponseEvent
from ..realtime import BackgroundMessage, RealtimeEvent, RealtimeModel, Tool


class _Resampler:
    def __init__(self, source: AudioFormat, target: AudioFormat) -> None:
        if source.channels != target.channels:
            raise ValueError("Realtime audio requires matching channel counts")
        self.target = target
        self.source = source
        self.stream = (
            None
            if source == target
            else soxr.ResampleStream(
                source.sample_rate,
                target.sample_rate,
                source.channels,
                dtype="int16",
            )
        )

    def convert(self, data: bytes, *, last: bool = False) -> AudioChunk:
        if self.stream is not None:
            pcm = np.frombuffer(data, dtype="<i2").reshape(-1, self.source.channels)
            data = self.stream.resample_chunk(pcm, last=last).astype("<i2").tobytes()
        return AudioChunk(data, self.target)


@dataclass
class _Write:
    kind: str
    value: Any = None
    reply: bool = False
    call_id: str = ""


class RealtimeSession:
    """A single-use realtime conversation. The caller owns worker runtimes.

    Ordinary tools accept keyword arguments and must be async. User barge-in
    cancels speech, not tool execution. Observers use the existing VoiceObserver.
    """

    def __init__(
        self,
        *,
        audio: AudioIO,
        model: RealtimeModel,
        tools: Iterable[Tool | SubAgentTool] = (),
        observers: Iterable[VoiceObserver] = (),
    ) -> None:
        _Resampler(audio.input_format, model.input_format)
        _Resampler(model.output_format, audio.output_format)
        self._audio, self._model = audio, model
        self._session_id = uuid4().hex
        self._observers = _EventDispatcher(observers)
        self._subagents: list[SubAgentTool] = []
        self._tools: dict[str, Tool] = {}
        for component in tools:
            if isinstance(component, SubAgentTool):
                self._subagents.append(component)
                expanded = component.tools()
            else:
                expanded = (component,)
            for tool in expanded:
                if tool.name in self._tools:
                    raise ValueError(f"Duplicate tool name: {tool.name}")
                Draft202012Validator.check_schema(tool.parameters)
                self._tools[tool.name] = tool
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._outbox: asyncio.Queue[_Write] = asyncio.Queue()
        self._play_queue: asyncio.Queue[tuple[int, str, AudioChunk | None]] = (
            asyncio.Queue()
        )
        self._tasks: set[asyncio.Task[Any]] = set()
        self._play_task: asyncio.Task[Any] | None = None
        self._run_task: asyncio.Task[Any] | None = None
        self._stopped = asyncio.Event()
        self._ready = False
        self._used = False
        self._closing = False
        self._speaking = False
        self._awaiting_user = False
        self._active = ""
        self._requested = ""
        self._request_sent = False
        self._cancel_requested = False
        self._playing = ""
        self._playing_ids: set[str] = set()
        self._epoch = 0
        self._resetting = False
        self._suppressed: set[str] = set()
        self._seen_calls: set[str] = set()
        # Only background reports retain their wake intent across interruption.
        self._pending: dict[int, bool] = {}
        self._consumed = 0
        self._coverage: dict[str, int] = {}
        self._successful: set[str] = set()
        self._retired = 0
        self._writes_pending = 0
        self._turns: dict[str, int] = {}
        self._turn_id = 0
        self._play_start_frames: dict[str, int] = {}

    @property
    def session_id(self) -> str:
        return self._session_id

    def _spawn(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        fatal: bool = True,
    ) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def finished(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            if (
                not done.cancelled()
                and (error := done.exception()) is not None
                and fatal
            ):
                self._queue.put_nowait(("failure", error))

        task.add_done_callback(finished)
        return task

    async def run(self) -> None:
        if self._used:
            raise RuntimeError("RealtimeSession instances are single-use")
        self._used = True
        self._run_task = asyncio.current_task()
        self._observers.start()
        self._observers.emit(
            SessionEvent(session_id=self.session_id, state=SessionState.STARTING)
        )
        try:
            for component in self._subagents:
                component.bind(
                    lambda message: self._queue.put_nowait(("background", message))
                )
            await self._model.start(
                tools=tuple(self._tools.values()),
                instructions=ROUTER_INSTRUCTIONS if self._subagents else "",
            )
            await self._audio.start()
            self._ready = True
            self._spawn(self._receive())
            self._spawn(self._capture())
            self._spawn(self._send())
            self._play_task = self._spawn(self._play())
            self._observers.emit(
                SessionEvent(session_id=self.session_id, state=SessionState.READY)
            )
            while True:
                kind, value = await self._queue.get()
                if kind == "stop":
                    break
                self._handle(kind, value)
                if self._queue.empty():
                    self._reply_when_idle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error("run", exc, fatal=True)
            raise
        finally:
            self._ready = False
            self._closing = True
            self._observers.emit(
                SessionEvent(session_id=self.session_id, state=SessionState.STOPPING)
            )
            tasks = tuple(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Always attempt every close, including after partial startup.
            results = await asyncio.gather(
                *(component.close() for component in self._subagents),
                self._audio.close(),
                self._model.close(),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    self._error("close", result, fatal=False)
            self._observers.emit(
                SessionEvent(session_id=self.session_id, state=SessionState.STOPPED)
            )
            await self._observers.close()
            self._stopped.set()

    async def stop(self) -> None:
        if self._run_task is None:
            return
        if not self._closing:
            if not self._ready:
                self._run_task.cancel()
            else:
                self._queue.put_nowait(("stop", None))
        await self._stopped.wait()

    async def submit_text(self, text: str) -> None:
        if not self._ready or self._closing:
            raise RuntimeError("Session is not ready")
        if text.strip():
            self._queue.put_nowait(("text", text))

    async def interrupt(self) -> None:
        if self._ready and not self._closing:
            self._queue.put_nowait(("interrupt", None))

    async def _receive(self) -> None:
        async for event in self._model.events():
            self._queue.put_nowait(("model", event))
        if not self._closing:
            raise ConnectionError("Realtime event stream ended")

    async def _capture(self) -> None:
        resampler = _Resampler(self._audio.input_format, self._model.input_format)
        async for chunk in self._audio.capture():
            if chunk.format != self._audio.input_format:
                raise ValueError("Capture format changed during the session")
            converted = resampler.convert(chunk.data)
            # 20 ms packets keep control messages from waiting behind long chunks.
            size = (
                self._model.input_format.sample_rate
                // 50
                * self._model.input_format.frame_bytes
            )
            for offset in range(0, len(converted.data), size):
                await self._model.send_audio(
                    AudioChunk(
                        converted.data[offset : offset + size],
                        converted.format,
                    )
                )
        if not self._closing:
            raise RuntimeError("Audio capture ended unexpectedly")

    def _write(self, command: _Write) -> None:
        if command.kind not in ("response", "interrupt"):
            self._writes_pending += 1
        self._outbox.put_nowait(command)

    async def _send(self) -> None:
        while True:
            command = await self._outbox.get()
            if command.kind == "response":
                # Gates may have changed while an earlier write was in flight.
                if (
                    command.value != self._requested
                    or self._speaking
                    or self._awaiting_user
                    or self._active
                    or self._playing_ids
                    or self._resetting
                ):
                    if command.value == self._requested:
                        self._requested = ""
                    self._queue.put_nowait(("tick", None))
                    continue
                self._request_sent = True
                await self._model.request_response(request_id=command.value)
            elif command.kind == "interrupt":
                rid, played_ms, cancel = command.value
                await self._model.interrupt(
                    response_id=rid,
                    played_ms=played_ms,
                    cancel_response=cancel and self._active == rid,
                )
            else:
                if command.kind == "text":
                    seq = await self._model.append_text(command.value)
                elif command.kind == "tool":
                    seq = await self._model.send_tool_result(
                        command.call_id, command.value
                    )
                else:
                    seq = await self._model.append_background_message(command.value)
                self._queue.put_nowait(
                    ("delivered", (seq, command.reply, command.kind == "background"))
                )

    def _reply_when_idle(self) -> None:
        if (
            not self._pending
            or self._writes_pending
            or self._speaking
            or self._awaiting_user
            or self._active
            or self._requested
            or self._playing_ids
            or self._resetting
        ):
            return
        self._requested = uuid4().hex  # Reserve before queueing/sending.
        self._request_sent = False
        self._write(_Write("response", self._requested))

    def _handle(self, kind: str, value: Any) -> None:
        if kind == "failure":
            raise value
        if kind == "model":
            self._model_event(value)
        elif kind == "text":
            self._awaiting_user = False
            self._interrupt_output(cancel_model=True)
            self._write(_Write("text", value, True))
        elif kind == "interrupt":
            self._interrupt_output(cancel_model=True)
        elif kind == "background":
            message: BackgroundMessage = value
            self._observers.emit(
                BackgroundTaskEvent(
                    session_id=self.session_id,
                    task_id=message.task_id,
                    run_id=message.run_id,
                    kind=message.kind,
                    content=message.content,
                    request_reply=message.request_reply,
                )
            )
            if message.kind in ("message", "completed", "failed"):
                self._write(_Write("background", message, message.request_reply))
        elif kind == "delivered":
            seq, reply, retain = value
            self._writes_pending -= 1
            if reply and seq > self._retired and (retain or seq > self._consumed):
                self._pending[seq] = retain
        elif kind == "tool_result":
            call_id, result = value
            self._write(_Write("tool", result, True, call_id))
        elif kind == "playback_done":
            epoch, rid = value
            if epoch != self._epoch or rid in self._suppressed:
                return
            self._playing_ids.discard(rid)
            self._play_start_frames.pop(rid, None)
            if self._playing == rid:
                self._playing = ""
            if rid in self._successful:
                self._retired = max(self._retired, self._coverage.pop(rid, 0))
                self._pending = {
                    seq: retain
                    for seq, retain in self._pending.items()
                    if seq > self._retired
                }
                self._successful.discard(rid)
            self._observers.emit(
                PlaybackEvent(
                    session_id=self.session_id,
                    turn_id=self._turns.get(rid, 0),
                    state=PlaybackState.FINISHED,
                )
            )
        elif kind == "playback_reset":
            self._resetting = False
            self._play_task = self._spawn(self._play())

    def _model_event(self, event: RealtimeEvent) -> None:
        kind, rid = event.kind, event.response_id
        if kind == "speech_started":
            self._speaking = self._awaiting_user = True
            # The provider owns VAD cancellation; do not cancel its next turn.
            self._interrupt_output(cancel_model=False)
            self._observers.emit(
                SpeechEvent(session_id=self.session_id, state=SpeechState.STARTED)
            )
        elif kind == "speech_stopped":
            self._speaking = False
            if event.status == "turn_invalid":
                self._awaiting_user = False
            self._observers.emit(
                SpeechEvent(session_id=self.session_id, state=SpeechState.STOPPED)
            )
        elif kind == "response_started":
            self._active = rid
            self._requested = ""
            self._request_sent = False
            self._turn_id += 1
            self._turns[rid] = self._turn_id
            self._coverage[rid] = event.context_seq
            self._consumed = max(self._consumed, event.context_seq)
            self._pending = {
                seq: retain
                for seq, retain in self._pending.items()
                if retain or seq > self._consumed
            }
            if self._speaking or self._cancel_requested:
                self._suppressed.add(rid)
                if self._cancel_requested:
                    self._write(_Write("interrupt", (rid, 0, True)))
                self._cancel_requested = False
            else:
                self._awaiting_user = False
            self._observers.emit(
                RealtimeResponseEvent(
                    session_id=self.session_id, response_id=rid, kind="started"
                )
            )
        elif kind == "response_done":
            if rid != self._active:
                return
            self._active = ""
            if rid not in self._suppressed:
                if event.status == "completed":
                    self._successful.add(rid)
                self._playing_ids.add(rid)
                self._play_queue.put_nowait((self._epoch, rid, None))
                # Even a text-only turn has a drain boundary.
                if not self._playing:
                    self._playing = rid
            else:
                self._coverage.pop(rid, None)
            if event.status == "failed":
                # No automatic retry loop on a failing generation.
                raise RuntimeError(f"Realtime response failed: {event.error}")
            self._observers.emit(
                RealtimeResponseEvent(
                    session_id=self.session_id,
                    response_id=rid,
                    kind="done",
                    status=event.status,
                )
            )
        elif kind == "audio":
            if (
                event.audio is not None
                and rid == self._active
                and not self._speaking
                and rid not in self._suppressed
            ):
                if not self._playing:
                    self._playing = rid
                    self._observers.emit(
                        PlaybackEvent(
                            session_id=self.session_id,
                            turn_id=self._turns.get(rid, 0),
                            state=PlaybackState.STARTED,
                        )
                    )
                self._playing_ids.add(rid)
                self._play_queue.put_nowait((self._epoch, rid, event.audio))
        elif kind == "tool_call":
            if event.call_id not in self._seen_calls:
                self._seen_calls.add(event.call_id)
                self._spawn(self._tool(event))
        elif kind == "transcript":
            self._observers.emit(
                TranscriptEvent(
                    session_id=self.session_id, text=event.text, is_final=True
                )
            )
        elif kind == "text":
            if rid in self._suppressed:
                return
            self._observers.emit(
                RealtimeResponseEvent(
                    session_id=self.session_id,
                    response_id=rid,
                    kind="text",
                    text=event.text,
                )
            )
        elif kind == "response_rejected":
            if event.request_id and event.request_id != self._requested:
                return
            self._requested = ""
            self._request_sent = False
            self._cancel_requested = False
            if event.fatal:
                raise RuntimeError(event.error)
            self._error("request_response", RuntimeError(event.error), fatal=False)
            # A rejected request must not spin on the same pending report.
            # Let the next user turn or explicit text submission resume it.
            if not self._active:
                self._awaiting_user = True
        elif kind == "error":
            if event.fatal:
                raise RuntimeError(event.error)
            self._error("model", RuntimeError(event.error), fatal=False)

    def _interrupt_output(self, *, cancel_model: bool) -> None:
        rid = self._active or self._playing
        targets = self._playing_ids | ({self._active} if self._active else set())
        for target in targets - self._suppressed:
            baseline = self._play_start_frames.get(target)
            played_ms = (
                max(0, self._audio.played_frames - baseline)
                * 1000
                // self._audio.output_format.sample_rate
                if baseline is not None
                else 0
            )
            self._write(_Write("interrupt", (target, played_ms, cancel_model)))
        self._suppressed.update(targets)
        self._play_start_frames.clear()
        self._playing_ids.clear()
        if self._requested and self._request_sent and cancel_model:
            self._cancel_requested = True
        if not self._request_sent:
            self._requested = ""
        self._epoch += 1
        self._playing = ""
        while not self._play_queue.empty():
            self._play_queue.get_nowait()
        if rid:
            self._observers.emit(
                PlaybackEvent(
                    session_id=self.session_id,
                    turn_id=self._turns.get(rid, 0),
                    state=PlaybackState.INTERRUPTED,
                )
            )
        if not self._resetting:
            self._resetting = True
            self._spawn(self._reset_playback())

    async def _reset_playback(self) -> None:
        if self._play_task:
            self._play_task.cancel()
            await asyncio.gather(self._play_task, return_exceptions=True)
        await self._audio.interrupt_playback()
        self._queue.put_nowait(("playback_reset", None))

    async def _play(self) -> None:
        resampler = _Resampler(self._model.output_format, self._audio.output_format)
        while True:
            epoch, rid, chunk = await self._play_queue.get()
            if epoch != self._epoch or rid in self._suppressed:
                continue
            if chunk is not None and chunk.format != self._model.output_format:
                raise ValueError("Model output format changed during response")
            converted = resampler.convert(
                chunk.data if chunk else b"", last=chunk is None
            )
            if converted.data:
                # Capture the baseline only when this response reaches the
                # speaker, after the previous response's playback boundary.
                self._play_start_frames.setdefault(rid, self._audio.played_frames)
                await self._audio.write(converted)
            if chunk is None:
                await self._audio.wait_for_playback()
                self._queue.put_nowait(("playback_done", (epoch, rid)))
                resampler = _Resampler(
                    self._model.output_format, self._audio.output_format
                )

    async def _tool(self, event: RealtimeEvent) -> None:
        started = time.monotonic()
        turn = self._turns.get(event.response_id, self._turn_id)
        args = dict(event.arguments or {})
        self._observers.emit(
            ToolCallStartedEvent(
                session_id=self.session_id,
                turn_id=turn,
                call_id=event.call_id,
                name=event.name,
                arguments=args,
            )
        )
        succeeded = False
        try:
            if event.error:
                raise ValueError(event.error)
            tool = self._tools.get(event.name)
            if tool is None:
                raise ValueError(f"Unknown tool: {event.name}")
            Draft202012Validator(tool.parameters).validate(args)

            async def invoke() -> Any:
                return await tool.handler(**args)

            job = self._spawn(invoke(), fatal=False)
            if tool.timeout_secs is None:
                result = await job
            else:
                done, _ = await asyncio.wait({job}, timeout=tool.timeout_secs)
                if not done:
                    # Settle now even if a handler delays/suppresses cancellation.
                    # The owned job is still awaited during session cleanup.
                    job.cancel()
                    raise TimeoutError
                result = job.result()
            # Catch non-serializable results here, not in the sender task.
            json.dumps(result)
            succeeded = True
        except TimeoutError:
            result = {"status": "failed", "error": "Tool execution timed out"}
        except Exception as exc:
            result = {"status": "failed", "error": str(exc)}
        self._observers.emit(
            ToolCallFinishedEvent(
                session_id=self.session_id,
                turn_id=turn,
                call_id=event.call_id,
                name=event.name,
                result=json.dumps(result, ensure_ascii=False),
                succeeded=succeeded,
                elapsed_ms=(time.monotonic() - started) * 1000,
            )
        )
        self._queue.put_nowait(("tool_result", (event.call_id, result)))

    def _error(self, operation: str, error: Exception, *, fatal: bool) -> None:
        self._observers.emit(
            ErrorEvent(
                session_id=self.session_id,
                component=Component.REALTIME,
                operation=operation,
                message=str(error),
                error_type=type(error).__name__,
                fatal=fatal,
            )
        )
