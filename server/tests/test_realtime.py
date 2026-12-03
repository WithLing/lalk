from unittest.mock import AsyncMock

import lalk_server.runtime as runtime_module
import pytest
from lalk_server.config import AppConfig, save_config
from lalk_server.history import load_history
from lalk_server.runtime import CommandError, RuntimeController
from lalk_server.subagents import Child

from lalk.observability import (
    PlaybackEvent,
    PlaybackState,
    RealtimeResponseEvent,
    SessionEvent,
    SessionState,
    SpeechEvent,
    SpeechState,
    TranscriptEvent,
)
from lalk.realtime import BackgroundMessage, RealtimeEvent
from tests.realtime.helpers import Audio, Model, eventually

pytestmark = pytest.mark.asyncio


def config(config_data):
    return AppConfig.model_validate(
        {
            **config_data,
            "mode": "realtime",
            "asr": None,
            "tts": None,
            "realtime": {"provider": "qwen", "api_key": "test", "model": "test-model"},
        }
    )


async def test_controller_realtime_controls_history_and_restart(
    monkeypatch, tmp_path, config_data
):
    path = tmp_path / "config.json"
    await save_config(path, config(config_data))
    models = []

    class HistoryModel(Model):
        async def append_history(self, message):
            return await self._append("history", message)

    def make_model(**kwargs):
        model = HistoryModel()
        models.append(model)
        assert kwargs["proxy"] is None
        return model

    monkeypatch.setattr(runtime_module, "QwenRealtime", make_model)
    monkeypatch.setattr(runtime_module, "LocalAudio", lambda **kwargs: Audio())
    controller = RuntimeController(path)
    monkeypatch.setattr(controller.subagents, "configure", AsyncMock())
    await controller.start()
    await eventually(lambda: controller.view.runtime_state == "running")
    parent = controller._message_history.conversation_id
    try:
        await controller.submit_text("question")
        await eventually(lambda: bool(models[0].requests))
        models[0].queue.put_nowait(
            RealtimeEvent(kind="response_started", response_id="r")
        )
        models[0].queue.put_nowait(
            RealtimeEvent(kind="text", response_id="r", text="answer")
        )
        models[0].queue.put_nowait(
            RealtimeEvent(kind="response_done", response_id="r", status="completed")
        )
        await eventually(lambda: len(controller._realtime_messages) == 2)
        assert controller.view.turns[-1]["user_text"] == "question"
        assert await controller._deliver_report(
            parent, BackgroundMessage("t", "r", "message", "progress")
        )
        assert not await controller._deliver_report(
            "other", BackgroundMessage("t", "r", "message", "wrong")
        )
        with pytest.raises(CommandError, match="管道模式"):
            await controller.answer_proactive("not-supported")
        await controller.interrupt()
        await controller.stop()
        assert models[0].closed
        assert len(load_history(path.parent / "history.json").realtime_messages) == 3
        await controller.start()
        await eventually(lambda: controller.view.runtime_state == "running")
        restored = [message for kind, message in models[1].writes if kind == "history"]
        assert len(restored) == 4
        assert '"kind": "session_context"' in restored[-1].content
        assert not models[1].requests
        new_parent = await controller.new_conversation()
        assert new_parent != parent and not controller._realtime_messages
    finally:
        await controller.close()


@pytest.mark.parametrize("stop", [False, True])
async def test_late_transcript_order_and_original_reply_survive_interruption(
    tmp_path, config_data, stop
):
    path = tmp_path / "config.json"
    await save_config(path, config(config_data))
    controller = RuntimeController(path)
    controller.view.realtime_mode = True
    sid = "rt"
    await controller.on_event(SessionEvent(session_id=sid, state=SessionState.STARTING))
    await controller.on_event(SpeechEvent(session_id=sid, state=SpeechState.STOPPED))
    await controller.on_event(
        RealtimeResponseEvent(session_id=sid, response_id="r", kind="started")
    )
    await controller.on_event(
        RealtimeResponseEvent(
            session_id=sid, response_id="r", kind="text", text="long answer"
        )
    )
    await controller.on_event(
        RealtimeResponseEvent(
            session_id=sid, response_id="r", kind="done", status="completed"
        )
    )
    await controller.on_event(
        TranscriptEvent(session_id=sid, text="late question", is_final=True)
    )
    await controller.on_event(
        PlaybackEvent(session_id=sid, turn_id=1, state=PlaybackState.STARTED)
    )
    await controller.on_event(
        SessionEvent(session_id=sid, state=SessionState.STOPPING)
        if stop
        else PlaybackEvent(session_id=sid, turn_id=1, state=PlaybackState.INTERRUPTED)
    )
    stored = load_history(path.parent / "history.json")
    assert stored.realtime_messages[0] == {"role": "user", "content": "late question"}
    assert stored.realtime_messages[1] == {
        "role": "assistant",
        "content": "long answer",
    }
    assert stored.turns[0]["state"] == "interrupted"
    assert stored.turns[0]["user_text"] == "late question"
    restored = RuntimeController(path)
    assert restored._realtime_messages == stored.realtime_messages
    await controller.close()
    await restored.close()


