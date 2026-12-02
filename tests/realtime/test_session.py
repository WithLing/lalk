import asyncio
from contextlib import asynccontextmanager

import pytest

from lalk import RealtimeSession
from lalk.audio import AudioChunk
from lalk.realtime import BackgroundMessage, RealtimeEvent, Tool
from tests.realtime.helpers import Audio, Model, Observer, eventually

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def running(*tools, observers=(), audio=None, model=None):
    audio, model, observer = audio or Audio(), model or Model(), Observer()
    session = RealtimeSession(
        audio=audio, model=model, tools=tools, observers=[observer, *observers]
    )
    task = asyncio.create_task(session.run())
    try:
        await asyncio.wait_for(observer.ready.wait(), 3)
        yield session, audio, model, observer
    finally:
        await session.stop()
        await task
    assert audio.closed and model.closed


def emit(model, kind, **values):
    model.queue.put_nowait(RealtimeEvent(kind=kind, **values))


def background(session, text="result", reply=True):
    session._queue.put_nowait(
        (
            "background",
            BackgroundMessage(
                "task",
                "run",
                "message",
                text,
                reply,
            ),
        )
    )


async def test_context_delivery_during_speech_and_user_response_subsumes_report():
    async with running() as (session, _, model, _):
        emit(model, "speech_started")
        background(session)
        await eventually(lambda: len(model.writes) == 1)
        assert not model.requests
        emit(model, "speech_stopped")
        emit(model, "response_started", response_id="user", context_seq=1)
        emit(model, "response_done", response_id="user", status="completed")
        await eventually(lambda: session._consumed == 1)
        assert not model.requests


async def test_silent_progress_and_coalesced_reports():
    async with running() as (session, _, model, _):
        background(session, "progress", False)
        await eventually(lambda: len(model.writes) == 1)
        await asyncio.sleep(0.01)
        assert not model.requests
        background(session, "a")
        background(session, "b")
        await eventually(lambda: len(model.requests) == 1)
        assert len(model.writes) == 3
        # Until response.created, another wake cannot create a second response.
        background(session, "c")
        await eventually(lambda: len(model.writes) == 4)
        assert len(model.requests) == 1


async def test_new_report_after_response_started_waits_for_actual_playback():
    async with running() as (session, audio, model, _):
        emit(model, "response_started", response_id="r", context_seq=0)
        emit(
            model,
            "audio",
            response_id="r",
            audio=AudioChunk(b"\0\0" * 240, model.output_format),
        )
        audio.drain.clear()
        background(session)
        await eventually(lambda: len(model.writes) == 1)
        emit(model, "response_done", response_id="r", status="completed")
        await asyncio.sleep(0.02)
        assert not model.requests
        audio.drain.set()
        await eventually(lambda: len(model.requests) == 1)


async def test_barge_in_keeps_input_and_worker_messages_with_slow_output():
    async with running() as (session, audio, model, _):
        emit(model, "response_started", response_id="old")
        audio.write_gate.clear()
        emit(
            model,
            "audio",
            response_id="old",
            audio=AudioChunk(b"\0\0" * 240, model.output_format),
        )
        model.gate.clear()
        background(session)
        emit(model, "speech_started")
        chunk = AudioChunk(b"\x01\x00" * 320, audio.input_format)
        audio.input.put_nowait(chunk)
        await eventually(lambda: audio.interrupted == 1 and len(model.audio) == 1)
        assert model.audio[0] == chunk
        assert not model.requests
        model.gate.set()
        audio.write_gate.set()
        await eventually(lambda: len(model.writes) == 1)
        emit(model, "speech_stopped")
        emit(model, "response_started", response_id="new", context_seq=1)
        emit(model, "response_done", response_id="old", status="cancelled")
        emit(model, "audio", response_id="old", audio=chunk)
        emit(model, "response_done", response_id="new", status="completed")
        await eventually(lambda: session._consumed == 1)
        assert not audio.written and not model.requests


async def test_tool_starts_before_response_done_and_survives_interruption():
    began, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def handler(value):
        calls.append(value)
        began.set()
        await finish.wait()
        return {"value": value}

    tool = Tool(
        "lookup",
        "lookup",
        {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        },
        handler,
    )
    async with running(tool) as (_, _, model, _):
        emit(model, "response_started", response_id="r")
        for _ in range(2):
            emit(
                model,
                "tool_call",
                response_id="r",
                call_id="c",
                name="lookup",
                arguments={"value": 4},
            )
        await asyncio.wait_for(began.wait(), 1)
        emit(model, "speech_started")
        finish.set()
        await eventually(lambda: len(model.writes) == 1)
        assert calls == [4]
        assert model.writes[0] == ("tool", ("c", {"value": 4}))
        assert not model.requests


