"""Cross-component acceptance cases from the realtime/subagent design."""

import asyncio
from dataclasses import replace

import numpy as np
import pytest

from lalk import RealtimeSession
from lalk.agent import SubAgentTool
from lalk.audio import AudioChunk, AudioFormat
from lalk.observability import (
    BackgroundTaskEvent,
    ErrorEvent,
    SessionEvent,
    SessionState,
    ToolCallFinishedEvent,
)
from lalk.realtime import Tool
from lalk.session.realtime import _Resampler
from tests.realtime.helpers import Audio, Model, Observer, eventually
from tests.realtime.test_session import background, emit, running
from tests.realtime.test_subagent import Runtime

pytestmark = pytest.mark.asyncio


def pcm(value, frames, fmt):
    return AudioChunk(np.full(frames, value, dtype="<i2").tobytes(), fmt)


async def test_tool_output_is_sent_before_reply_even_with_slow_network():
    class OrderedModel(Model):
        async def request_response(self, *, request_id):
            assert self.writes == [("tool", ("lookup-1", {"value": 42}))]
            await super().request_response(request_id=request_id)

    async def lookup():
        return {"value": 42}

    model = OrderedModel()
    model.gate.clear()
    async with running(Tool("lookup", "", {}, lookup), model=model) as (_, _, _, obs):
        emit(model, "response_started", response_id="tool-turn")
        emit(model, "tool_call", call_id="lookup-1", name="lookup", arguments={})
        await eventually(
            lambda: any(isinstance(e, ToolCallFinishedEvent) for e in obs.events)
        )
        emit(model, "response_done", response_id="tool-turn", status="completed")
        await asyncio.sleep(0.01)
        assert not model.requests and not model.writes
        model.gate.set()
        await eventually(lambda: len(model.requests) == 1)


@pytest.mark.parametrize("failure", ["exception", "unserializable", "arguments"])
async def test_tool_failure_is_reported_once_and_session_can_continue(failure):
    async def broken():
        if failure == "exception":
            raise ValueError("synthetic business failure")
        return object()

    async def healthy():
        return "ok"

    async with running(
        Tool("broken", "", {}, broken), Tool("healthy", "", {}, healthy)
    ) as (_, _, model, obs):
        emit(
            model,
            "tool_call",
            call_id="bad",
            name="broken",
            arguments={},
            error="invalid JSON" if failure == "arguments" else "",
        )
        await eventually(lambda: len(model.writes) == 1)
        assert model.writes[0][1][1]["status"] == "failed"
        emit(model, "tool_call", call_id="good", name="healthy", arguments={})
        await eventually(lambda: len(model.writes) == 2)
        assert model.writes[1] == ("tool", ("good", "ok"))
        assert not any(isinstance(e, ErrorEvent) and e.fatal for e in obs.events)


async def test_slow_observer_is_still_blocked_when_audio_and_interrupt_finish():
    blocked, release = asyncio.Event(), asyncio.Event()

    class Slow:
        async def on_event(self, event):
            blocked.set()
            await release.wait()

    try:
        async with running(observers=[Slow()]) as (session, audio, model, _):
            await asyncio.wait_for(blocked.wait(), 1)
            audio.input.put_nowait(pcm(1, 320, audio.input_format))
            await session.interrupt()
            await eventually(lambda: audio.interrupted == 1 and len(model.audio) == 1)
            assert not release.is_set()
            release.set()
    finally:
        release.set()


async def test_input_resampling_is_continuous_across_output_interrupt():
    audio = Audio()
    audio.input_format = AudioFormat(48_000)
    chunks = [pcm(1000 + index * 100, 960, audio.input_format) for index in range(12)]
    reference = _Resampler(audio.input_format, Model.input_format)
    expected = b"".join(reference.convert(chunk.data).data for chunk in chunks)
    async with running(audio=audio) as (_, _, model, _):
        for chunk in chunks[:6]:
            audio.input.put_nowait(chunk)
        await eventually(lambda: bool(model.audio))
        emit(model, "speech_started")
        await eventually(lambda: audio.interrupted == 1)
        for chunk in chunks[6:]:
            audio.input.put_nowait(chunk)
        await eventually(lambda: sum(len(c.data) for c in model.audio) >= len(expected))
        actual = b"".join(c.data for c in model.audio)
        assert len(actual) == len(expected)
        # libsoxr adds int16 dither, so independent streams can differ by 1 LSB.
        np.testing.assert_allclose(
            np.frombuffer(actual, dtype="<i2"),
            np.frombuffer(expected, dtype="<i2"),
            atol=2,
            rtol=0,
        )
        assert all(
            c.format == Model.input_format and c.frame_count <= 320 for c in model.audio
        )
        assert not model.requests


