"""Opt-in OpenAI checks; synthetic content, no microphone or existing files."""

import asyncio
import os
import wave

import bumblehive
import pytest
from bumblehive.providers import ModelProvider, ModelResponse, manager

from lalk import RealtimeSession
from lalk.agent import SubAgentTool
from lalk.audio import AudioChunk
from lalk.observability import (
    BackgroundTaskEvent,
    ErrorEvent,
    RealtimeResponseEvent,
    ToolCallStartedEvent,
)
from lalk.realtime import OpenAIRealtime, Tool
from tests.realtime.helpers import Audio, Observer
from tests.realtime.test_live_qwen import _live_wait, check_real_worker_round_trip

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("LALK_LIVE_OPENAI") != "1",
        reason="Set LALK_LIVE_OPENAI=1, OPENAI_API_KEY and OPENAI_REALTIME_MODEL",
    ),
]


def live_model(**settings):
    return OpenAIRealtime(
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.environ["OPENAI_REALTIME_MODEL"],
        voice=os.getenv("OPENAI_REALTIME_VOICE", "marin"),
        instructions=settings.pop(
            "instructions", "用中文简短回复，必须实际调用用户指定的工具。"
        ),
        **settings,
    )


async def test_live_tools_and_worker_in_parallel(monkeypatch, tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            entered.set()
            await release.wait()
            return ModelResponse(content="合成测试结论是青鸟731。")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    async def lookup():
        return {"number": "4826"}

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    async with bumblehive.from_config(
        {
            "provider": {"model": "synthetic", "api_key": "unused"},
            "agent": {"tool_names": [], "skill_names": []},
            "runtime": {"workspace": str(tmp_path)},
        }
    ) as runtime:
        audio, observer = Audio(), Observer()
        session = RealtimeSession(
            audio=audio,
            model=live_model(),
            observers=[observer],
            tools=[
                SubAgentTool(runtime),
                Tool(
                    "lookup",
                    "读取测试数字",
                    {"type": "object", "properties": {}},
                    lookup,
                ),
            ],
        )
        run = asyncio.create_task(session.run())

        def heard(text):
            return any(
                isinstance(e, RealtimeResponseEvent) and text in e.text
                for e in observer.events
            )

        try:
            await _live_wait(run, observer.ready.is_set)
            await session.submit_text("请立即调用 sub_agent，生成合成测试结论。")
            await _live_wait(run, entered.is_set)
            await _live_wait(
                run,
                lambda: (
                    not session._active
                    and not session._requested
                    and not session._writes_pending
                ),
            )
            await session.submit_text(
                "让后台继续执行。现在请调用 lookup 并读出返回的数字。"
            )
            await _live_wait(run, lambda: heard("4826"))
            assert not release.is_set()
            release.set()
            await _live_wait(run, lambda: heard("731"))
            assert audio.written
            assert any(
                isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
                for e in observer.events
            )
            assert not any(
                isinstance(e, ToolCallStartedEvent) and e.name == "send_message"
                for e in observer.events
            ), "A completed report does not need an acknowledgement to the worker"
            assert not [e for e in observer.events if isinstance(e, ErrorEvent)]
        finally:
            release.set()
            await session.stop()
            await run


@pytest.mark.parametrize("voice_barge_in", [False, True])
async def test_live_interruption_and_next_turn(voice_barge_in):
    if voice_barge_in and not os.getenv("LALK_TEST_AUDIO"):
        pytest.skip("Provide LALK_TEST_AUDIO: 16 kHz PCM WAV asking 三加四等于几")

    class Playback(Audio):
        async def write(self, chunk):
            self.written.append(chunk)
            # Model unplayed speaker data to test actual history truncation.
            self.played_frames += min(chunk.frame_count, 240)

    audio, observer = Playback(), Observer()
    session = RealtimeSession(
        audio=audio,
        model=live_model(
            instructions="用中文简短回答。新问题优先，算术问题直接回答答案。"
        ),
        observers=[observer],
    )
    run = asyncio.create_task(session.run())
    try:
        await _live_wait(run, observer.ready.is_set)
        await session.submit_text("请从1数到100，每个数字单独说，不要省略。")
        await _live_wait(run, lambda: bool(audio.written) and bool(session._active))
        old = session._active
        if voice_barge_in:
            with wave.open(os.environ["LALK_TEST_AUDIO"], "rb") as wav:
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (
                    16000,
                    1,
                    2,
                )
                pcm = wav.readframes(wav.getnframes()) + b"\0" * 32000
            for offset in range(0, len(pcm), 640):
                audio.input.put_nowait(
                    AudioChunk(pcm[offset : offset + 640], audio.input_format)
                )
                await asyncio.sleep(0.02)
        else:
            await session.interrupt()
            await _live_wait(
                run, lambda: not session._active and not session._resetting
            )
            await session.submit_text("三加四等于几？只说答案。")
        await _live_wait(
            run,
            lambda: any(
                isinstance(e, RealtimeResponseEvent)
                and e.response_id != old
                and ("7" in e.text or "七" in e.text)
                for e in observer.events
            ),
        )
        assert audio.interrupted > 0
        assert not [e for e in observer.events if isinstance(e, ErrorEvent)]
    finally:
        await session.stop()
        await run


@pytest.mark.skipif(
    os.getenv("LALK_LIVE_WORKER") != "1",
    reason="Set LALK_LIVE_WORKER=1 and BUMBLEHIVE_* for a real worker provider",
)
async def test_live_real_worker_bidirectional_round_trip(tmp_path):
    await check_real_worker_round_trip(tmp_path, live_model)
