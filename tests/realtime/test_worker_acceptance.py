"""Exercise real Bumblehive streams with a deterministic local model provider."""

import asyncio
import re

import bumblehive
import pytest
from bumblehive.agent import AgentRunStream
from bumblehive.protocols import ToolCall
from bumblehive.providers import ModelProvider, ModelResponse, manager

from lalk.agent import SubAgentTool
from tests.realtime.helpers import eventually

pytestmark = pytest.mark.asyncio


def user_texts(messages):
    # The real context governor merges adjacent user messages for the provider.
    # Remove only runtime metadata, keeping all synthetic one-line inputs.
    result = []
    for message in messages:
        if message["role"] == "user":
            text = re.sub(
                r"<runtime_context>.*?</runtime_context>",
                "",
                message["content"],
                flags=re.DOTALL,
            )
            result.extend(part.strip() for part in text.split("\n\n") if part.strip())
    return result


async def test_real_parallel_workers_keep_scope_and_consume_steer_once(
    monkeypatch, tmp_path
):
    entered = {name: asyncio.Event() for name in ("alpha", "beta")}
    release = {name: asyncio.Event() for name in entered}
    requests = {name: [] for name in entered}
    providers = []

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            self.closed = False
            providers.append(self)

        async def generate(self, request):
            users = user_texts(request.messages)
            name = users[0]
            requests[name].append(users)
            if len(requests[name]) == 1:
                entered[name].set()
                await release[name].wait()
                return ModelResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=[
                        ToolCall(
                            f"{name}-progress",
                            "send_message",
                            {
                                "target": "parent",
                                "message": f"{name}: progress",
                            },
                        )
                    ],
                )
            return ModelResponse(content=" | ".join(users))

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            self.closed = True

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    async with bumblehive.from_config(
        {
            "provider": {"model": "synthetic", "api_key": "unused"},
            "agent": {"tool_names": [], "skill_names": []},
            "runtime": {"workspace": str(tmp_path)},
        }
    ) as runtime:
        events = []
        component = SubAgentTool(runtime)
        component.bind(events.append)
        try:
            a = (await component.submit("alpha"))["task_id"]
            b = (await component.submit("beta"))["task_id"]
            await asyncio.wait_for(
                asyncio.gather(*(e.wait() for e in entered.values())), 2
            )
            await component.send_message(a, "Android only")
            for event in release.values():
                event.set()
            await eventually(
                lambda: len([e for e in events if e.kind == "completed"]) == 2
            )
            assert requests["alpha"][1] == ["alpha", "Android only"]
            assert requests["beta"][1] == ["beta"]
            messages = [e for e in events if e.kind == "message"]
            assert {e.content: e.task_id for e in messages} == {
                "alpha: progress": a,
                "beta: progress": b,
            }
            assert all(not e.request_reply for e in messages)
            reports = [e for e in events if e.kind == "completed"]
            assert all(e.request_reply for e in reports)
            assert len({e.run_id for e in reports}) == 2
            await component.send_message(a, "continue")
            await eventually(
                lambda: len([e for e in events if e.kind == "completed"]) == 3
            )
            assert requests["alpha"][-1] == ["alpha", "Android only", "continue"]
            assert requests["beta"] == [["beta"], ["beta"]]
            history = component._tasks[a].history.get_history()
            assert user_texts(history) == [
                "alpha",
                "Android only",
                "continue",
            ]
        finally:
            for event in release.values():
                event.set()
            await component.close()
        assert runtime.tools.get_tool("send_message") is None
        assert all(not provider.closed for provider in providers)
    assert all(provider.closed for provider in providers)


