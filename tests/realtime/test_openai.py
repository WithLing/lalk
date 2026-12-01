"""OpenAI GA wire protocol plus the shared session/tool/worker paths."""

import asyncio
import base64
import json
from contextlib import asynccontextmanager

import pytest

from lalk import RealtimeSession
from lalk.agent import SubAgentTool
from lalk.audio import AudioChunk, AudioFormat
from lalk.realtime import BackgroundMessage, OpenAIRealtime, Tool, openai
from tests.realtime.helpers import Audio, Observer, eventually
from tests.realtime.test_qwen import Socket
from tests.realtime.test_subagent import Runtime

pytestmark = pytest.mark.asyncio


def model():
    return OpenAIRealtime(api_key="test", model="test-model")


def started(rid):
    return {"type": "response.created", "response": {"id": rid}}


def done(rid):
    return {"type": "response.done", "response": {"id": rid, "status": "completed"}}


def audio_event(rid, frames=2400):
    return {
        "type": "response.output_audio.delta",
        "response_id": rid,
        "item_id": "item-" + rid,
        "content_index": 0,
        "delta": base64.b64encode(b"\1\0" * frames).decode(),
    }


@asynccontextmanager
async def running(monkeypatch, *tools, audio=None):
    socket, audio, observer = Socket(), audio or Audio(), Observer()

    async def connect(url, **kwargs):
        socket.input.put_nowait({"type": "session.updated"})
        return socket

    monkeypatch.setattr(openai, "connect", connect)
    adapter = model()
    session = RealtimeSession(
        audio=audio, model=adapter, tools=tools, observers=[observer]
    )
    run = asyncio.create_task(session.run())
    try:
        await asyncio.wait_for(observer.ready.wait(), 2)
        yield session, socket, audio, observer
    finally:
        await session.stop()
        await run
    assert socket.closed and audio.closed


async def test_configuration_ack_flat_tools_and_audio_formats(monkeypatch):
    socket = Socket()

    async def connect(url, **kwargs):
        assert "region=test" in url and "model=test-model" in url
        assert kwargs["additional_headers"] == {"Authorization": "Bearer test"}
        return socket

    async def lookup():
        return 1

    monkeypatch.setattr(openai, "connect", connect)
    adapter = OpenAIRealtime(
        api_key="test",
        model="test-model",
        url="wss://example.test/realtime?region=test",
        input_transcription={"model": "gpt-4o-mini-transcribe"},
    )
    run = asyncio.create_task(
        adapter.start(tools=[Tool("lookup", "lookup", {}, lookup)])
    )
    try:
        await eventually(lambda: bool(socket.sent))
        socket.input.put_nowait({"type": "session.created"})
        await asyncio.sleep(0)
        assert not run.done()
        settings = socket.sent[0]["session"]
        assert settings["type"] == "realtime"
        assert settings["output_modalities"] == ["audio"]
        assert settings["tools"] == [
            {
                "type": "function",
                "name": "lookup",
                "description": "lookup",
                "parameters": {},
            }
        ]
        assert settings["audio"]["input"]["format"] == {
            "type": "audio/pcm",
            "rate": 24000,
        }
        assert settings["audio"]["output"]["voice"] == "marin"
        assert settings["audio"]["input"]["turn_detection"]["interrupt_response"]
        assert (
            settings["audio"]["input"]["transcription"]["model"]
            == "gpt-4o-mini-transcribe"
        )
        socket.input.put_nowait({"type": "session.updated"})
        await run
        chunk = AudioChunk(b"\1\0" * 480, AudioFormat(24000))
        await adapter.send_audio(chunk)
        assert base64.b64decode(socket.sent[-1]["audio"]) == chunk.data
        with pytest.raises(ValueError, match="24 kHz"):
            await adapter.send_audio(AudioChunk(b"\0\0", AudioFormat(16000)))
    finally:
        await adapter.close()
        await asyncio.gather(run, return_exceptions=True)