async def test_output_resampler_discards_only_cancelled_tail_and_flushes_new_turn():
    audio = Audio()
    audio.output_format = AudioFormat(48_000)
    async with running(audio=audio) as (session, _, model, _):
        emit(model, "response_started", response_id="old")
        emit(
            model,
            "audio",
            response_id="old",
            audio=pcm(14000, 240, model.output_format),
        )
        await eventually(
            lambda: "old" in session._playing_ids and session._play_queue.empty()
        )
        # This short old chunk remains buffered inside soxr.
        assert not audio.written
        emit(model, "speech_started")
        await eventually(lambda: audio.interrupted == 1 and not session._resetting)
        emit(model, "speech_stopped")
        emit(model, "response_started", response_id="new")
        chunk = pcm(-2000, 2400, model.output_format)
        emit(model, "audio", response_id="new", audio=chunk)
        emit(model, "response_done", response_id="old", status="cancelled")
        emit(model, "response_done", response_id="new", status="completed")
        await eventually(lambda: not session._active and not session._playing_ids)
        reference = _Resampler(model.output_format, audio.output_format)
        expected = (
            reference.convert(chunk.data).data + reference.convert(b"", last=True).data
        )
        actual = b"".join(c.data for c in audio.written)
        assert len(actual) == len(expected)
        np.testing.assert_allclose(
            np.frombuffer(actual, dtype="<i2"),
            np.frombuffer(expected, dtype="<i2"),
            atol=2,
            rtol=0,
        )
        assert sum(c.frame_count for c in audio.written) == 4800


async def test_late_playback_done_cannot_retire_new_response_or_trigger_reply():
    async with running() as (session, audio, model, _):
        emit(model, "response_started", response_id="old")
        await eventually(lambda: session._active == "old")
        old_epoch = session._epoch
        emit(model, "speech_started")
        background(session)
        await eventually(lambda: len(model.writes) == 1 and not session._resetting)
        emit(model, "speech_stopped")
        emit(model, "response_started", response_id="new", context_seq=1)
        audio.drain.clear()
        emit(
            model, "audio", response_id="new", audio=pcm(100, 240, model.output_format)
        )
        await eventually(lambda: bool(audio.written))
        session._queue.put_nowait(("playback_done", (old_epoch, "old")))
        emit(model, "response_done", response_id="old", status="cancelled")
        await asyncio.sleep(0.01)
        assert session._active == "new" and "new" in session._playing_ids
        assert session._retired == 0 and not model.requests
        emit(model, "response_done", response_id="new", status="completed")
        audio.drain.set()
        await eventually(lambda: session._retired == 1)
        assert not model.requests


async def test_interrupt_while_reply_request_is_in_flight_cancels_late_start():
    class SlowRequest(Model):
        def __init__(self):
            super().__init__()
            self.release = asyncio.Event()

        async def request_response(self, *, request_id):
            await super().request_response(request_id=request_id)
            await self.release.wait()

    model = SlowRequest()
    async with running(model=model) as (session, audio, _, _):
        await session.submit_text("hello")
        await eventually(lambda: len(model.requests) == 1)
        await session.interrupt()
        await eventually(lambda: session._cancel_requested and audio.interrupted >= 2)
        emit(model, "response_started", response_id="late", context_seq=1)
        emit(model, "audio", response_id="late", audio=pcm(1, 240, model.output_format))
        model.release.set()
        await eventually(lambda: model.cancelled == ["late"])
        emit(model, "response_done", response_id="late", status="cancelled")
        await eventually(lambda: not session._active and not session._requested)
        assert not audio.written and len(model.requests) == 1


