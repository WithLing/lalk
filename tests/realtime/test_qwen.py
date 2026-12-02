import asyncio
import json

import pytest

from lalk.realtime import BackgroundMessage, QwenRealtime, Tool, qwen
from tests.realtime.helpers import eventually

pytestmark = pytest.mark.asyncio


class Socket:
    def __init__(self):
        self.input = asyncio.Queue()
        self.sent = []
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.input.get())

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "speech_settings",
    [
        {},
        {
            "voice": "existing-cloned-voice-id",
            "speech_rate": 1.1,
            "enable_speech_emotion": False,
            "output_language": "zh",
        },
    ],
)
async def test_handshake_waits_for_settings_ack_and_preserves_existing_url_query(
    monkeypatch,
    speech_settings,
):
    socket, urls = Socket(), []

    async def connect(url, **kwargs):
        urls.append(url)
        assert kwargs["additional_headers"] == {"Authorization": "Bearer test"}
        return socket

    monkeypatch.setattr(qwen, "connect", connect)
    model = QwenRealtime(
        api_key="test",
        url="wss://example.test/api?region=beijing",
        **speech_settings,
    )

    async def handler():
        return "ok"

    start = asyncio.create_task(model.start(tools=[Tool("test", "test", {}, handler)]))
    await eventually(lambda: bool(socket.sent))
    assert not start.done()
    assert "region=beijing" in urls[0] and "model=qwen-audio" in urls[0]
    socket.input.put_nowait({"type": "session.created"})
    await asyncio.sleep(0)
    assert not start.done()
    socket.input.put_nowait({"type": "session.updated"})
    await start
    settings = socket.sent[0]["session"]
    assert settings["tools"][0]["function"]["name"] == "test"
    assert settings["voice"] == speech_settings.get("voice", "longanqian_v3.1")
    assert settings["speech_rate"] == speech_settings.get("speech_rate", 1.0)
    assert settings["enable_speech_emotion"] is speech_settings.get(
        "enable_speech_emotion",
        True,
    )
    if speech_settings:
        assert settings["output_audio"] == {"language": "zh"}
    else:
        assert "output_audio" not in settings
    await model.close()
    assert socket.closed


async def test_context_watermark_uses_confirmation_not_local_send():
    model = QwenRealtime(api_key="test")
    socket = Socket()
    model._ws = socket
    seq = await model.append_background_message(
        BackgroundMessage("task", "run", "completed", "done", True)
    )
    item = socket.sent[-1]["item"]
    assert item["role"] == "user" and seq == 1
    assert len(socket.sent) == 1  # append never starts generation
    model._handle({"type": "response.created", "response": {"id": "before-ack"}})
    assert (await model._queue.get()).context_seq == 0
    model._handle({"type": "conversation.item.created", "item": {"id": item["id"]}})
    model._handle({"type": "response.created", "response": {"id": "after-ack"}})
    assert (await model._queue.get()).context_seq == 1
    await model.close()


async def test_complete_function_arguments_dispatch_before_response_done():
    model = QwenRealtime(api_key="test")
    model._handle(
        {
            "type": "response.output_item.added",
            "item": {
                "type": "function_call",
                "call_id": "c",
                "name": "lookup",
            },
        }
    )
    model._handle({"type": "response.function_call_arguments.delta", "delta": '{"x":'})
    assert model._queue.empty()
    model._handle(
        {
            "type": "response.function_call_arguments.done",
            "call_id": "c",
            "arguments": '{"x":1}',
        }
    )
    event = await model._queue.get()
    assert event.name == "lookup" and event.arguments == {"x": 1}
    model._handle(
        {
            "type": "response.function_call_arguments.done",
            "call_id": "bad",
            "name": "lookup",
            "arguments": "{",
        }
    )
    assert (await model._queue.get()).error


async def test_interrupt_does_not_clear_input_or_cancel_newer_response():
    model = QwenRealtime(api_key="test")
    socket = Socket()
    model._ws = socket
    model._handle({"type": "response.created", "response": {"id": "new"}})
    await model.interrupt(response_id="old")
    assert not socket.sent
    await model.interrupt(response_id="new", played_ms=100)
    assert [e["type"] for e in socket.sent] == ["response.cancel"]
    assert "response_id" not in socket.sent[0]  # not a documented Qwen parameter
    await model.close()


async def test_tool_result_and_response_are_separate_and_errors_are_correlated():
    model = QwenRealtime(api_key="test")
    socket = Socket()
    model._ws = socket
    await model.send_tool_result("call", {"status": "pending", "task_id": "task"})
    assert [e["type"] for e in socket.sent] == ["conversation.item.create"]
    await model.request_response(request_id="request")
    model._handle(
        {
            "type": "error",
            "error": {
                "event_id": "request",
                "param": "response.create",
                "message": "response in progress",
            },
        }
    )
    event = await model._queue.get()
    assert (
        event.kind == "response_rejected" and event.status == "busy" and not event.fatal
    )
    await model.close()


async def test_startup_error_releases_socket(monkeypatch):
    socket = Socket()

    async def connect(url, **kwargs):
        socket.input.put_nowait(
            {"type": "error", "error": {"message": "invalid voice"}}
        )
        return socket

    monkeypatch.setattr(qwen, "connect", connect)
    model = QwenRealtime(api_key="test")
    with pytest.raises(RuntimeError, match="invalid voice"):
        await model.start()
    assert socket.closed


async def test_remote_disconnect_is_fatal_and_ends_event_stream(monkeypatch):
    class DisconnectingSocket(Socket):
        async def __anext__(self):
            event = await self.input.get()
            if event is None:
                raise StopAsyncIteration
            return json.dumps(event)

    socket = DisconnectingSocket()

    async def connect(url, **kwargs):
        socket.input.put_nowait({"type": "session.updated"})
        return socket

    monkeypatch.setattr(qwen, "connect", connect)
    model = QwenRealtime(api_key="test")
    await model.start()
    socket.input.put_nowait(None)
    events = [event async for event in model.events()]
    assert len(events) == 1 and events[0].kind == "error" and events[0].fatal
    await model.close()
    assert socket.closed


@pytest.mark.parametrize("provider", ["qwen", "openai"])
async def test_history_roles_append_without_requesting_reply(provider):
    from lalk.realtime import HistoryMessage, OpenAIRealtime

    model = (
        QwenRealtime(api_key="test")
        if provider == "qwen"
        else OpenAIRealtime(api_key="test", model="test")
    )
    socket = Socket()
    model._ws = socket
    for role in ("user", "assistant", "system"):
        await model.append_history(HistoryMessage(role, "previous"))
    assert [m["item"]["role"] for m in socket.sent] == ["user", "assistant", "system"]
    assert [m["item"]["content"][0]["type"] for m in socket.sent] == [
        "input_text",
        "output_text",
        "input_text",
    ]
    assert all(m["type"] == "conversation.item.create" for m in socket.sent)
    await model.close()