@pytest.mark.parametrize(
    "turn",
    [
        {},
        {"type": "none"},
        {"type": "server_vad", "create_response": False},
        {"type": "semantic_vad", "interrupt_response": False},
    ],
)
async def test_rejects_turn_settings_incompatible_with_session(turn):
    with pytest.raises(ValueError, match="server-owned"):
        OpenAIRealtime(api_key="test", model="test", turn_detection=turn)


async def test_context_confirmation_and_background_are_not_extra_tool_results():
    adapter, socket = model(), Socket()
    adapter._ws = socket
    await adapter.send_tool_result("call", {"status": "pending", "task_id": "task"})
    await adapter.append_background_message(
        BackgroundMessage("task", "run", "completed", "42", True)
    )
    items = [e["item"] for e in socket.sent]
    assert items[0]["type"] == "function_call_output"
    assert items[1]["type"] == "message" and items[1]["role"] == "user"
    assert "[Background task data]" in items[1]["content"][0]["text"]
    adapter._handle(started("before"))
    assert (await adapter._queue.get()).context_seq == 0
    adapter._handle({"type": "conversation.item.added", "item": {"id": "unrelated"}})
    adapter._handle({"type": "conversation.item.added", "item": items[0]})
    adapter._handle({"type": "conversation.item.done", "item": items[1]})
    adapter._handle(started("after"))
    assert (await adapter._queue.get()).context_seq == 2
    assert all(e["type"] == "conversation.item.create" for e in socket.sent)
    await adapter.close()


@pytest.mark.parametrize(
    "cancel,finished", [(True, False), (False, False), (True, True)]
)
async def test_cancel_and_truncate_are_independent(cancel, finished):
    adapter, socket = model(), Socket()
    adapter._ws = socket
    adapter._handle(started("old"))
    adapter._handle(audio_event("old"))
    if finished:
        adapter._handle(done("old"))
        adapter._handle(started("new"))
    await adapter.interrupt(response_id="old", played_ms=250, cancel_response=cancel)
    kinds = [e["type"] for e in socket.sent]
    assert kinds == (["response.cancel"] if cancel and not finished else []) + [
        "conversation.item.truncate"
    ]
    assert socket.sent[-1]["item_id"] == "item-old"
    assert socket.sent[-1]["audio_end_ms"] == 100  # clamp to received audio
    if cancel and not finished:
        assert socket.sent[0]["response_id"] == "old"
    await adapter.close()


async def test_recoverable_errors_and_startup_failure(monkeypatch):
    adapter, socket = model(), Socket()
    adapter._ws = socket
    await adapter.request_response(request_id="req")
    adapter._handle(
        {"type": "error", "error": {"event_id": "req", "message": "rejected"}}
    )
    rejected = await adapter._queue.get()
    assert rejected.kind == "response_rejected" and not rejected.fatal
    adapter._handle({"type": "error", "error": {"message": "invalid truncate"}})
    assert not (await adapter._queue.get()).fatal
    adapter._handle({"type": "error", "error": {"code": "response_cancel_not_active"}})
    assert adapter._queue.empty()
    await adapter.close()

    async def connect(url, **kwargs):
        socket.input.put_nowait(
            {"type": "error", "error": {"message": "invalid voice"}}
        )
        return socket

    monkeypatch.setattr(openai, "connect", connect)
    with pytest.raises(RuntimeError, match="invalid voice"):
        await model().start()
    assert socket.closed