async def test_tool_timeout_and_invalid_arguments_settle_without_session_failure():
    async def hang():
        await asyncio.Future()

    tool = Tool(
        "hang", "hang", {"type": "object", "additionalProperties": False}, hang, 0.01
    )
    async with running(tool) as (_, _, model, _):
        emit(model, "tool_call", call_id="timeout", name="hang", arguments={})
        emit(model, "tool_call", call_id="invalid", name="hang", arguments={"bad": 1})
        emit(model, "tool_call", call_id="missing", name="absent", arguments={})
        await eventually(lambda: len(model.writes) == 3)
        results = dict(data for kind, data in model.writes if kind == "tool")
        assert set(results) == {"timeout", "invalid", "missing"}
        assert all(value["status"] == "failed" for value in results.values())
        assert "timed out" in results["timeout"]["error"]


async def test_interrupt_alone_does_not_generate_and_closes_owned_tasks():
    async with running() as (session, audio, model, _):
        await session.interrupt()
        await eventually(lambda: audio.interrupted == 1)
        assert not model.requests


async def test_slow_observer_does_not_hold_audio_or_interruption():
    class Slow:
        async def on_event(self, event):
            await asyncio.sleep(0.02)

    async with running(observers=[Slow()]) as (session, audio, _, _):
        await session.interrupt()
        await eventually(lambda: audio.interrupted == 1)


async def test_duplicate_names_rejected_before_resource_start():
    async def handler():
        return 1

    tool = Tool("x", "", {"type": "object"}, handler)
    with pytest.raises(ValueError, match="Duplicate"):
        RealtimeSession(audio=Audio(), model=Model(), tools=[tool, tool])


async def test_generation_failure_exits_and_cleans_resources():
    model, audio, observer = Model(), Audio(), Observer()
    session = RealtimeSession(audio=audio, model=model, observers=[observer])
    task = asyncio.create_task(session.run())
    await asyncio.wait_for(observer.ready.wait(), 2)
    emit(model, "response_started", response_id="r")
    emit(model, "response_done", response_id="r", status="failed", error="bad")
    with pytest.raises(RuntimeError, match="response failed"):
        await task
    assert model.closed and audio.closed


async def test_late_tool_result_after_timeout_is_not_sent_twice():
    release = asyncio.Event()
    cancelled = asyncio.Event()

    async def late():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            return "late success"

    async with running(Tool("late", "", {}, late, 0.01)) as (_, _, model, _):
        emit(model, "tool_call", call_id="late", name="late", arguments={})
        await asyncio.wait_for(cancelled.wait(), 1)
        await eventually(lambda: len(model.writes) == 1)
        assert model.writes[0][1][1]["status"] == "failed"
        release.set()
        await asyncio.sleep(0.02)
        assert len(model.writes) == 1


async def test_interrupt_after_generation_ends_still_clears_speaker():
    async with running() as (session, audio, model, _):
        emit(model, "response_started", response_id="r")
        audio.drain.clear()
        emit(
            model,
            "audio",
            response_id="r",
            audio=AudioChunk(b"\0\0" * 240, model.output_format),
        )
        emit(model, "response_done", response_id="r", status="completed")
        await eventually(lambda: not session._active and bool(session._playing_ids))
        await session.interrupt()
        await eventually(lambda: audio.interrupted == 1)
        assert not session._playing_ids
        assert not model.requests


async def test_streaming_resampling_flushes_tail_and_reset_drops_old_tail():
    from lalk.audio import AudioFormat
    from lalk.session.realtime import _Resampler

    source, target = AudioFormat(24000), AudioFormat(48000)
    resampler = _Resampler(source, target)
    chunks = [resampler.convert(b"\x01\0" * 240) for _ in range(10)]
    chunks.append(resampler.convert(b"", last=True))
    assert sum(c.frame_count for c in chunks) == 4800
    assert all(c.format == target for c in chunks)


@pytest.mark.parametrize("generation_done", [False, True])
async def test_interrupted_text_reply_does_not_restart(generation_done):
    async with running() as (session, audio, model, _):
        await session.submit_text("Explain this")
        await eventually(lambda: len(model.requests) == 1)
        audio.drain.clear()
        emit(model, "response_started", response_id="r", context_seq=1)
        emit(
            model,
            "audio",
            response_id="r",
            audio=AudioChunk(b"\0\0" * 240, model.output_format),
        )
        await eventually(lambda: bool(audio.written))
        if generation_done:
            emit(model, "response_done", response_id="r", status="completed")
            await eventually(lambda: not session._active)
        await session.interrupt()
        if not generation_done:
            await eventually(lambda: model.cancelled == ["r"])
            emit(model, "response_done", response_id="r", status="cancelled")
        await eventually(lambda: not session._active and not session._resetting)
        await asyncio.sleep(0.02)
        assert len(model.requests) == 1


