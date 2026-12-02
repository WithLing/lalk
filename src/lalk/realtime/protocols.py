"""Minimal boundary between realtime providers and conversation scheduling."""

from collections.abc import AsyncIterator, Sequence
from typing import Any, Protocol

from ..audio import AudioChunk, AudioFormat
from .types import BackgroundMessage, HistoryMessage, RealtimeEvent, Tool


class RealtimeModel(Protocol):
    input_format: AudioFormat
    output_format: AudioFormat

    async def start(
        self,
        *,
        tools: Sequence[Tool] = (),
        instructions: str = "",
    ) -> None: ...
    async def send_audio(self, chunk: AudioChunk) -> None: ...
    async def append_history(self, message: HistoryMessage) -> int: ...
    async def append_text(self, text: str) -> int: ...
    async def send_tool_result(self, call_id: str, result: Any) -> int: ...
    async def append_background_message(self, message: BackgroundMessage) -> int: ...
    async def request_response(self, *, request_id: str) -> None: ...
    async def interrupt(
        self,
        *,
        response_id: str | None,
        played_ms: int = 0,
        cancel_response: bool = True,
    ) -> None: ...
    def events(self) -> AsyncIterator[RealtimeEvent]: ...
    async def close(self) -> None: ...
