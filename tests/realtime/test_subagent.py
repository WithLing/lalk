import asyncio
from types import SimpleNamespace

import bumblehive
import pytest
from bumblehive.agent import AgentRunResult
from bumblehive.protocols import normalize_user_message
from bumblehive.tools import ToolManager

from lalk.agent import SubAgentTool
from tests.realtime.helpers import eventually

pytestmark = pytest.mark.asyncio


class Stream:
    def __init__(self, runtime, messages, history):
        self.runtime = runtime
        self.messages = list(messages)
        self.history = history
        self.steered = []
        self.pending = []
        self.closed = False
        self.finish = asyncio.Event()
        self.started = asyncio.Event()
        self.parent = None
        self.fail = False

    def steer(self, message):
        if self.closed:
            raise RuntimeError("closed")
        self.steered.extend(m["content"] for m in normalize_user_message(message))

    def take_pending(self):
        assert self.closed
        result, self.pending = self.pending, []
        return result

    async def aclose(self):
        self.closed = True

    def __aiter__(self):
        return self.iterate()

    async def iterate(self):
        self.started.set()
        tool = self.runtime.tools.get_tool("send_message")
        self.parent = await tool.execute(
            target="parent", message=self.messages[0]["content"], request_reply=True
        )
        await self.finish.wait()
        if self.fail:
            raise RuntimeError("worker failed")
        if False:
            yield None
        self.closed = True

    async def result(self):
        return AgentRunResult(
            final_content="done",
            messages=[
                *self.history.get_history(),
                *self.messages,
                *[{"role": "user", "content": m} for m in self.steered],
                {"role": "assistant", "content": "done"},
            ],
            usage={},
            tools_used=[],
        )


class Runtime:
    def __init__(self):
        self.tools = ToolManager()
        self.config = SimpleNamespace(
            agent=SimpleNamespace(tool_names=(), instructions="")
        )
        self.streams = []

    def stream(self, messages, *, history, config):
        assert config["agent"]["tool_names"] == ["send_message"]
        stream = Stream(self, messages, history)
        self.streams.append(stream)
        return stream


async def test_parallel_workers_parent_routing_steer_and_history_continuation():
    runtime, messages = Runtime(), []
    component = SubAgentTool(runtime)
    component.bind(messages.append)
    try:
        a, b = await component.submit("A"), await component.submit("B")
        assert a["status"] == "pending"
        await eventually(lambda: len(runtime.streams) == 2)
        await eventually(lambda: len([m for m in messages if m.kind == "message"]) == 2)
        reports = {m.content: m.task_id for m in messages if m.kind == "message"}
        assert reports == {"A": a["task_id"], "B": b["task_id"]}
        await component.send_message(a["task_id"], "Android only")
        assert runtime.streams[0].steered == ["Android only"]
        assert runtime.streams[1].steered == []
        for stream in runtime.streams:
            stream.finish.set()
        await eventually(
            lambda: len([m for m in messages if m.kind == "completed"]) == 2
        )
        await component.send_message(a["task_id"], "continue")
        await eventually(lambda: len(runtime.streams) == 3)
        texts = [m["content"] for m in runtime.streams[2].history.get_history()]
        assert "Android only" in texts and "B" not in texts
        assert runtime.streams[2].messages == [{"role": "user", "content": "continue"}]
        with pytest.raises(ValueError, match="Unknown"):
            await component.send_message("another-session", "hello")
    finally:
        await component.close()
    assert runtime.tools.get_tool("send_message") is None
    assert all(s.closed for s in runtime.streams)


