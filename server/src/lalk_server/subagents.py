"""Persistent child conversations owned by the desktop, not the audio connection."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from bumblehive import BumblehiveRuntime
from bumblehive.protocols import ToolCall
from bumblehive.session.manager import SessionManager
from bumblehive.tools.base import Tool as BumblehiveTool

from lalk.realtime import BackgroundMessage, Tool

from .realtime_prompts import build_worker_instructions
from .storage import load_json, save_json


@dataclass
class Child:
    task_id: str
    parent_id: str
    title: str
    status: str = "pending"
    run_id: str = ""
    result: str = ""
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    live_text: str = ""
    activity: dict[str, Any] = field(default_factory=dict)


@dataclass
class Execution:
    pending: list[str] = field(default_factory=list)
    stream: Any = None
    task: asyncio.Task | None = None


class SubagentSessions:
    def __init__(
        self,
        directory: Path,
        publish: Callable[[dict[str, Any]], None],
        deliver: Callable[[str, BackgroundMessage], Awaitable[bool]],
    ) -> None:
        self.directory = directory
        self._path = directory / "tasks.json"
        stored = load_json(self._path) or {}
        self.children: dict[str, Child] = {}
        self._legacy_trace = False
        for data in stored.get("children", []):
            self._legacy_trace |= "trace" in data
            trace = data.pop("trace", [])
            child = Child(**data)
            for event in trace:
                self._update_tool(
                    child,
                    event["kind"],
                    event.get("payload", {}),
                    event.get("run_id", ""),
                )
            child.live_text = ""
            child.activity = {}
            self.children[child.task_id] = child
        for child in self.children.values():
            if child.status in ("pending", "running"):
                child.status = "interrupted"
        self.reports: list[dict[str, Any]] = stored.get("reports", [])
        self._publish, self._deliver = publish, deliver
        self._runtime: BumblehiveRuntime | None = None
        self._executions: dict[str, Execution] = {}
        self._scope: ContextVar[Child | None] = ContextVar("lalk_child", default=None)
        self._save_lock = asyncio.Lock()
        self._delivery_lock = asyncio.Lock()
        self._config: dict[str, Any] = {}

    async def compact_legacy_storage(self) -> None:
        """Discard obsolete raw events without touching conversation history."""
        if self._legacy_trace:
            await self._save()
            self._legacy_trace = False

    @staticmethod
    def _update_tool(
        child: Child, kind: str, payload: dict[str, Any], run_id: str
    ) -> dict[str, Any] | None:
        if kind == "tool.call.started":
            call = payload["tool_call"]
            tool = {
                "call_id": call["call_id"],
                "name": call["name"],
                "arguments": call["arguments"],
                "state": "running",
                "elapsed_ms": None,
                "run_id": run_id,
            }
            child.tools[tool["call_id"]] = tool
            return tool
        if kind == "tool.call.finished":
            call_id = payload["tool_result"]["tool_call_id"]
            tool = child.tools.get(call_id)
            if tool is not None:
                tool["state"] = "failed" if payload.get("ok") is False else "succeeded"
                tool["elapsed_ms"] = payload.get("duration_s", 0) * 1000
                if payload.get("file_changes"):
                    tool["file_changes"] = payload["file_changes"]
            return tool
        return None

    @property
    def busy(self) -> bool:
        return any(e.task and not e.task.done() for e in self._executions.values())

    async def configure(self, config: dict[str, Any]) -> None:
        if self._runtime is not None:
            if config == self._config:
                return
            if self.busy:
                raise RuntimeError(
                    "Wait for workers before changing their configuration"
                )
            await self._runtime.close()
            self._runtime = None
        runtime = BumblehiveRuntime.from_config(config)
        runtime.sessions = SessionManager(self.directory / "sessions")
        try:
            await runtime.initialize_tools()
            runtime.tools.tool(
                name="send_message",
                description="Send progress or a question to parent.",
                parameters={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "enum": ["parent"]},
                        "message": {"type": "string", "minLength": 1},
                        "request_reply": {"type": "boolean", "default": False},
                    },
                    "required": ["target", "message"],
                    "additionalProperties": False,
                },
                parallel_safe=True,
            )(self._send_parent)
        except BaseException:
            await runtime.close()
            raise
        self._runtime, self._config = runtime, config

    def snapshot(self, parent_id: str) -> list[dict[str, Any]]:
        return [asdict(c) for c in self.children.values() if c.parent_id == parent_id]

    def tools(
        self, parent_id: str, *, include_read_tools: bool = True
    ) -> tuple[Tool, ...]:
        async def submit(title: str, task: str):
            return await self.submit(parent_id, title, task)

        async def send(target: str, message: str):
            return await self.send(parent_id, target, message)

        return (
            Tool(
                "sub_agent",
                "Delegate a self-contained task; immediately return pending/task_id. "
                "Results are reported automatically; no polling is needed.",
                {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "minLength": 1},
                        "task": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Specify the goal, inputs, constraints, and "
                                "deliverables with language, format, and "
                                "required verification."
                            ),
                        },
                    },
                    "required": ["title", "task"],
                    "additionalProperties": False,
                },
                submit,
            ),
            Tool(
                "send_message",
                "Send requirements or answers to the original task_id. Steer an "
                "active run or continue an idle task from its history. "
                "sent acknowledges acceptance only.",
                {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "message": {"type": "string", "minLength": 1},
                    },
                    "required": ["target", "message"],
                    "additionalProperties": False,
                },
                send,
            ),
            *(self._router_read_tools() if include_read_tools else ()),
        )

    def _router_read_tools(self) -> tuple[Tool, ...]:
        """Expose enabled read-only tools through the existing runtime executor."""
        runtime = self._runtime
        if runtime is None:
            return ()
        configured = runtime.config.agent.tool_names
        names = [
            name
            for name in ("read_file", "list_dir", "find_files", "grep")
            if (configured is None or name in configured)
            and runtime.tools.get_tool(name) is not None
        ]

        def adapt(source: BumblehiveTool) -> Tool:
            async def execute(**arguments: Any) -> Any:
                result = await runtime.tools.execute_call(
                    ToolCall(uuid4().hex, source.name, arguments),
                    tool_names=names,
                    workspace=runtime.config.runtime.workspace,
                )
                if result.error is not None:
                    raise RuntimeError(result.error.message)
                return result.content

            return Tool(source.name, source.description, source.parameters, execute)

        return tuple(adapt(tool) for tool in runtime.tools.get_tools(names))

    def _child(self, parent_id: str, task_id: str) -> Child:
        child = self.children.get(task_id)
        if child is None or child.parent_id != parent_id:
            raise ValueError("Unknown child in this conversation")
        return child

    async def submit(self, parent_id: str, title: str, task: str) -> dict[str, str]:
        if self._runtime is None:
            raise RuntimeError("Workers are not configured")
        if not title.strip() or not task.strip():
            raise ValueError("title and task must not be blank")
        child = Child(uuid4().hex, parent_id, title.strip())
        self.children[child.task_id] = child
        await self._save()
        self._start(child, task)
        return {"status": "pending", "task_id": child.task_id}

    async def send(self, parent_id: str, task_id: str, message: str) -> dict[str, str]:
        child = self._child(parent_id, task_id)
        if self._runtime is None:
            raise RuntimeError("Workers are not configured")
        if not message.strip():
            raise ValueError("message must not be blank")
        execution = self._executions.get(task_id)
        if execution and execution.stream is not None:
            try:
                execution.stream.steer(message)
                return {"status": "sent", "task_id": task_id}
            except RuntimeError:
                pass
        self._start(child, message)
        return {"status": "sent", "task_id": task_id}

    def _start(self, child: Child, message: str) -> None:
        execution = self._executions.setdefault(child.task_id, Execution())
        execution.pending.append(message)
        if execution.task is None or execution.task.done():
            child.status = "pending"
            execution.task = asyncio.create_task(self._execute(child, execution))
            execution.task.add_done_callback(self._finished)
        self._publish({"type": "worker.state", "child": asdict(child)})

    def _finished(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self._publish({"type": "worker.error", "message": str(error)})

    def _activity(self, child: Child, **activity: Any) -> None:
        child.activity = activity
        self._publish({
            "type": "worker.activity", "task_id": child.task_id,
            "run_id": child.run_id, "activity": dict(activity),
        })

    async def _execute(self, child: Child, execution: Execution) -> None:
        runtime = self._runtime
        assert runtime is not None
        token = self._scope.set(child)
        configured = runtime.config.agent.tool_names
        names = configured if configured is not None else runtime.tools.tool_names
        names = [n for n in names if n not in ("sub_agent", "ask_user", "send_message")]
        config = {
            "agent": {
                "tool_names": [*names, "send_message"],
                "instructions": build_worker_instructions(
                    runtime.config.agent.instructions or ""
                ),
            }
        }
        try:
            while execution.pending:
                messages, execution.pending = execution.pending, []
                child.status, child.run_id = "running", uuid4().hex
                stream = runtime.stream(
                    messages[0], session_id=child.task_id, config=config
                )
                execution.stream = stream
                for message in messages[1:]:
                    stream.steer(message)
                self._publish({"type": "worker.state", "child": asdict(child)})
                try:
                    await self._save()
                    text_buffer: list[str] = []
                    last_text_sent = 0.0
                    tool_drafts: dict[int, dict[str, Any]] = {}
                    last_activity_sent = 0.0
                    async for event in stream:
                        child.run_id = event.run_id
                        kind, payload = event.kind, event.payload
                        if kind in ("model.request.started", "model.response.finished"):
                            if text_buffer:
                                self._publish({
                                    "type": "worker.text", "task_id": child.task_id,
                                    "run_id": child.run_id,
                                    "delta": "".join(text_buffer),
                                })
                                text_buffer.clear()
                            child.live_text = ""
                            if kind == "model.request.started":
                                last_text_sent = 0.0
                                tool_drafts.clear()
                                last_activity_sent = 0.0
                                self._activity(child, phase="thinking")
                            self._publish(
                                {
                                    "type": "worker.text",
                                    "task_id": child.task_id,
                                    "run_id": child.run_id,
                                    "reset": True,
                                    "delta": "",
                                }
                            )
                        elif kind == "model.stream.content_delta":
                            delta = payload.get("delta", "")
                            child.live_text += delta
                            text_buffer.append(delta)
                            now = time.monotonic()
                            if now - last_text_sent >= 0.1:
                                self._publish({
                                    "type": "worker.text", "task_id": child.task_id,
                                    "run_id": child.run_id,
                                    "delta": "".join(text_buffer),
                                })
                                text_buffer.clear()
                                last_text_sent = now
                        elif kind == "model.stream.tool_call_delta":
                            draft = tool_drafts.setdefault(
                                payload.get("index", 0), {"tool": "", "characters": 0}
                            )
                            if payload.get("name"):
                                draft["tool"] = payload["name"]
                            draft["characters"] += len(
                                payload.get("arguments_delta", "")
                            )
                            now = time.monotonic()
                            if now - last_activity_sent >= 0.1:
                                self._activity(child, phase="generating_tool", **draft)
                                last_activity_sent = now
                        elif kind in ("tool.call.started", "tool.call.finished"):
                            if kind == "tool.call.started":
                                self._activity(
                                    child, phase="running_tool",
                                    tool=payload["tool_call"]["name"],
                                )
                            tool = self._update_tool(child, kind, payload, event.run_id)
                            if tool is not None:
                                self._publish(
                                    {
                                        "type": "worker.tool",
                                        "task_id": child.task_id,
                                        "run_id": child.run_id,
                                        "tool": dict(tool),
                                    }
                                )
                    result = await stream.result()
                    child.status = "failed" if result.error else "completed"
                    child.result = (
                        result.error.message
                        if result.error
                        else (result.final_content or "")
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    child.status, child.result = "failed", str(error)
                finally:
                    await stream.aclose()
                    execution.pending = [
                        m["content"] for m in stream.take_pending()
                    ] + execution.pending
                    execution.stream = None
                await self._report(child, child.status, child.result, True)
        except asyncio.CancelledError:
            execution.pending.clear()
            child.status = "cancelled"
            await self._save()
            raise
        finally:
            child.live_text = ""
            child.activity = {}
            self._scope.reset(token)
            self._publish({"type": "worker.state", "child": asdict(child)})

    async def _send_parent(
        self, target: str, message: str, request_reply: bool = False
    ):
        child = self._scope.get()
        if target != "parent" or child is None:
            raise ValueError("Only a running worker can message parent")
        await self._report(child, "message", message, request_reply)
        return {"status": "sent", "task_id": child.task_id}

    async def _report(self, child: Child, kind: str, content: str, reply: bool) -> None:
        message = BackgroundMessage(child.task_id, child.run_id, kind, content, reply)
        self.reports.append({"parent_id": child.parent_id, "message": asdict(message)})
        await self._save()
        await self.flush(child.parent_id)

    async def flush(self, parent_id: str) -> None:
        async with self._delivery_lock:
            for report in list(self.reports):
                if report["parent_id"] != parent_id:
                    continue
                if not await self._deliver(
                    parent_id, BackgroundMessage(**report["message"])
                ):
                    break
                self.reports.remove(report)
                await self._save()

    async def history(self, parent_id: str, task_id: str) -> list[dict]:
        self._child(parent_id, task_id)
        if self._runtime is None:
            sessions = SessionManager(self.directory / "sessions")
        else:
            sessions = self._runtime.sessions
        return sessions.get_history(await sessions.get(task_id))

    async def cancel(self, parent_id: str, task_id: str | None = None) -> None:
        if task_id is not None:
            self._child(parent_id, task_id)
        tasks = []
        cancelled = []
        for key, execution in self._executions.items():
            if self.children[key].parent_id == parent_id and (
                task_id is None or key == task_id
            ):
                if execution.task is not None and not execution.task.done():
                    execution.task.cancel()
                    execution.pending.clear()
                    tasks.append(execution.task)
                    cancelled.append(self.children[key])
        await asyncio.gather(*tasks, return_exceptions=True)
        for child in cancelled:
            child.status = "cancelled"
            self._publish({"type": "worker.state", "child": asdict(child)})
        if cancelled:
            await self._save()

    async def delete_conversation(self, parent_id: str) -> None:
        """Stop and remove workers belonging to a discarded conversation."""
        await self.cancel(parent_id)
        sessions = (
            self._runtime.sessions
            if self._runtime is not None
            else SessionManager(self.directory / "sessions")
        )
        async with self._delivery_lock:
            for task_id, child in list(self.children.items()):
                if child.parent_id != parent_id:
                    continue
                await sessions.delete(task_id)
                self.children.pop(task_id)
                self._executions.pop(task_id, None)
            self.reports = [
                report for report in self.reports if report["parent_id"] != parent_id
            ]
            await self._save()

    async def close(self) -> None:
        for parent in {c.parent_id for c in self.children.values()}:
            await self.cancel(parent)
        if self._runtime is not None:
            await self._runtime.close()
            self._runtime = None

    async def _save(self) -> None:
        async with self._save_lock:
            await save_json(
                self._path,
                {
                    "children": [
                        {k: v for k, v in asdict(c).items() if k != "live_text"}
                        for c in self.children.values()
                    ],
                    "reports": list(self.reports),
                },
            )