async def test_interrupted_tool_reply_keeps_unreported_background_result():
    async def lookup():
        return "tool result"

    async with running(Tool("lookup", "", {}, lookup)) as (session, _, model, _):
        emit(model, "tool_call", call_id="c", name="lookup", arguments={})
        await eventually(lambda: len(model.requests) == 1)
        emit(model, "response_started", response_id="tool", context_seq=1)
        background(session)
        await eventually(lambda: len(model.writes) == 2)
        await session.interrupt()
        await eventually(lambda: model.cancelled == ["tool"])
        emit(model, "response_done", response_id="tool", status="cancelled")
        await eventually(lambda: len(model.requests) == 2)
        emit(model, "response_started", response_id="report", context_seq=2)
        emit(model, "response_done", response_id="report", status="completed")
        await eventually(lambda: session._consumed == 2)
        assert not session._pending
        assert len(model.requests) == 2


@pytest.mark.parametrize("generation_done", [False, True])
@pytest.mark.parametrize("voice_interrupt", [False, True])
async def test_started_background_report_is_not_reannounced(
    generation_done, voice_interrupt
):
    async with running() as (session, audio, model, _):
        await session.post_background(
            BackgroundMessage("weather", "run", "completed", "明天有雨", True)
        )
        await eventually(lambda: len(model.requests) == 1)
        audio.drain.clear()
        emit(model, "response_started", response_id="report", context_seq=1)
        emit(
            model,
            "audio",
            response_id="report",
            audio=AudioChunk(b"\0\0" * 240, model.output_format),
        )
        await eventually(lambda: bool(audio.written))
        if generation_done:
            emit(model, "response_done", response_id="report", status="completed")
            await eventually(lambda: not session._active)
        if voice_interrupt:
            emit(model, "speech_started")
        else:
            await session.interrupt()
        await eventually(lambda: audio.interrupted > 0 and not session._resetting)
        if not generation_done:
            emit(model, "response_done", response_id="report", status="cancelled")
        if voice_interrupt:
            emit(model, "speech_stopped")
            emit(model, "response_started", response_id="user", context_seq=1)
            emit(model, "response_done", response_id="user", status="completed")
        await eventually(lambda: not session._active and not session._playing_ids)
        await asyncio.sleep(0.02)
        assert not session._pending and len(model.requests) == 1
        # No deletion or re-injection of the original context message.
        assert len(model.writes) == 1
        assert model.writes[0][1].content == "明天有雨"


async def test_late_interrupted_text_is_not_emitted_as_new_answer():
    async with running() as (_, _, model, observer):
        emit(model, "response_started", response_id="old")
        emit(model, "speech_started")
        emit(model, "speech_stopped")
        emit(model, "response_started", response_id="new")
        emit(model, "text", response_id="old", text="outdated answer")
        emit(model, "text", response_id="new", text="current answer")
        await eventually(
            lambda: any(
                getattr(e, "text", "") == "current answer" for e in observer.events
            )
        )
        assert not any(
            getattr(e, "text", "") == "outdated answer" for e in observer.events
        )


@pytest.mark.parametrize("source", ["text", "background"])
async def test_consumed_delivery_notification_does_not_restore_wake(source):
    async with running() as (session, _, model, _):
        # The receive task can observe a server acknowledgment before the sender
        # resumes and queues its local delivery notification.
        model.gate.clear()
        if source == "text":
            await session.submit_text("hello")
        else:
            await session.post_background(
                BackgroundMessage("t", "r", "message", "hello", True)
            )
        await eventually(lambda: session._writes_pending == 1)
        emit(model, "response_started", response_id="r", context_seq=1)
        await eventually(lambda: session._active == "r")
        model.gate.set()
        await eventually(lambda: session._writes_pending == 0)
        await session.interrupt()
        await eventually(lambda: model.cancelled == ["r"])
        emit(model, "response_done", response_id="r", status="cancelled")
        await eventually(lambda: not session._active and not session._resetting)
        assert not session._pending
        assert not model.requests


async def test_background_send_failure_exits_and_reports_without_marking_delivered():
    class Broken(Model):
        async def append_background_message(self, message):
            raise ConnectionError("synthetic disconnect during append")

    model, audio, observer = Broken(), Audio(), Observer()
    session = RealtimeSession(audio=audio, model=model, observers=[observer])
    task = asyncio.create_task(session.run())
    await asyncio.wait_for(observer.ready.wait(), 2)
    background(session)
    with pytest.raises(ConnectionError, match="disconnect"):
        await asyncio.wait_for(task, 2)
    assert model.closed and audio.closed
    assert not model.requests and not session._pending
    assert any(getattr(e, "fatal", False) for e in observer.events)
