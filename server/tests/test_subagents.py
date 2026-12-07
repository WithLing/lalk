"""Real Bumblehive sessions with a deterministic provider, no cloud or microphone."""

import asyncio
import json

import pytest
from bumblehive.protocols import ToolCall
from bumblehive.providers import ModelProvider, ModelResponse, manager
from lalk_server.subagents import SubagentSessions

from lalk import RealtimeSession
from lalk.realtime import BackgroundMessage, HistoryMessage
from tests.realtime.helpers import Audio, Model, Observer, eventually

pytestmark = pytest.mark.asyncio


def configuration(tmp_path):
    return {
        "provider": {"model": "synthetic", "api_key": "unused"},
        "agent": {"tool_names": [], "skill_names": []},
        "runtime": {"workspace": str(tmp_path)},
    }


async def test_parallel_steer_parent_message_and_persistent_continuation(
    monkeypatch, tmp_path
):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            calls.append(request.messages)
            text = str(request.messages)
            if "worker-question" not in text:
                entered.set()
                await release.wait()
                return ModelResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=[
                        ToolCall(
                            "question",
                            "send_message",
                            {
                                "target": "parent",
                                "message": "worker-question",
                                "request_reply": True,
                            },
                        )
                    ],
                )
            return ModelResponse(
                content="result " + ("Android" if "Android" in text else "beta")
            )

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    events, reports = [], []

    async def deliver(parent, message):
        reports.append((parent, message))
        return True

    service = SubagentSessions(tmp_path / "children", events.append, deliver)
    await service.configure(configuration(tmp_path))
    try:
        a = (await service.submit("parent", "A", "alpha"))["task_id"]
        b = (await service.submit("parent", "B", "beta"))["task_id"]
        await asyncio.wait_for(entered.wait(), 2)
        await service.send("parent", a, "Android")
        release.set()
        await eventually(lambda: not service.busy)
        assert service.children[a].result == "result Android"
        assert service.children[b].result == "result beta"
        assert any(m.request_reply and m.kind == "message" for _, m in reports)
        assert any(
            e["type"] == "worker.tool" and e["tool"]["state"] == "running"
            for e in events
        )
        assert "Android" in str(await service.history("parent", a))
        with pytest.raises(ValueError, match="Unknown"):
            await service.send("another-parent", a, "bad")
    finally:
        await service.close()
    restored = SubagentSessions(tmp_path / "children", events.append, deliver)
    await restored.configure(configuration(tmp_path))
    try:
        await restored.send("parent", a, "continue")
        await eventually(lambda: not restored.busy)
        history = str(await restored.history("parent", a))
        assert "Android" in history and "continue" in history
        assert restored.children[a].result == "result Android"
    finally:
        await restored.close()


async def test_voice_close_does_not_cancel_worker_and_report_survives_restart(
    monkeypatch, tmp_path
):
    entered, release = asyncio.Event(), asyncio.Event()

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            entered.set()
            await release.wait()
            return ModelResponse(content="saved-result")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    session = None

    async def deliver(parent, message):
        try:
            await session.post_background(message)
            return True
        except RuntimeError:
            return False

    service = SubagentSessions(tmp_path / "children", lambda _: None, deliver)
    await service.configure(configuration(tmp_path))
    audio, model, observer = Audio(), Model(), Observer()
    session = RealtimeSession(
        audio=audio, model=model, tools=service.tools("parent"), observers=[observer]
    )
    task = asyncio.create_task(session.run())
    await observer.ready.wait()
    child = (await service.submit("parent", "task", "slow"))["task_id"]
    await entered.wait()
    await session.stop()
    await task
    assert service.busy
    release.set()
    await eventually(lambda: not service.busy)
    assert service.children[child].status == "completed" and len(service.reports) == 1
    await service.close()
    restored = SubagentSessions(tmp_path / "children", lambda _: None, deliver)
    session = RealtimeSession(
        audio=Audio(), model=Model(), observers=[observer := Observer()]
    )
    task = asyncio.create_task(session.run())
    await observer.ready.wait()
    await restored.flush("parent")
    await eventually(
        lambda: any(kind == "background" for kind, _ in session._model.writes)
    )
    assert not restored.reports
    await session.stop()
    await task
    await restored.close()


async def test_history_initialization_is_silent_and_background_uses_public_entry():
    class HistoryModel(Model):
        async def append_history(self, message):
            return await self._append("history", message)

    model, observer = HistoryModel(), Observer()
    session = RealtimeSession(
        audio=Audio(),
        model=model,
        observers=[observer],
        history=[HistoryMessage("user", "previous")],
    )
    with pytest.raises(RuntimeError, match="not ready"):
        await session.post_background(BackgroundMessage("t", "r", "message", "early"))
    task = asyncio.create_task(session.run())
    await observer.ready.wait()
    assert model.writes[0][0] == "history" and not model.requests
    await session.post_background(BackgroundMessage("t", "r", "message", "progress"))
    await eventually(lambda: len(model.writes) == 2)
    assert not model.requests
    await session.post_background(
        BackgroundMessage("t", "r", "completed", "done", True)
    )
    await eventually(lambda: len(model.requests) == 1)
    await session.stop()
    await task