async def test_closing_stream_pending_input_and_new_message_are_consumed_once():
    runtime, messages = Runtime(), []
    component = SubAgentTool(runtime)
    component.bind(messages.append)
    try:
        task_id = (await component.submit("task"))["task_id"]
        await eventually(lambda: len(runtime.streams) == 1)
        first = runtime.streams[0]
        first.pending = [{"role": "user", "content": "unconsumed"}]
        first.closed = True
        await component.send_message(task_id, "new message")
        first.finish.set()
        await eventually(lambda: len(runtime.streams) == 2)
        second = runtime.streams[1]
        assert [m["content"] for m in second.messages] + second.steered == [
            "unconsumed",
            "new message",
        ]
        runtime.streams[1].finish.set()
        await eventually(
            lambda: len([m for m in messages if m.kind == "completed"]) == 2
        )
        assert len({m.run_id for m in messages if m.kind == "completed"}) == 2
    finally:
        await component.close()


async def test_worker_failure_reports_and_component_does_not_own_runtime():
    runtime, messages = Runtime(), []
    component = SubAgentTool(runtime)
    component.bind(messages.append)
    await component.submit("fail")
    await eventually(lambda: bool(runtime.streams))
    runtime.streams[0].fail = True
    runtime.streams[0].finish.set()
    await eventually(lambda: any(m.kind == "failed" for m in messages))
    assert next(m for m in messages if m.kind == "failed").request_reply
    await component.close()


async def test_existing_tool_not_overwritten_or_removed():
    runtime = Runtime()

    @runtime.tools.tool(name="send_message", description="existing")
    async def existing(message: str):
        return message

    original = runtime.tools.get_tool("send_message")
    component = SubAgentTool(runtime)
    with pytest.raises(ValueError, match="already"):
        component.bind(lambda _: None)
    await component.close()
    assert runtime.tools.get_tool("send_message") is original


async def test_real_bumblehive_agent_loop_uses_parent_tool_and_retains_history(
    monkeypatch, tmp_path
):
    from bumblehive.protocols import ToolCall
    from bumblehive.providers import ModelProvider, ModelResponse, manager

    class Provider(ModelProvider):
        async def generate(self, request):
            if request.messages[-1]["role"] == "tool":
                return ModelResponse(content="Need Android version")
            return ModelResponse(
                content="",
                finish_reason="tool_calls",
                tool_calls=[
                    ToolCall(
                        "parent-call",
                        "send_message",
                        {
                            "target": "parent",
                            "message": "Which Android version?",
                            "request_reply": True,
                        },
                    ),
                ],
            )

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    async with bumblehive.from_config(
        {
            "provider": {"model": "test", "api_key": "test"},
            "agent": {"tool_names": [], "skill_names": []},
            "runtime": {"workspace": str(tmp_path)},
        }
    ) as runtime:
        messages = []
        component = SubAgentTool(runtime)
        component.bind(messages.append)
        try:
            task_id = (await component.submit("investigate"))["task_id"]
            await eventually(
                lambda: any(m.kind in ("completed", "failed") for m in messages)
            )
            assert not [m.content for m in messages if m.kind == "failed"]
            assert any(m.kind == "message" and m.task_id == task_id for m in messages)
            assert not any(m.kind == "failed" for m in messages)
            await component.send_message(task_id, "Android 15")
            await eventually(
                lambda: len([m for m in messages if m.kind == "completed"]) == 2
            )
            history = component._tasks[task_id].history.get_history()
            assert any(m.get("content") == "Android 15" for m in history)
        finally:
            await component.close()


async def test_router_sees_only_the_actual_configured_worker_tools():
    runtime = Runtime()

    @runtime.tools.tool(name="read_file", description="Read a local file")
    async def read_file(path: str):
        return path

    @runtime.tools.tool(name="write_file", description="Write a local file")
    async def write_file(path: str):
        return path

    runtime.config.agent.tool_names = ("read_file", "missing_tool", "sub_agent")
    component = SubAgentTool(runtime)
    description = component.tools()[0].description
    assert "read_file" in description
    assert "write_file" not in description and "missing_tool" not in description
    component.bind(lambda _: None)
    try:
        assert component._config["agent"]["tool_names"] == ["read_file", "send_message"]
    finally:
        await component.close()