async def test_busy_rejection_releases_reservation_and_user_turn_consumes_report():
    async with running() as (session, _, model, _):
        background(session)
        await eventually(lambda: len(model.requests) == 1)
        request_id = model.requests[0]
        emit(model, "response_rejected", request_id=request_id, status="busy")
        await eventually(lambda: not session._requested and session._awaiting_user)
        assert session._pending and len(model.requests) == 1
        emit(model, "response_started", response_id="server-user", context_seq=1)
        emit(model, "response_done", response_id="server-user", status="completed")
        await eventually(lambda: session._retired == 1)
        assert not session._pending and not session._awaiting_user
        assert len(model.requests) == 1


async def test_invalid_speech_turn_releases_gate_for_pending_report():
    async with running() as (session, _, model, _):
        emit(model, "speech_started")
        background(session, "report")
        await eventually(lambda: len(model.writes) == 1)
        assert not model.requests
        emit(model, "speech_stopped", status="turn_invalid")
        await eventually(lambda: len(model.requests) == 1)
        assert not session._awaiting_user


async def test_fatal_reply_rejection_exits_without_retry_and_keeps_report_observable():
    audio, model, observer = Audio(), Model(), Observer()
    session = RealtimeSession(audio=audio, model=model, observers=[observer])
    run = asyncio.create_task(session.run())
    await asyncio.wait_for(observer.ready.wait(), 1)
    background(session, "unspoken result")
    await eventually(lambda: len(model.requests) == 1)
    emit(
        model,
        "response_rejected",
        request_id=model.requests[0],
        status="failed",
        fatal=True,
        error="synthetic refusal",
    )
    with pytest.raises(RuntimeError, match="synthetic refusal"):
        await asyncio.wait_for(run, 2)
    assert not session._requested and len(model.requests) == 1
    assert any(
        isinstance(e, BackgroundTaskEvent) and e.content == "unspoken result"
        for e in observer.events
    )
    assert any(isinstance(e, ErrorEvent) and e.fatal for e in observer.events)
    assert model.closed and audio.closed


async def test_worker_receipt_deduplicates_dispatch_without_limiting_worker_lifetime():
    class ShortSubmission(SubAgentTool):
        def tools(self):
            submit, send = super().tools()
            return replace(submit, timeout_secs=0.01), send

    runtime = Runtime()
    component = ShortSubmission(runtime)
    async with running(component) as (session, audio, model, observer):
        emit(model, "response_started", response_id="delegate")
        audio.drain.clear()
        emit(
            model,
            "audio",
            response_id="delegate",
            audio=pcm(1, 240, model.output_format),
        )
        for _ in range(2):
            emit(
                model,
                "tool_call",
                response_id="delegate",
                call_id="dispatch",
                name="sub_agent",
                arguments={"task": "A"},
            )
        await eventually(lambda: len(runtime.streams) == 1)
        await eventually(lambda: any(k == "tool" for k, _ in model.writes))
        receipt = next(data[1] for kind, data in model.writes if kind == "tool")
        assert receipt["status"] == "pending" and receipt["task_id"] in component._tasks
        await asyncio.sleep(0.03)
        assert not runtime.streams[0].closed
        assert not any(
            isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
            for e in observer.events
        )
        emit(model, "speech_started")
        audio.input.put_nowait(pcm(2, 320, audio.input_format))
        await eventually(lambda: audio.interrupted == 1 and bool(model.audio))
        assert not runtime.streams[0].closed
        runtime.streams[0].finish.set()
        await eventually(
            lambda: any(
                isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
                for e in observer.events
            )
        )
        assert len(runtime.streams) == 1
        assert len([data for kind, data in model.writes if kind == "tool"]) == 1
        assert not model.requests  # still waiting for the user's voice turn