async def test_tool_starts_before_response_done_and_continues_after_barge_in(
    monkeypatch,
):
    called, release = asyncio.Event(), asyncio.Event()

    async def lookup():
        called.set()
        await release.wait()
        return {"answer": 42}

    async with running(monkeypatch, Tool("lookup", "lookup", {}, lookup)) as (
        session,
        socket,
        audio,
        _,
    ):
        socket.input.put_nowait(started("tool"))
        socket.input.put_nowait(
            {
                "type": "response.function_call_arguments.done",
                "response_id": "tool",
                "call_id": "call",
                "name": "lookup",
                "arguments": "{}",
            }
        )
        await asyncio.wait_for(called.wait(), 1)
        assert session._active == "tool"
        socket.input.put_nowait({"type": "input_audio_buffer.speech_started"})
        await eventually(lambda: audio.interrupted == 1)
        release.set()
        await eventually(
            lambda: any(e.get("item", {}).get("call_id") == "call" for e in socket.sent)
        )
        assert not any(e["type"] == "response.create" for e in socket.sent)
        socket.input.put_nowait(done("tool"))
        socket.input.put_nowait({"type": "input_audio_buffer.speech_stopped"})
        socket.input.put_nowait(started("user"))
        result = next(
            e["item"] for e in socket.sent if e.get("item", {}).get("call_id") == "call"
        )
        assert json.loads(result["output"]) == {"answer": 42}


@pytest.mark.parametrize(
    "server_vad,finished", [(True, False), (False, False), (False, True)]
)
async def test_session_truncates_confirmed_playback_without_stopping_input(
    monkeypatch, server_vad, finished
):
    class Playback(Audio):
        async def write(self, chunk):
            self.written.append(chunk)  # scheduled, not yet heard

    audio = Playback()
    audio.played_frames = 10000  # previous conversation playback
    audio.drain.clear()
    async with running(monkeypatch, audio=audio) as (session, socket, _, _):
        socket.input.put_nowait(started("r"))
        socket.input.put_nowait(audio_event("r"))
        await eventually(lambda: bool(audio.written))
        audio.played_frames += 1200  # only 50 of the 100 ms heard
        if finished:
            socket.input.put_nowait(done("r"))
            await eventually(lambda: not session._active)
        if server_vad:
            socket.input.put_nowait({"type": "input_audio_buffer.speech_started"})
        else:
            await session.interrupt()
        audio.input.put_nowait(AudioChunk(b"\1\0" * 3200, audio.input_format))
        await eventually(
            lambda: (
                audio.interrupted == 1
                and any(e["type"] == "conversation.item.truncate" for e in socket.sent)
            )
        )
        truncate = next(
            e for e in socket.sent if e["type"] == "conversation.item.truncate"
        )
        assert truncate["audio_end_ms"] == 50
        assert any(e["type"] == "response.cancel" for e in socket.sent) == (
            not server_vad and not finished
        )
        await eventually(
            lambda: any(e["type"] == "input_audio_buffer.append" for e in socket.sent)
        )
        assert not any(e["type"] == "input_audio_buffer.clear" for e in socket.sent)


async def test_worker_receipt_bidirectional_messages_and_final_report(monkeypatch):
    runtime = Runtime()
    async with running(monkeypatch, SubAgentTool(runtime)) as (session, socket, _, _):
        socket.input.put_nowait(started("delegate"))
        socket.input.put_nowait(
            {
                "type": "response.function_call_arguments.done",
                "response_id": "delegate",
                "call_id": "call",
                "name": "sub_agent",
                "arguments": json.dumps({"task": "which environment?"}),
            }
        )
        await eventually(
            lambda: any(e.get("item", {}).get("call_id") == "call" for e in socket.sent)
        )
        receipt = next(
            e["item"] for e in socket.sent if e.get("item", {}).get("call_id") == "call"
        )
        task_id = json.loads(receipt["output"])["task_id"]
        assert json.loads(receipt["output"])["status"] == "pending"
        await eventually(
            lambda: bool(runtime.streams) and runtime.streams[0].parent is not None
        )
        assert not runtime.streams[0].finish.is_set()
        socket.input.put_nowait(done("delegate"))
        await session.submit_text("use production")
        await eventually(
            lambda: any(
                e.get("item", {}).get("content")
                == [{"type": "input_text", "text": "use production"}]
                for e in socket.sent
            )
        )
        socket.input.put_nowait(started("steer"))
        socket.input.put_nowait(
            {
                "type": "response.function_call_arguments.done",
                "response_id": "steer",
                "call_id": "steer-call",
                "name": "send_message",
                "arguments": json.dumps({"target": task_id, "message": "production"}),
            }
        )
        await eventually(lambda: runtime.streams[0].steered == ["production"])
        runtime.streams[0].finish.set()
        socket.input.put_nowait(done("steer"))
        await eventually(
            lambda: any(
                '"kind": "completed"'
                in json.dumps(e, ensure_ascii=False).replace('\\"', '"')
                for e in socket.sent
            )
        )
        # Final worker report is a separate context message, never another call output.
        assert (
            len([e for e in socket.sent if e.get("item", {}).get("call_id") == "call"])
            == 1
        )