async def test_immediate_cancel_and_restart_do_not_reexecute(tmp_path):
    import json
    from unittest.mock import AsyncMock

    from lalk_server.subagents import Child

    async def deliver(parent, message):
        return False

    service = SubagentSessions(tmp_path, lambda _: None, deliver)
    service._runtime = AsyncMock()
    receipt = await service.submit("parent", "cancel now", "task")
    await service.cancel("parent", receipt["task_id"])
    assert service.children[receipt["task_id"]].status == "cancelled"
    service._runtime.stream.assert_not_called()
    service.children["old"] = Child("old", "parent", "interrupted run", "running")
    await service._save()
    await service.close()
    restored = SubagentSessions(tmp_path, lambda _: None, deliver)
    assert restored.children["old"].status == "interrupted"
    assert not restored.busy and not restored._executions
    assert json.loads((tmp_path / "tasks.json").read_text())["children"]


async def test_router_reuses_read_tools_and_worker_can_write(monkeypatch, tmp_path):
    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            if not any(m.get("role") == "tool" for m in request.messages):
                return ModelResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=[
                        ToolCall(
                            "write",
                            "write_file",
                            {
                                "path": "worker-output.txt",
                                "content": "worker wrote this",
                            },
                        )
                    ],
                )
            return ModelResponse(content="file written")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)

    async def deliver(parent, message):
        return True

    service = SubagentSessions(tmp_path / "children", lambda _: None, deliver)
    cfg = configuration(tmp_path)
    cfg["agent"].pop("tool_names")
    await service.configure(cfg)
    try:
        tools = {t.name: t for t in service.tools("parent")}
        assert set(tools) == {
            "sub_agent",
            "send_message",
            "read_file",
            "list_dir",
            "find_files",
            "grep",
        }
        source = service._runtime.tools.get_tool("read_file")
        assert tools["read_file"].parameters == source.parameters
        assert tools["read_file"].description == source.description
        (tmp_path / "input.txt").write_text("router can read this")
        assert "router can read this" in str(
            await tools["read_file"].handler(path="input.txt")
        )
        assert "input.txt" in str(await tools["list_dir"].handler(path="."))
        with pytest.raises(RuntimeError):
            await tools["read_file"].handler(unexpected=True)
        task = (await tools["sub_agent"].handler(title="write", task="write a file"))[
            "task_id"
        ]
        await eventually(lambda: not service.busy)
        assert service.children[task].status == "completed"
        assert (tmp_path / "worker-output.txt").read_text() == "worker wrote this"
        assert any(
            tool["state"] == "succeeded"
            for tool in service.children[task].tools.values()
        )
        assert "write_file" in str(await service.history("parent", task))
        await service.configure(
            {**cfg, "agent": {"tool_names": ["list_dir"], "skill_names": []}}
        )
        assert {t.name for t in service.tools("parent")} == {
            "sub_agent",
            "send_message",
            "list_dir",
        }
    finally:
        await service.close()


async def test_stream_is_coalesced_and_legacy_trace_is_removed(monkeypatch, tmp_path):
    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            return ModelResponse(content="x" * 1000)

        async def generate_stream(self, request, *, callbacks=None):
            # One real stream with many tokens, not a retained event history.
            await asyncio.sleep(0.12)
            for _ in range(1000):
                await callbacks.on_content_delta("x")
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    events = []

    async def deliver(parent, message):
        return True

    service = SubagentSessions(tmp_path / "children", events.append, deliver)
    await service.configure(configuration(tmp_path))
    try:
        task = (await service.submit("parent", "stream", "write"))["task_id"]
        await eventually(lambda: not service.busy)
        assert service.children[task].result == "x" * 1000
        text_events = [e for e in events if e["type"] == "worker.text" and e["delta"]]
        assert 0 < len(text_events) < 20
        assert "".join(e["delta"] for e in text_events) == "x" * 1000
        assert all(e["type"] != "worker.event" for e in events)
        history = await service.history("parent", task)
        assert any(m.get("content") == "x" * 1000 for m in history)
        path = tmp_path / "children" / "tasks.json"
        stored = json.loads(path.read_text())
        child = stored["children"][0]
        assert "trace" not in child and "live_text" not in child
    finally:
        await service.close()

    # Old installations keep the normal conversation and compact tool details,
    # while removing thousands of redundant raw events on the next startup.
    child["trace"] = [
        {"kind": "model.stream.content_delta", "payload": {"delta": "x"}}
        for _ in range(1000)
    ] + [
        {
            "kind": "tool.call.started",
            "run_id": "old",
            "payload": {
                "tool_call": {
                    "call_id": "c",
                    "name": "read_file",
                    "arguments": {"path": "a"},
                }
            },
        },
        {
            "kind": "tool.call.finished",
            "run_id": "old",
            "payload": {
                "tool_result": {"tool_call_id": "c", "content": "large output"},
                "ok": True,
                "duration_s": 0.2,
            },
        },
    ]
    path.write_text(json.dumps(stored))
    restored = SubagentSessions(tmp_path / "children", events.append, deliver)
    await restored.compact_legacy_storage()
    compact = json.loads(path.read_text())["children"][0]
    assert "trace" not in compact and "live_text" not in compact
    assert compact["tools"]["c"]["state"] == "succeeded"
    assert compact["tools"]["c"]["elapsed_ms"] == 200
    assert "content" not in compact["tools"]["c"]
    assert await restored.history("parent", task) == history
    assert "trace" not in restored.snapshot("parent")[0]
    await restored.close()


