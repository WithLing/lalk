"""Provider-neutral realtime tools and events."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ..audio import AudioChunk


@dataclass(frozen=True, slots=True)
class Tool:
    """An explicit function schema and an async keyword-argument handler."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Awaitable[Any]]
    timeout_secs: float | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("Tool name must not be empty")
        if self.timeout_secs is not None and self.timeout_secs <= 0:
            raise ValueError("timeout_secs must be positive")


@dataclass(frozen=True, slots=True)
class BackgroundMessage:
    """One worker update; completed means one run ended, not the goal finished."""

    task_id: str
    run_id: str
    kind: str
    content: str
    request_reply: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class RealtimeEvent:
    """Normalized model event, independent of the provider's wire payload.

    ``context_seq`` on response_started is the last context insertion confirmed
    *before* that response by the provider, not the latest local send counter.
    ``request_id`` identifies a client-created response when known.
    """

    kind: str
    response_id: str = ""
    request_id: str = ""
    context_seq: int = 0
    text: str = ""
    audio: AudioChunk | None = None
    call_id: str = ""
    name: str = ""
    arguments: Mapping[str, Any] | None = None
    status: str = ""
    error: str = ""
    fatal: bool = False


@dataclass(frozen=True, slots=True)
class HistoryMessage:
    """Text context restored before audio starts; never triggers a reply."""

    role: Literal["user", "assistant", "system"]
    content: str

    def __post_init__(self) -> None:
        if self.role not in ("user", "assistant", "system"):
            raise ValueError("Unsupported history role")
