"""Opt-in HTTP/WebSocket acceptance with real models and a virtual audio device.

Set LALK_LIVE_SERVER=1 and provider credentials. No user config or microphone used.
"""

import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
import uvicorn
from lalk_server import runtime as runtime_module
from lalk_server.app import create_app
from websockets.asyncio.client import connect

from tests.realtime.helpers import Audio

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("LALK_LIVE_SERVER") != "1",
        reason="Opt-in live server acceptance",
    ),
]


class VirtualAudio(Audio):
    async def write(self, chunk):
        await asyncio.sleep(min(chunk.frame_count / chunk.format.sample_rate, 0.04))
        await super().write(chunk)


class Client:
    def __init__(self, http, ws):
        self.http, self.ws = http, ws
        self.messages = []
        self.changed = asyncio.Event()
        self.reader = asyncio.create_task(self._receive())

    async def _receive(self):
        async for message in self.ws:
            self.messages.append(json.loads(message))
            self.changed.set()

    async def wait(self, predicate, *, after=0, deadline_secs=60):
        async with asyncio.timeout(deadline_secs):
            while True:
                self.changed.clear()
                for message in self.messages[after:]:
                    if predicate(message):
                        return message
                if self.reader.done():
                    await self.reader
                    raise RuntimeError("Desktop socket closed")
                await self.changed.wait()

    async def command(self, kind, **fields):
        command_id = uuid4().hex
        await self.ws.send(json.dumps({"id": command_id, "type": kind, **fields}))
        result = await self.wait(lambda m: m.get("id") == command_id)
        assert result["ok"], result.get("error")
        return result.get("data", {})

    async def ready(self):
        index = len(self.messages)
        await self.command("session.start")
        await self.wait(
            lambda m: (
                m.get("type") == "session.state" and m["data"]["state"] == "ready"
            ),
            after=index,
        )

    async def get(self, path):
        result = await self.http.get(path)
        assert result.status_code == 200, result.status_code
        return result.json()

    async def workers_finished(self, task_id, *, previous_run=None):
        async with asyncio.timeout(90):
            while True:
                children = await self.get("/api/workers")
                child = next(c for c in children if c["task_id"] == task_id)
                if child["status"] in ("completed", "failed", "cancelled") and (
                    previous_run is None or child["run_id"] != previous_run
                ):
                    assert child["status"] == "completed", child["result"]
                    return child
                await asyncio.sleep(0.1)

    async def text_contains(self, text, *, after):
        return await self.wait(
            lambda m: (
                m.get("type") == "realtime.update"
                and any(
                    text in part.get("text", "")
                    for turn in m["data"]["turns"][-1:]
                    for part in turn["assistant"]["parts"]
                    if turn["session_id"] == m["data"]["turns"][-1]["session_id"]
                )
            ),
            after=after,
        )


@asynccontextmanager
async def server_client(path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(config_path=path),
            log_level="error",
            access_log=False,
            loop="asyncio",
        )
    )
    run = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if run.done():
                    await run
                    raise RuntimeError("Server failed to start")
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15
        ) as http:
            async with connect(f"ws://127.0.0.1:{port}/ws", proxy=None) as ws:
                client = Client(http, ws)
                await client.wait(lambda m: m.get("type") == "snapshot")
                try:
                    yield client
                finally:
                    client.reader.cancel()
                    await asyncio.gather(client.reader, return_exceptions=True)
    finally:
        server.should_exit = True
        await asyncio.wait_for(run, 15)
        sock.close()


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "config.json"
    yield path
    # Live credentials are only needed for this temporary server's lifetime.
    path.unlink(missing_ok=True)


def settings(provider, workspace):
    realtime = {
        "provider": provider,
        "api_key": os.environ[
            "DASHSCOPE_API_KEY" if provider == "qwen" else "OPENAI_API_KEY"
        ],
        "model": os.environ[
            "QWEN_REALTIME_MODEL" if provider == "qwen" else "OPENAI_REALTIME_MODEL"
        ],
        "instructions": "用中文简短回答。用户明确指定工具时实际调用。",
    }
    if provider == "qwen":
        realtime["api_key"] = os.getenv("QWEN_REALTIME_API_KEY") or realtime["api_key"]
        realtime["url"] = os.environ["QWEN_REALTIME_URL"]
    else:
        realtime["proxy"] = os.getenv("OPENAI_REALTIME_PROXY")
    return {
        "mode": "realtime",
        "realtime": realtime,
        "bumblehive": {
            "provider": {
                "model": os.environ["BUMBLEHIVE_MODEL"],
                "api_key": os.environ["BUMBLEHIVE_API_KEY"],
                "base_url": os.environ["BUMBLEHIVE_BASE_URL"],
            },
            "agent": {"tool_names": ["read_file", "list_dir"], "skill_names": []},
            "runtime": {"workspace": str(workspace)},
        },
    }