async def test_session_stop_cancels_and_awaits_active_tools_workers_and_playback():
    tool_started, tool_closed = asyncio.Event(), asyncio.Event()

    async def slow():
        tool_started.set()
        try:
            await asyncio.Future()
        finally:
            tool_closed.set()

    runtime = Runtime()
    component = SubAgentTool(runtime)
    async with running(component, Tool("slow", "", {}, slow)) as (
        session,
        audio,
        model,
        observer,
    ):
        emit(model, "tool_call", call_id="tool", name="slow", arguments={})
        emit(
            model,
            "tool_call",
            call_id="worker",
            name="sub_agent",
            arguments={"task": "A"},
        )
        await asyncio.wait_for(tool_started.wait(), 1)
        await eventually(lambda: len(runtime.streams) == 1)
        stream = runtime.streams[0]
        worker_runner = next(iter(component._tasks.values())).runner
        audio.write_gate.clear()
        emit(model, "response_started", response_id="r")
        emit(model, "audio", response_id="r", audio=pcm(1, 240, model.output_format))
        await eventually(lambda: bool(session._playing_ids))
        await asyncio.wait_for(session.stop(), 2)
        assert tool_closed.is_set() and stream.closed
        assert worker_runner.done() and not component._tasks
        assert not session._tasks and audio.closed and model.closed
        assert runtime.tools.get_tool("send_message") is None
        assert not any(
            isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
            for e in observer.events
        )
    # Caller-owned runtime remains usable after the session has stopped.
    replacement = SubAgentTool(runtime)
    replacement.bind(lambda _: None)
    await replacement.close()


@pytest.mark.parametrize("startup_phase", ["model", "audio"])
async def test_partial_startup_failure_closes_every_component_without_ready(
    startup_phase,
):
    class BrokenModel(Model):
        async def start(self, **kwargs):
            if startup_phase == "model":
                raise ConnectionError("synthetic model startup failure")
            await super().start(**kwargs)

    class BrokenAudio(Audio):
        async def start(self):
            raise RuntimeError("synthetic AEC unavailable")

    audio, model, observer = BrokenAudio(), BrokenModel(), Observer()
    runtime = Runtime()
    component = SubAgentTool(runtime)
    session = RealtimeSession(
        audio=audio, model=model, tools=[component], observers=[observer]
    )
    with pytest.raises((ConnectionError, RuntimeError), match="synthetic"):
        await session.run()
    assert not observer.ready.is_set()
    assert audio.closed and model.closed and component._closed
    assert runtime.tools.get_tool("send_message") is None
    assert [e.state for e in observer.events if isinstance(e, SessionEvent)] == [
        SessionState.STARTING,
        SessionState.STOPPING,
        SessionState.STOPPED,
    ]


async def test_stop_during_startup_waits_for_cleanup():
    entered = asyncio.Event()

    class Starting(Model):
        async def start(self, **kwargs):
            entered.set()
            await asyncio.Future()

    audio, model = Audio(), Starting()
    session = RealtimeSession(audio=audio, model=model)
    run = asyncio.create_task(session.run())
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(session.stop(), 2)
    with pytest.raises(asyncio.CancelledError):
        await run
    assert audio.closed and model.closed and not audio.started


async def test_concurrent_stop_callers_all_wait_for_resource_cleanup():
    closing, release = asyncio.Event(), asyncio.Event()

    class SlowClose(Audio):
        async def close(self):
            closing.set()
            await release.wait()
            await super().close()

    audio, model, observer = SlowClose(), Model(), Observer()
    session = RealtimeSession(audio=audio, model=model, observers=[observer])
    run = asyncio.create_task(session.run())
    await asyncio.wait_for(observer.ready.wait(), 1)
    first = asyncio.create_task(session.stop())
    second = None
    try:
        await asyncio.wait_for(closing.wait(), 1)
        second = asyncio.create_task(session.stop())
        await asyncio.sleep(0.01)
        assert not second.done(), (
            "stop() must not return before resources finish closing"
        )
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []))
        await run
    assert audio.closed and model.closed


async def test_model_stream_end_closes_session_with_explicit_error():
    class Ended(Model):
        async def events(self):
            await self.queue.get()
            if False:
                yield None

    audio, model, observer = Audio(), Ended(), Observer()
    session = RealtimeSession(audio=audio, model=model, observers=[observer])
    run = asyncio.create_task(session.run())
    await asyncio.wait_for(observer.ready.wait(), 1)
    model.queue.put_nowait(None)
    with pytest.raises(ConnectionError, match="event stream ended"):
        await asyncio.wait_for(run, 2)
    assert audio.closed and model.closed
    assert any(isinstance(e, ErrorEvent) and e.fatal for e in observer.events)
