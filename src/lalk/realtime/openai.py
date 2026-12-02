"""OpenAI Realtime WebSocket adapter using the current GA event protocol."""

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from websockets.asyncio.client import ClientConnection, connect

from ..audio import AudioChunk, AudioFormat
from ..prompts.realtime import compose_realtime_instructions
from .types import BackgroundMessage, HistoryMessage, RealtimeEvent, Tool


@dataclass
class _AudioPart:
    item_id: str
    content_index: int
    size: int = 0


class OpenAIRealtime:
    """Single-use OpenAI Realtime WebSocket connection with server-owned turns.

    Uses 24 kHz mono PCM in both directions. Input transcription is optional.
    The session owns playback; this adapter cancels generation and truncates
    unheard audio history using the playback position supplied by the session.
    """

    input_format = AudioFormat(24_000)
    output_format = AudioFormat(24_000)

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        url: str = "wss://api.openai.com/v1/realtime",
        voice: str = "marin",
        instructions: str = "",
        turn_detection: Mapping[str, Any] | None = None,
        input_transcription: Mapping[str, Any] | None = None,
        connect_timeout: float = 20,
        proxy: str | None | Literal[True] = True,
    ) -> None:
        parts = urlsplit(url)
        if parts.scheme != "wss" or not parts.netloc:
            raise ValueError("url must be a wss:// endpoint")
        query = dict(parse_qsl(parts.query))
        query["model"] = model
        self._url = urlunsplit(parts._replace(query=urlencode(query)))
        self._key = api_key
        turn = (
            dict(turn_detection)
            if turn_detection is not None
            else {
                "type": "server_vad",
                "threshold": 0.5,
                "silence_duration_ms": 500,
            }
        )
        if turn.get("type") not in ("server_vad", "semantic_vad") or any(
            turn.get(key, True) is not True
            for key in ("create_response", "interrupt_response")
        ):
            raise ValueError("OpenAIRealtime requires automatic server-owned turns")
        turn.update(create_response=True, interrupt_response=True)
        audio_input: dict[str, Any] = {
            "format": {"type": "audio/pcm", "rate": 24000},
            "turn_detection": turn,
        }
        if input_transcription is not None:
            audio_input["transcription"] = dict(input_transcription)
        self._settings = {
            "type": "realtime",
            "output_modalities": ["audio"],
            "instructions": compose_realtime_instructions(instructions),
            "audio": {
                "input": audio_input,
                "output": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "voice": voice,
                },
            },
        }
        self._proxy: str | None | Literal[True] = proxy
        self._timeout = connect_timeout
        self._ws: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[RealtimeEvent | None] = asyncio.Queue()
        self._ready: asyncio.Future[None] | None = None
        self._lock = asyncio.Lock()
        self._used = False
        self._closed = False
        self._seq = 0
        self._confirmed = 0
        self._items: dict[str, int] = {}
        self._requests: set[str] = set()
        self._calls: dict[str, str] = {}
        self._active_response = ""
        self._audio_parts: dict[str, list[_AudioPart]] = {}

    async def start(
        self, *, tools: Sequence[Tool] = (), instructions: str = ""
    ) -> None:
        if self._used:
            raise RuntimeError("OpenAIRealtime instances are single-use")
        self._used = True
        self._ready = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(self._timeout):
                self._ws = await connect(
                    self._url,
                    additional_headers={"Authorization": f"Bearer {self._key}"},
                    max_size=8 * 1024 * 1024,
                    open_timeout=self._timeout,
                    proxy=self._proxy,
                )
                self._reader = asyncio.create_task(self._receive())
                settings = dict(self._settings)
                settings["instructions"] += "\n" + instructions
                settings["tools"] = [
                    {
                        "type": "function",
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    }
                    for t in tools
                ]
                await self._send("session.update", session=settings)
                await self._ready
        except BaseException:
            await self.close()
            raise

    async def _send(
        self, kind: str, *, event_id: str | None = None, **data: Any
    ) -> None:
        if self._ws is None or self._closed:
            raise RuntimeError("OpenAIRealtime is not connected")
        async with self._lock:
            await self._ws.send(
                json.dumps(
                    {
                        "event_id": event_id or uuid4().hex,
                        "type": kind,
                        **data,
                    },
                    ensure_ascii=False,
                )
            )

    async def send_audio(self, chunk: AudioChunk) -> None:
        if chunk.format != self.input_format:
            raise ValueError("OpenAI input must be 24 kHz mono PCM")
        await self._send(
            "input_audio_buffer.append",
            audio=base64.b64encode(chunk.data).decode("ascii"),
        )

    async def _append(self, item: dict[str, Any]) -> int:
        # Session serializes context writes; microphone sends use the same lock.
        self._seq += 1
        seq = self._seq
        item_id = uuid4().hex
        self._items[item_id] = seq
        try:
            await self._send("conversation.item.create", item={"id": item_id, **item})
        except BaseException:
            self._items.pop(item_id, None)
            raise
        return seq

    async def append_text(self, text: str) -> int:
        return await self._append(
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            }
        )

    async def append_history(self, message: HistoryMessage) -> int:
        return await self._append(
            {
                "type": "message",
                "role": message.role,
                "content": [
                    {
                        "type": "output_text"
                        if message.role == "assistant"
                        else "input_text",
                        "text": message.content,
                    }
                ],
            }
        )

    async def send_tool_result(self, call_id: str, result: Any) -> int:
        return await self._append(
            {
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(result, ensure_ascii=False),
            }
        )

    async def append_background_message(self, message: BackgroundMessage) -> int:
        return await self.append_text(
            "[Background task data]\n" + json.dumps(asdict(message), ensure_ascii=False)
        )

    async def request_response(self, *, request_id: str) -> None:
        self._requests.add(request_id)
        await self._send("response.create", event_id=request_id)

    async def interrupt(
        self,
        *,
        response_id: str | None,
        played_ms: int = 0,
        cancel_response: bool = True,
    ) -> None:
        if not response_id:
            return
        if cancel_response and response_id == self._active_response:
            await self._send("response.cancel", response_id=response_id)
        # Generation may already be done while its audio is still playing.
        # Each part has its own item ID; consume the heard duration in order.
        remaining = max(0, played_ms)
        for part in self._audio_parts.pop(response_id, []):
            duration = (
                part.size
                * 1000
                // (self.output_format.sample_rate * self.output_format.frame_bytes)
            )
            heard = min(remaining, duration)
            await self._send(
                "conversation.item.truncate",
                item_id=part.item_id,
                content_index=part.content_index,
                audio_end_ms=heard,
            )
            remaining -= heard

    async def _receive(self) -> None:
        try:
            assert self._ws is not None
            async for raw in self._ws:
                self._handle(json.loads(raw))
            if not self._closed:
                raise ConnectionError("OpenAI realtime connection closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._ready is not None and not self._ready.done():
                self._ready.set_exception(exc)
            self._queue.put_nowait(
                RealtimeEvent(kind="error", error=str(exc), fatal=True)
            )
        finally:
            self._queue.put_nowait(None)

    def _handle(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        out: RealtimeEvent | None = None
        rid = event.get("response_id", "")
        if kind == "session.updated":
            if self._ready is not None and not self._ready.done():
                self._ready.set_result(None)
        elif kind in ("conversation.item.added", "conversation.item.done"):
            item_id = event.get("item", {}).get("id", "")
            seq = self._items.pop(item_id, None)
            if seq is not None:
                self._confirmed = max(self._confirmed, seq)
        elif kind == "response.created":
            self._active_response = event["response"]["id"]
            out = RealtimeEvent(
                kind="response_started",
                response_id=event["response"]["id"],
                context_seq=self._confirmed,
            )
            self._requests.clear()
        elif kind == "response.done":
            response = event["response"]
            if response["id"] == self._active_response:
                self._active_response = ""
            out = RealtimeEvent(
                kind="response_done",
                response_id=response["id"],
                status=response.get("status", "completed"),
                error=json.dumps(response.get("status_details") or {}),
            )
        elif kind == "input_audio_buffer.speech_started":
            out = RealtimeEvent(kind="speech_started")
        elif kind == "input_audio_buffer.speech_stopped":
            out = RealtimeEvent(kind="speech_stopped", status=event.get("reason", ""))
        elif kind == "response.output_item.added":
            item = event.get("item", {})
            if item.get("type") == "function_call":
                self._calls[item["call_id"]] = item.get("name", "")
        elif kind == "response.function_call_arguments.done":
            call_id = event["call_id"]
            name = event.get("name") or self._calls.get(call_id, "")
            self._calls.pop(call_id, None)
            try:
                args = json.loads(event["arguments"])
                if not isinstance(args, dict):
                    raise ValueError("Tool arguments must be an object")
                out = RealtimeEvent(
                    kind="tool_call",
                    response_id=rid,
                    call_id=call_id,
                    name=name,
                    arguments=args,
                )
            except (ValueError, TypeError) as exc:
                out = RealtimeEvent(
                    kind="tool_call",
                    response_id=rid,
                    call_id=call_id,
                    name=name,
                    error=str(exc),
                )
        elif kind == "response.output_audio.delta":
            pcm = base64.b64decode(event["delta"])
            parts = self._audio_parts.setdefault(rid, [])
            item_id, index = event["item_id"], event["content_index"]
            part = next(
                (p for p in parts if (p.item_id, p.content_index) == (item_id, index)),
                None,
            )
            if part is None:
                part = _AudioPart(item_id, index)
                parts.append(part)
            part.size += len(pcm)
            out = RealtimeEvent(
                kind="audio",
                response_id=rid,
                audio=AudioChunk(pcm, self.output_format),
            )
        elif kind == "conversation.item.input_audio_transcription.completed":
            out = RealtimeEvent(kind="transcript", text=event.get("transcript", ""))
        elif kind in (
            "response.output_audio_transcript.done",
            "response.output_text.done",
        ):
            out = RealtimeEvent(
                kind="text",
                response_id=rid,
                text=event.get("transcript", event.get("text", "")),
            )
        elif kind == "error":
            error = event.get("error", {})
            message = error.get("message", str(error))
            code = error.get("code", "")
            if code == "response_cancel_not_active" or (
                error.get("param") == "response.cancel"
                and "no active" in message.lower()
            ):
                return
            request_id = error.get("event_id", "")
            rejected = (
                request_id in self._requests or error.get("param") == "response.create"
            )
            busy = code == "conversation_already_has_active_response" or (
                rejected and "in progress" in message.lower()
            )
            out = RealtimeEvent(
                kind="response_rejected" if rejected or busy else "error",
                request_id=request_id,
                error=message,
                status="busy" if busy else "failed",
                fatal=self._ready is not None and not self._ready.done(),
            )
            self._requests.discard(request_id)
            if self._ready is not None and not self._ready.done():
                self._ready.set_exception(RuntimeError(message))
        if out:
            self._queue.put_nowait(out)

    async def events(self) -> AsyncIterator[RealtimeEvent]:
        while (event := await self._queue.get()) is not None:
            yield event

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._reader:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._ws:
            await self._ws.close()
        self._audio_parts.clear()
        if self._ready and not self._ready.done():
            self._ready.cancel()
        self._queue.put_nowait(None)
