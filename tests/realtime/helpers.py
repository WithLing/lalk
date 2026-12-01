import asyncio

from lalk.audio import AudioFormat
from lalk.observability import SessionEvent, SessionState


async def eventually(predicate):
    async with asyncio.timeout(3):
        while not predicate():  # noqa: ASYNC110 - bounded assertion polling
            await asyncio.sleep(0.001)


class Audio:
    input_format = AudioFormat(16_000)
    output_format = AudioFormat(24_000)
    played_frames = 0

    def __init__(self):
        self.input = asyncio.Queue()
        self.written = []
        self.started = False
        self.closed = False
        self.interrupted = 0
        self.drain = asyncio.Event()
        self.drain.set()
        self.write_gate = asyncio.Event()
        self.write_gate.set()

    async def start(self):
        self.started = True

    async def capture(self):
        while True:
            yield await self.input.get()

    async def write(self, chunk):
        await self.write_gate.wait()
        self.written.append(chunk)
        self.played_frames += chunk.frame_count

    async def wait_for_playback(self):
        await self.drain.wait()

    async def interrupt_playback(self):
        self.interrupted += 1
        self.drain.set()

    async def close(self):
        self.closed = True


class Model:
    input_format = AudioFormat(16_000)
    output_format = AudioFormat(24_000)

    def __init__(self):
        self.queue = asyncio.Queue()
        self.writes = []
        self.audio = []
        self.requests = []
        self.cancelled = []
        self.interruptions = []
        self.closed = False
        self.seq = 0
        self.gate = asyncio.Event()
        self.gate.set()

    async def start(self, *, tools=(), instructions=""):
        self.tools = tools
        self.instructions = instructions

    async def events(self):
        while True:
            yield await self.queue.get()

    async def send_audio(self, chunk):
        self.audio.append(chunk)

    async def _append(self, kind, data):
        await self.gate.wait()
        self.seq += 1
        self.writes.append((kind, data))
        return self.seq

    async def append_text(self, text):
        return await self._append("text", text)

    async def send_tool_result(self, call_id, result):
        return await self._append("tool", (call_id, result))

    async def append_background_message(self, message):
        return await self._append("background", message)

    async def request_response(self, *, request_id):
        self.requests.append(request_id)

    async def interrupt(self, *, response_id, played_ms=0, cancel_response=True):
        self.interruptions.append((response_id, played_ms, cancel_response))
        if cancel_response:
            self.cancelled.append(response_id)

    async def close(self):
        self.closed = True


class Observer:
    def __init__(self):
        self.events = []
        self.ready = asyncio.Event()

    def on_event(self, event):
        self.events.append(event)
        if isinstance(event, SessionEvent) and event.state == SessionState.READY:
            self.ready.set()
