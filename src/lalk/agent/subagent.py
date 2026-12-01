"""Session-scoped background tasks using the caller's Bumblehive runtime."""

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from bumblehive import MessageHistory
from bumblehive.protocols import Message

from ..realtime.types import BackgroundMessage, Tool

if TYPE_CHECKING:
    from bumblehive import BumblehiveRuntime
    from bumblehive.agent import AgentRunStream

_WORKER_INSTRUCTIONS = """
You are a delegated worker. Work only on the supplied task and its follow-ups.
Use send_message(target='parent', message=..., request_reply=True) to ask the user
for information through the frontend. Ordinary progress uses request_reply=False.
Continue independent work or end this run if you need an answer; a later reply
continues the same task history. Do not claim a sent receipt means a change took
effect. Do not delegate to other workers. Your final answer is reported
automatically; do not send the same final answer through send_message as well.
"""
ROUTER_INSTRUCTIONS = """
You and your workers act as one assistant. Consider both your own tools and the
worker tools listed in sub_agent when deciding what you can do. Workers execute
in the application environment; do not assume they lack access just because you
have no direct tool for it. Use sub_agent for complex or lengthy work; ordinary
tools are available for simple work. Supply a self-contained task with relevant
user constraints: workers cannot see this voice conversation. A pending receipt
confirms submission only. Briefly
acknowledge and keep talking with the user; do not poll or duplicate the task.
Use send_message(target=task_id, message=...) for corrections, answers to worker
questions and follow-ups. sent means queued, not completed or cancelled. Match
background reports to their task_id. request_reply means YOU should reply to the
user; it does not mean the user must confirm or accept a result. Report completed
results directly. Ask the user only if the report actually contains a question or
missing information. Do not send acknowledgements of reports back to workers;
send_message needs a user correction, answer, or follow-up to convey.
User interruptions and unrelated conversation do not cancel background work.
"""


@dataclass
class _Task:
    task_id: str
    history: MessageHistory = field(default_factory=MessageHistory)
    run_id: str = ""
    stream: "AgentRunStream | None" = None
    runner: asyncio.Task[None] | None = None
    pending: list[Message] = field(default_factory=list)