async def test_tool_execution_receipt_is_persisted_for_reconnection(
    tmp_path, config_data
):
    import json

    from lalk.observability import ToolCallFinishedEvent, ToolCallStartedEvent

    path = tmp_path / "config.json"
    await save_config(path, config(config_data))
    controller = RuntimeController(path)
    controller.view.realtime_mode = True
    await controller.on_event(SessionEvent(session_id="s", state=SessionState.STARTING))
    await controller.on_event(
        RealtimeResponseEvent(session_id="s", response_id="r", kind="started")
    )
    await controller.on_event(
        ToolCallStartedEvent(
            session_id="s",
            turn_id=1,
            call_id="c",
            name="sub_agent",
            arguments={"task": "read file"},
        )
    )
    await controller.on_event(
        ToolCallFinishedEvent(
            session_id="s",
            turn_id=1,
            call_id="c",
            name="sub_agent",
            result=json.dumps({"status": "pending", "task_id": "original"}),
            succeeded=True,
            elapsed_ms=1,
        )
    )
    restored = RuntimeController(path)
    record = restored._realtime_messages[-1]
    assert record["role"] == "user"
    payload = json.loads(record["content"].split("\n", 1)[1])
    assert payload["kind"] == "tool_execution" and payload["name"] == "sub_agent"
    assert json.loads(payload["result"])["task_id"] == "original"
    await controller.close()
    await restored.close()


async def test_restart_restores_full_history_and_delivers_only_pending_reports(
    monkeypatch, tmp_path, config_data
):
    path = tmp_path / "config.json"
    await save_config(path, config(config_data))
    models = []

    class HistoryModel(Model):
        async def append_history(self, message):
            return await self._append("history", message)

    def make_model(**kwargs):
        model = HistoryModel()
        models.append(model)
        return model

    monkeypatch.setattr(runtime_module, "QwenRealtime", make_model)
    monkeypatch.setattr(runtime_module, "LocalAudio", lambda **kwargs: Audio())
    original = RuntimeController(path)
    history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"message-{i}"}
        for i in range(82)
    ]
    original._realtime_messages = list(history)
    child = Child(
        "task-1",
        original.conversation_id,
        "read file",
        status="completed",
        run_id="run-1",
        result="OFFLINE_RESULT",
    )
    original.subagents.children[child.task_id] = child
    await original._save_history()
    await original.subagents._report(child, "completed", child.result, True)
    assert len(original.subagents.reports) == 1
    await original.close()

    # First restart: replay all old messages, then deliver the offline result once.
    controller = RuntimeController(path)
    monkeypatch.setattr(controller.subagents, "configure", AsyncMock())
    try:
        await controller.start()
        await eventually(lambda: not controller.subagents.reports)
        await eventually(
            lambda: any(kind == "background" for kind, _ in models[0].writes)
        )
        restored = [m for kind, m in models[0].writes if kind == "history"]
        assert [
            {"role": m.role, "content": m.content} for m in restored[:-1]
        ] == history
        assert "OFFLINE_RESULT" not in restored[-1].content
        assert '"tasks"' not in restored[-1].content
        background = [m for kind, m in models[0].writes if kind == "background"]
        assert len(background) == 1 and background[0].content == child.result
        assert models[0].writes[-1][0] == "background"
        await controller.subagents.flush(controller.conversation_id)
        assert len(controller._realtime_messages) == len(history) + 1
    finally:
        await controller.close()

    # Next restart: that result comes from history, not another report or snapshot.
    controller = RuntimeController(path)
    monkeypatch.setattr(controller.subagents, "configure", AsyncMock())
    try:
        await controller.start()
        await eventually(lambda: controller.view.runtime_state == "running")
        await controller.subagents.flush(controller.conversation_id)
        restored = [m for kind, m in models[1].writes if kind == "history"]
        assert len(restored) == len(history) + 2  # report plus environment context
        assert sum("OFFLINE_RESULT" in m.content for m in restored) == 1
        assert not any(kind == "background" for kind, _ in models[1].writes)
        assert not models[1].requests  # history restoration is silent
    finally:
        await controller.close()


@pytest.mark.parametrize("status", ["completed", "cancelled"])
async def test_realtime_text_updates_memory_until_response_done(
    monkeypatch, tmp_path, config_data, status
):
    path = tmp_path / "config.json"
    await save_config(path, config(config_data))
    controller = RuntimeController(path)
    controller.view.realtime_mode = True
    save = AsyncMock(wraps=controller._save_history)
    monkeypatch.setattr(controller, "_save_history", save)
    await controller.on_event(
        RealtimeResponseEvent(session_id="s", response_id="r", kind="started")
    )
    for _ in range(100):
        await controller.on_event(
            RealtimeResponseEvent(
                session_id="s", response_id="r", kind="text", text="字"
            )
        )
    assert save.await_count == 0
    assert controller._realtime_response_text["r"] == "字" * 100
    assert controller.view.turns[0]["assistant"]["parts"] == [
        {"type": "text", "text": "字" * 100}
    ]
    await controller.on_event(
        RealtimeResponseEvent(
            session_id="s", response_id="r", kind="done", status=status
        )
    )
    assert save.await_count == 1
    stored = load_history(path.parent / "history.json")
    assert stored.realtime_messages == [{"role": "assistant", "content": "字" * 100}]
    assert stored.turns[0]["state"] == (
        "completed" if status == "completed" else "interrupted"
    )
    restored = RuntimeController(path)
    assert restored._realtime_messages == stored.realtime_messages
    await controller.close()
    await restored.close()