async def test_worker_streams_text_and_tool_generation_before_execution(
    monkeypatch, tmp_path
):
    generated, release = asyncio.Event(), asyncio.Event()

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            raise AssertionError("Expected streaming")

        async def generate_stream(self, request, *, callbacks=None):
            if any(m.get("role") == "tool" for m in request.messages):
                await callbacks.on_content_delta("done")
                return ModelResponse(content="done")
            await callbacks.on_content_delta("Writing the file.")
            await callbacks.on_tool_call_delta({
                "index": 0, "name": "write_file", "call_id": "write",
                "arguments_delta": '{"path":"generated.txt","content":"',
            })
            generated.set()
            await release.wait()
            return ModelResponse(
                content="Writing the file.", finish_reason="tool_calls",
                tool_calls=[ToolCall("write", "write_file", {
                    "path": str(tmp_path / "generated.txt"), "content": "verified",
                })],
            )

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    events = []

    async def deliver(parent, message):
        return True

    from lalk_server.protocol import RuntimeView
    view = RuntimeView("idle")

    def publish(event):
        events.append(event)
        view.worker_event(event)

    service = SubagentSessions(tmp_path / "children", publish, deliver)
    config = configuration(tmp_path)
    config["agent"]["tool_names"] = ["write_file"]
    await service.configure(config)
    try:
        task = (await service.submit("parent", "write", "Write a test file"))["task_id"]
        await asyncio.wait_for(generated.wait(), 2)
        await eventually(
            lambda: service.children[task].activity.get("phase") == "generating_tool"
        )
        assert service.busy and not (tmp_path / "generated.txt").exists()
        assert any(
            e["type"] == "worker.text" and e.get("delta") == "Writing the file."
            for e in events
        )
        progress = service.children[task].activity
        assert progress["tool"] == "write_file" and progress["characters"] > 0
        assert view.snapshot()["workers"][0]["activity"] == progress
        assert not any(e["type"] == "worker.tool" for e in events)
        release.set()
        await eventually(lambda: not service.busy)
        assert (tmp_path / "generated.txt").read_text() == "verified"
        assert service.children[task].status == "completed"
        assert not service.children[task].activity
        assert any(
            e["type"] == "worker.activity"
            and e["activity"]["phase"] == "running_tool"
            for e in events
        )
    finally:
        release.set()
        await service.close()


async def test_delete_conversation_stops_worker_and_removes_only_its_records(
    monkeypatch, tmp_path
):
    from bumblehive.session.manager import SessionManager
    from lalk_server.subagents import Child

    entered = asyncio.Event()

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            entered.set()
            await asyncio.Event().wait()

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)

    async def deliver(parent, message):
        return False

    directory = tmp_path / "workers"
    service = SubagentSessions(directory, lambda _: None, deliver)
    await service.configure(configuration(tmp_path))
    artifact = tmp_path / "result.txt"
    artifact.write_text("keep generated file")
    try:
        task_id = (await service.submit("old", "running", "work"))["task_id"]
        await asyncio.wait_for(entered.wait(), 2)
        sessions = service._runtime.sessions
        assert sessions.get_history(await sessions.get(task_id))
        service.children["other"] = Child("other", "other-parent", "keep")
        await sessions.append_user(await sessions.get("other"), "keep history")
        service.reports = [
            {"parent_id": "old", "message": {}},
            {"parent_id": "other-parent", "message": {}},
        ]

        await service.delete_conversation("old")

        assert not service.busy
        assert task_id not in service._executions
        assert sessions.get_history(await sessions.get(task_id)) == []
        restored = SubagentSessions(directory, lambda _: None, deliver)
        assert set(restored.children) == {"other"}
        assert restored.reports == [{"parent_id": "other-parent", "message": {}}]
        persisted = SessionManager(directory / "sessions")
        assert persisted.get_history(await persisted.get(task_id)) == []
        other_history = persisted.get_history(await persisted.get("other"))
        assert "keep history" in str(other_history)
        assert artifact.read_text() == "keep generated file"
    finally:
        await service.close()
