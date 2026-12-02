"""Opt-in OpenAI checks; synthetic content, no microphone or existing files."""

import asyncio
import os
import wave

import pytest

from lalk import RealtimeSession
from lalk.audio import AudioChunk
from lalk.observability import (
    ErrorEvent,
    RealtimeResponseEvent,
)
from lalk.realtime import OpenAIRealtime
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