async def test_unplayed_next_response_does_not_inherit_previous_playback(monkeypatch):
    audio = Audio()
    audio.drain.clear()
    async with running(monkeypatch, audio=audio) as (session, socket, _, _):
        socket.input.put_nowait(started("old"))
        socket.input.put_nowait(audio_event("old"))
        socket.input.put_nowait(done("old"))
        await eventually(lambda: bool(audio.written))
        socket.input.put_nowait(started("new"))
        socket.input.put_nowait(audio_event("new"))
        await eventually(lambda: "new" in session._playing_ids)
        await session.interrupt()
        await eventually(
            lambda: (
                len(
                    [
                        e
                        for e in socket.sent
                        if e["type"] == "conversation.item.truncate"
                    ]
                )
                == 2
            )
        )
        truncations = {
            e["item_id"]: e["audio_end_ms"]
            for e in socket.sent
            if e["type"] == "conversation.item.truncate"
        }
        assert truncations == {"item-old": 100, "item-new": 0}
        assert [
            e["response_id"] for e in socket.sent if e["type"] == "response.cancel"
        ] == ["new"]


async def test_rejected_request_does_not_retry_forever_and_text_can_resume(monkeypatch):
    async with running(monkeypatch) as (session, socket, _, observer):
        await session.submit_text("hello")
        await eventually(
            lambda: any(e["type"] == "response.create" for e in socket.sent)
        )
        request = next(e for e in socket.sent if e["type"] == "response.create")
        socket.input.put_nowait(
            {
                "type": "error",
                "error": {
                    "event_id": request["event_id"],
                    "message": "temporarily unavailable",
                },
            }
        )
        await eventually(lambda: session._awaiting_user and not session._requested)
        await asyncio.sleep(0.01)
        assert len([e for e in socket.sent if e["type"] == "response.create"]) == 1
        await session.submit_text("try again")
        await eventually(
            lambda: len([e for e in socket.sent if e["type"] == "response.create"]) == 2
        )


async def test_transcripts_invalid_tool_arguments_and_disconnect(monkeypatch):
    class DisconnectingSocket(Socket):
        async def __anext__(self):
            value = await self.input.get()
            if value is None:
                raise StopAsyncIteration
            return json.dumps(value)

    socket, adapter = DisconnectingSocket(), model()

    async def connect(url, **kwargs):
        socket.input.put_nowait({"type": "session.updated"})
        return socket

    monkeypatch.setattr(openai, "connect", connect)
    await adapter.start()
    for event in [
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "transcript": "hi",
        },
        {
            "type": "response.output_audio_transcript.done",
            "response_id": "r",
            "transcript": "hello",
        },
        {
            "type": "response.function_call_arguments.done",
            "call_id": "bad",
            "name": "lookup",
            "arguments": "{",
        },
        None,
    ]:
        socket.input.put_nowait(event)
    events = [event async for event in adapter.events()]
    assert [(e.kind, e.text) for e in events[:2]] == [
        ("transcript", "hi"),
        ("text", "hello"),
    ]
    assert events[2].kind == "tool_call" and events[2].error
    assert events[3].kind == "error" and events[3].fatal
    await adapter.close()
