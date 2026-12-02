"""Drive the real Qwen adapter and session together with wire-protocol events."""

import asyncio
import base64

import pytest

from lalk import RealtimeSession
from lalk.audio import AudioChunk
from lalk.observability import RealtimeResponseEvent, TranscriptEvent
from lalk.realtime import QwenRealtime, Tool, qwen
from tests.realtime.helpers import Audio, Observer, eventually
from tests.realtime.test_qwen import Socket

pytestmark = pytest.mark.asyncio


async def test_wire_handshake_audio_tool_early_dispatch_and_reply_order(monkeypatch):
    socket, audio, observer = Socket(), Audio(), Observer()
    calls = []

    async def connect(url, **kwargs):
        return socket

    async def lookup(value):
        calls.append(value)
        return {"answer": 42}

    monkeypatch.setattr(qwen, "connect", connect)
    model = QwenRealtime(api_key="synthetic")
    session = RealtimeSession(
        audio=audio,
        model=model,
        observers=[observer],
        tools=[
            Tool(
                "lookup",
                "lookup",
                {
                    "type": "object",
                    "properties": {"value": {"type": "integer"}},
                    "required": ["value"],
                },
                lookup,
            )
        ],
    )
    run = asyncio.create_task(session.run())
    try:
        await eventually(lambda: bool(socket.sent))
        socket.input.put_nowait({"type": "session.created"})
        await asyncio.sleep(0.01)
        assert not audio.started and not observer.ready.is_set()
        socket.input.put_nowait({"type": "session.updated"})
        await asyncio.wait_for(observer.ready.wait(), 1)
        pcm = b"\x01\0" * 320
        audio.input.put_nowait(AudioChunk(pcm, audio.input_format))
        await eventually(
            lambda: any(e["type"] == "input_audio_buffer.append" for e in socket.sent)
        )
        sent_audio = next(
            e for e in socket.sent if e["type"] == "input_audio_buffer.append"
        )
        assert base64.b64decode(sent_audio["audio"]) == pcm
        for event in (
            {"type": "input_audio_buffer.speech_started"},
            {"type": "input_audio_buffer.speech_stopped"},
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "lookup 6",
            },
            {"type": "response.created", "response": {"id": "tool"}},
            {
                "type": "response.output_item.added",
                "response_id": "tool",
                "item": {"type": "function_call", "call_id": "call", "name": "lookup"},
            },
            {
                "type": "response.function_call_arguments.delta",
                "response_id": "tool",
                "call_id": "call",
                "delta": '{"value":',
            },
        ):
            socket.input.put_nowait(event)
        await eventually(lambda: session._active == "tool")
        assert not calls
        socket.input.put_nowait(
            {
                "type": "response.function_call_arguments.done",
                "response_id": "tool",
                "call_id": "call",
                "arguments": '{"value":6}',
            }
        )
        await eventually(lambda: calls == [6])
        await eventually(
            lambda: any(e["type"] == "conversation.item.create" for e in socket.sent)
        )
        assert not any(e["type"] == "response.create" for e in socket.sent)
        result_event = next(
            e for e in socket.sent if e["type"] == "conversation.item.create"
        )
        assert result_event["item"]["type"] == "function_call_output"
        assert result_event["item"]["call_id"] == "call"
        socket.input.put_nowait(
            {
                "type": "conversation.item.created",
                "item": {"id": result_event["item"]["id"]},
            }
        )
        socket.input.put_nowait(
            {"type": "response.done", "response": {"id": "tool", "status": "completed"}}
        )
        await eventually(
            lambda: any(e["type"] == "response.create" for e in socket.sent)
        )
        assert [
            e["type"]
            for e in socket.sent
            if e["type"] in ("conversation.item.create", "response.create")
        ] == ["conversation.item.create", "response.create"]
        output = b"\x02\0" * 240
        for event in (
            {"type": "response.created", "response": {"id": "answer"}},
            {
                "type": "response.audio.delta",
                "response_id": "answer",
                "delta": base64.b64encode(output).decode(),
            },
            {
                "type": "response.audio_transcript.done",
                "response_id": "answer",
                "transcript": "42",
            },
            {
                "type": "response.done",
                "response": {"id": "answer", "status": "completed"},
            },
        ):
            socket.input.put_nowait(event)
        await eventually(
            lambda: session._consumed == 1
            and not session._active
            and not session._playing_ids
            and any(
                isinstance(e, RealtimeResponseEvent) and e.text == "42"
                for e in observer.events
            )
        )
        assert b"".join(c.data for c in audio.written) == output
        assert any(
            isinstance(e, TranscriptEvent) and e.text == "lookup 6"
            for e in observer.events
        )
        assert any(
            isinstance(e, RealtimeResponseEvent) and e.text == "42"
            for e in observer.events
        )
        assert len([e for e in socket.sent if e["type"] == "response.create"]) == 1
    finally:
        await session.stop()
        await run
    assert socket.closed and audio.closed


async def test_configuration_ack_timeout_closes_socket(monkeypatch):
    socket = Socket()

    async def connect(url, **kwargs):
        return socket

    monkeypatch.setattr(qwen, "connect", connect)
    model = QwenRealtime(api_key="synthetic", connect_timeout=0.02)
    with pytest.raises(TimeoutError):
        await model.start()
    assert socket.closed


@pytest.mark.parametrize("arguments", ["[]", '"string"', "null"])
async def test_nonobject_tool_arguments_are_errors_not_partial_calls(arguments):
    model = QwenRealtime(api_key="synthetic")
    model._handle(
        {
            "type": "response.function_call_arguments.done",
            "call_id": "bad",
            "name": "lookup",
            "arguments": arguments,
        }
    )
    event = await model._queue.get()
    assert event.kind == "tool_call" and event.error and event.arguments is None