@pytest.mark.parametrize("provider", ["qwen", "openai"])
async def test_live_server_conversation_worker_restart_and_interrupt(
    provider, monkeypatch, tmp_path, config_path
):
    monkeypatch.setattr(runtime_module, "LocalAudio", lambda **_: VirtualAudio())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "README.md").write_text("Synthetic project code: sea952")
    path = config_path
    cfg = settings(provider, workspace)
    async with server_client(path) as client:
        assert (await client.get("/health"))["runtime_state"] == "unconfigured"
        assert (await client.get("/api/config"))["config"] is None
        invalid = {**cfg, "realtime": {"provider": provider}}
        response = await client.http.put("/api/config", json=invalid)
        assert response.status_code == 422
        response = await client.http.put("/api/config", json=cfg)
        assert response.status_code == 200
        assert (await client.get("/api/config"))["config"]["mode"] == "realtime"
        await client.ready()
        response = await client.http.put("/api/config", json=cfg)
        assert response.status_code == 409
        index = len(client.messages)
        await client.command(
            "turn.submit_text",
            text=(
                "请调用 sub_agent，让 worker 读取当前目录 README.md 并报告项目代号。"
            ),
        )
        state = await client.wait(
            lambda m: (
                m.get("type") == "worker.state"
                and m["data"]["child"]["status"] == "running"
            ),
            after=index,
        )
        task_id = state["data"]["child"]["task_id"]
        await client.command("session.stop")
        child = await client.workers_finished(task_id)
        assert "sea952" in child["result"]
        assert any(e["kind"] == "tool.call.started" for e in child["trace"])
        history = await client.get(f"/api/workers/{task_id}")
        assert "sea952" in json.dumps(history["messages"])
        assert (await client.get("/health"))["runtime_state"] == "idle"
        print(
            provider,
            "HTTP config, WS tools, voice stop, worker result/history OK",
            flush=True,
        )

    # New server/controller instance proves disk restoration, not just socket reconnect.
    async with server_client(path) as client:
        restored = await client.get("/api/workers")
        assert len(restored) == 1 and restored[0]["task_id"] == task_id
        index = len(client.messages)
        await client.ready()
        await client.wait(
            lambda m: (
                m.get("type") == "background.message"
                and m["data"]["task_id"] == task_id
            ),
            after=index,
        )
        await client.text_contains("952", after=index)
        index = len(client.messages)
        await client.command(
            "turn.submit_text",
            text=(
                f"用 send_message 给原任务 {task_id} 追加："
                "只根据上一轮已读内容回答项目代号，不必再读文件。"
            ),
        )
        await client.wait(
            lambda m: (
                m.get("type") == "tool.finished"
                and m["data"]["name"] == "send_message"
                and m["data"]["succeeded"]
            ),
            after=index,
        )
        continued = await client.workers_finished(task_id, previous_run=child["run_id"])
        assert "952" in continued["result"]
        assert len(await client.get("/api/workers")) == 1
        index = len(client.messages)
        await client.command(
            "turn.submit_text", text="从1数到100，每个数字单独读，不要省略。"
        )
        await client.wait(
            lambda m: (
                m.get("type") == "playback.state" and m["data"]["state"] == "started"
            ),
            after=index,
        )
        index = len(client.messages)
        await client.command("turn.interrupt")
        await client.wait(
            lambda m: (
                m.get("type") == "playback.state"
                and m["data"]["state"] == "interrupted"
            ),
            after=index,
        )
        index = len(client.messages)
        await client.command("turn.submit_text", text="三加四等于几？只说阿拉伯数字。")
        await client.text_contains("7", after=index)
        await client.command("conversation.new")
        assert await client.get("/api/workers") == []
        assert (await client.http.get(f"/api/workers/{task_id}")).status_code == 404
        assert (await client.get("/health"))["runtime_state"] == "idle"
        errors = [
            m
            for m in client.messages
            if m.get("type") == "runtime.error" and m["data"].get("fatal")
        ]
        assert not errors, errors
        print(
            provider,
            "server restart, report delivery, continuation, interrupt, new chat OK",
            flush=True,
        )

        if provider == "qwen":
            await client.ready()
            index = len(client.messages)
            await client.command(
                "turn.submit_text",
                text=("用 sub_agent 让 worker 读取 README.md，再详细分析项目代号。"),
            )
            state = await client.wait(
                lambda m: (
                    m.get("type") == "worker.state"
                    and m["data"]["child"]["status"] == "running"
                ),
                after=index,
            )
            cancelled_id = state["data"]["child"]["task_id"]
            response = await client.http.post(f"/api/workers/{cancelled_id}/cancel")
            assert response.status_code == 200 and response.json()["cancelled"]
            children = await client.get("/api/workers")
            assert children[0]["status"] == "cancelled"
            await client.command("session.stop")
            print(provider, "HTTP cancellation of running worker OK", flush=True)