class SubAgentTool:
    """Expand into sub_agent/send_message; own tasks, never own the runtime.

    Bind one instance to one RealtimeSession. The runtime must already be
    initialized and must not be shared with other active sessions.
    """

    def __init__(self, runtime: "BumblehiveRuntime") -> None:
        self._runtime = runtime
        self._tasks: dict[str, _Task] = {}
        self._scope: ContextVar[_Task | None] = ContextVar(
            f"lalk-worker-{id(self)}",
            default=None,
        )
        self._emit: Callable[[BackgroundMessage], None] | None = None
        self._owned_tool: Any = None
        self._closed = False
        self._bound = False
        self._config: dict[str, Any] = {}

    def bind(self, emit: Callable[[BackgroundMessage], None]) -> None:
        if self._bound:
            raise RuntimeError("SubAgentTool instances bind to one session only")
        from bumblehive.agent import AgentRunStream

        if not hasattr(AgentRunStream, "steer"):
            raise RuntimeError(
                "SubAgentTool requires Bumblehive with steer/take_pending"
            )
        if self._runtime.tools.get_tool("send_message") is not None:
            raise ValueError("Worker runtime already registers send_message")
        self._runtime.tools.tool(
            name="send_message",
            description="Send progress or a question to the parent.",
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
        self._owned_tool = self._runtime.tools.get_tool("send_message")
        self._bound = True
        self._emit = emit
        config = self._runtime.config.agent
        names = self._worker_tool_names()
        self._config = {
            "agent": {
                "tool_names": [*names, "send_message"],
                "instructions": (config.instructions or "")
                + "\n"
                + _WORKER_INSTRUCTIONS,
            }
        }

    def _worker_tool_names(self) -> tuple[str, ...]:
        registered = tuple(t.name for t in self._runtime.tools.list_tools())
        configured = self._runtime.config.agent.tool_names
        names = registered if configured is None else configured
        return tuple(
            name
            for name in names
            if name in registered
            and name not in ("sub_agent", "send_message", "ask_user")
        )

    def tools(self) -> tuple[Tool, Tool]:
        return (
            Tool(
                "sub_agent",
                "Delegate a self-contained task; immediately returns task_id. "
                "Tools available to this worker: "
                + (", ".join(self._worker_tool_names()) or "none")
                + ". The worker can also send messages to the parent.",
                {
                    "type": "object",
                    "properties": {
                        "task": {"type": "string", "minLength": 1},
                    },
                    "required": ["task"],
                    "additionalProperties": False,
                },
                self.submit,
            ),
            Tool(
                "send_message",
                "Send corrections or answers to an existing task_id.",
                {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "message": {"type": "string", "minLength": 1},
                    },
                    "required": ["target", "message"],
                    "additionalProperties": False,
                },
                self.send_message,
            ),
        )

    def _check_open(self) -> None:
        if self._closed or not self._bound:
            raise RuntimeError("SubAgentTool is not bound to an active session")

    async def submit(self, task: str) -> dict[str, str]:
        self._check_open()
        if not task.strip():
            raise ValueError("task must not be empty")
        entry = _Task(uuid4().hex)
        entry.pending.append({"role": "user", "content": task})
        self._tasks[entry.task_id] = entry
        entry.runner = asyncio.create_task(self._execute(entry))
        return {"status": "pending", "task_id": entry.task_id}

    async def send_message(self, target: str, message: str) -> dict[str, str]:
        self._check_open()
        if not message.strip():
            raise ValueError("message must not be empty")
        entry = self._tasks.get(target)
        if entry is None:
            raise ValueError("Unknown task_id in this session")
        if entry.stream is not None:
            try:
                entry.stream.steer(message)
                self._report(entry, "sent", message)
                return {"status": "sent", "task_id": target}
            except RuntimeError:
                pass  # Closed stream still has terminal events to consume.
        entry.pending.append({"role": "user", "content": message})
        if entry.runner is None or entry.runner.done():
            entry.runner = asyncio.create_task(self._execute(entry))
        self._report(entry, "sent", message)
        return {"status": "sent", "task_id": target}

    async def _send_parent(
        self,
        target: str,
        message: str,
        request_reply: bool = False,
    ) -> dict[str, str]:
        self._check_open()
        entry = self._scope.get()
        if target != "parent" or entry is None or entry.stream is None:
            raise ValueError("Only an active worker may message parent")
        self._report(entry, "message", message, request_reply)
        return {"status": "sent", "task_id": entry.task_id}

    def _report(
        self, entry: _Task, kind: str, content: str, reply: bool = False
    ) -> None:
        if self._emit is not None and not self._closed:
            self._emit(
                BackgroundMessage(entry.task_id, entry.run_id, kind, content, reply)
            )

    async def _execute(self, entry: _Task) -> None:
        token = self._scope.set(entry)
        try:
            while entry.pending and not self._closed:
                messages, entry.pending = entry.pending, []
                entry.run_id = uuid4().hex
                self._report(entry, "started", "")
                stream = None
                report = ""
                kind = "completed"
                try:
                    # Bumblehive accepts one initial user message per run.
                    # Queue the rest before iteration starts so the first model
                    # step sees every follow-up, in order and exactly once.
                    stream = self._runtime.stream(
                        messages[:1],
                        history=entry.history,
                        config=self._config,
                    )
                    entry.stream = stream
                    for message in messages[1:]:
                        stream.steer([message])
                    async for _ in stream:
                        pass
                    result = await stream.result()
                    entry.history.replace_run_messages(result.messages)
                    if result.error:
                        kind, report = "failed", result.error.message
                    else:
                        report = result.final_content or ""
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    kind, report = "failed", str(exc)
                finally:
                    # Keep the stream visible until closed, so concurrent senders
                    # either steer successfully or append to entry.pending.
                    if stream is not None:
                        await stream.aclose()
                        entry.pending = stream.take_pending() + entry.pending
                    entry.stream = None
                self._report(entry, kind, report, True)
        finally:
            self._scope.reset(token)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        tasks = [e.runner for e in self._tasks.values() if e.runner is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if (
            self._owned_tool is not None
            and self._runtime.tools.get_tool("send_message") is self._owned_tool
        ):
            self._runtime.tools.unregister("send_message")
        self._tasks.clear()