async def test_real_stream_close_boundary_recovers_unconsumed_input_exactly_once(
    monkeypatch, tmp_path
):
    from bumblehive.protocols.errors import AgentError

    ready, finish, closing, release_close = (asyncio.Event() for _ in range(4))
    runs = []
    first_stream = None
    original_close = AgentRunStream.aclose

    async def gated_close(stream):
        nonlocal first_stream
        if first_stream is None:
            first_stream = stream
            closing.set()
            await release_close.wait()
        await original_close(stream)

    monkeypatch.setattr(AgentRunStream, "aclose", gated_close)

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            runs.append(user_texts(request.messages))
            if len(runs) == 1:
                ready.set()
                await finish.wait()
                return ModelResponse(
                    content="",
                    error=AgentError(code="fixture", message="first run failed"),
                )
            return ModelResponse(content="done")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    async with bumblehive.from_config(
        {
            "provider": {"model": "synthetic", "api_key": "unused"},
            "agent": {"tool_names": [], "skill_names": []},
            "runtime": {"workspace": str(tmp_path)},
        }
    ) as runtime:
        events = []
        component = SubAgentTool(runtime)
        component.bind(events.append)
        try:
            task_id = (await component.submit("original"))["task_id"]
            await asyncio.wait_for(ready.wait(), 1)
            await component.send_message(task_id, "before close")
            finish.set()
            await asyncio.wait_for(closing.wait(), 1)
            await component.send_message(task_id, "during close")
            release_close.set()
            await eventually(
                lambda: (
                    len([e for e in events if e.kind in ("completed", "failed")]) == 2
                )
            )
            reports = [e for e in events if e.kind in ("completed", "failed")]
            assert [e.kind for e in reports] == ["failed", "completed"], [
                e.content for e in reports
            ]
            assert runs == [["original"], ["original", "before close", "during close"]]
            assert user_texts(component._tasks[task_id].history.get_history()) == [
                "original",
                "before close",
                "during close",
            ]
        finally:
            finish.set()
            release_close.set()
            await component.close()


async def test_real_worker_model_failure_reports_once_and_retains_history(
    monkeypatch, tmp_path
):
    from bumblehive.protocols.errors import AgentError

    fail = True

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            if fail:
                return ModelResponse(
                    content="",
                    error=AgentError(
                        code="synthetic_error", message="temporary failure"
                    ),
                )
            return ModelResponse(content="recovered")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    async with bumblehive.from_config(
        {
            "provider": {"model": "synthetic", "api_key": "unused"},
            "agent": {"tool_names": [], "skill_names": []},
            "runtime": {"workspace": str(tmp_path)},
        }
    ) as runtime:
        events = []
        component = SubAgentTool(runtime)
        component.bind(events.append)
        try:
            task_id = (await component.submit("original"))["task_id"]
            await eventually(lambda: any(e.kind == "failed" for e in events))
            failures = [e for e in events if e.kind == "failed"]
            assert len(failures) == 1 and failures[0].request_reply
            assert failures[0].content == "temporary failure"
            assert not any(e.kind == "completed" for e in events)
            fail = False
            await component.send_message(task_id, "try again")
            await eventually(lambda: any(e.kind == "completed" for e in events))
            assert [e.content for e in events if e.kind == "completed"] == ["recovered"]
            history = component._tasks[task_id].history.get_history()
            assert user_texts(history) == [
                "original",
                "try again",
            ]
        finally:
            await component.close()


async def test_real_worker_accepts_multiple_followups_queued_before_start(
    monkeypatch, tmp_path
):
    requests = []

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            requests.append(user_texts(request.messages))
            return ModelResponse(content="done")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    async with bumblehive.from_config(
        {
            "provider": {"model": "synthetic", "api_key": "unused"},
            "agent": {"tool_names": [], "skill_names": []},
            "runtime": {"workspace": str(tmp_path)},
        }
    ) as runtime:
        events = []
        component = SubAgentTool(runtime)
        component.bind(events.append)
        try:
            task_id = (await component.submit("original"))["task_id"]
            # These calls do not yield, so the worker has not started yet.
            await component.send_message(task_id, "first correction")
            await component.send_message(task_id, "second correction")
            await eventually(
                lambda: any(e.kind in ("completed", "failed") for e in events)
            )
            assert not [e.content for e in events if e.kind == "failed"]
            assert requests == [["original", "first correction", "second correction"]]
            assert (
                user_texts(component._tasks[task_id].history.get_history())
                == requests[0]
            )
            assert len([e for e in events if e.kind == "completed"]) == 1
        finally:
            await component.close()
