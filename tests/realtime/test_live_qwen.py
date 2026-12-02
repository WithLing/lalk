"""Opt-in network smoke: synthetic prompts only, no microphone or project files."""

# ruff: noqa: ASYNC110

import asyncio
import os

import pytest

from lalk import RealtimeSession
from lalk.observability import RealtimeResponseEvent
from lalk.realtime import QwenRealtime
from tests.realtime.helpers import Audio, Observer

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("LALK_LIVE_QWEN") != "1",
        reason="Set LALK_LIVE_QWEN=1 to use Qwen API",
    ),
]


@pytest.mark.skipif(
    not os.getenv("LALK_TEST_AUDIO"),
    reason="Provide a synthetic 16 kHz PCM WAV fixture",
)
async def test_live_qwen_voice_input():
    import wave

    from lalk.audio import AudioChunk
    from lalk.observability import TranscriptEvent

    with wave.open(os.environ["LALK_TEST_AUDIO"], "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (
            16000,
            1,
            2,
        )
        pcm = wav.readframes(wav.getnframes())
    audio, observer = Audio(), Observer()
    model = QwenRealtime(
        api_key=os.environ["DASHSCOPE_API_KEY"],
        url=os.getenv(
            "QWEN_REALTIME_URL", "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
        ),
        model=os.getenv("QWEN_REALTIME_MODEL", "qwen-audio-3.1-realtime-flash"),
        voice=os.getenv("QWEN_REALTIME_VOICE", "longanqian_v3.1"),
        instructions="用中文简短回答语音中的问题。",
    )
    session = RealtimeSession(audio=audio, model=model, observers=[observer])
    task = asyncio.create_task(session.run())
    try:
        async with asyncio.timeout(45):
            ready = asyncio.create_task(observer.ready.wait())
            try:
                await asyncio.wait({ready, task}, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    await task
            finally:
                ready.cancel()
                await asyncio.gather(ready, return_exceptions=True)
            # Include trailing silence for server VAD, keeping the microphone cadence.
            for offset in range(0, len(pcm) + 32000, 640):
                chunk = pcm[offset : offset + 640] if offset < len(pcm) else b"\0" * 640
                audio.input.put_nowait(AudioChunk(chunk, audio.input_format))
                await asyncio.sleep(0.02)
            while not any(
                isinstance(e, RealtimeResponseEvent) and e.kind == "done"
                for e in observer.events
            ):
                await asyncio.sleep(0.02)
            assert any(
                isinstance(e, TranscriptEvent) and e.text for e in observer.events
            )
            assert any(
                isinstance(e, RealtimeResponseEvent)
                and ("7" in e.text or "七" in e.text)
                for e in observer.events
            )
            assert audio.written
    finally:
        await session.stop()
        await task


async def _live_wait(task, predicate, deadline_secs=45):
    async with asyncio.timeout(deadline_secs):
        while not predicate():
            if task.done():
                await task
                raise AssertionError("Session stopped before the expected event")
            await asyncio.sleep(0.02)


def _live_model(**settings):
    return QwenRealtime(
        api_key=os.environ["DASHSCOPE_API_KEY"],
        url=os.getenv(
            "QWEN_REALTIME_URL", "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
        ),
        model=os.getenv("QWEN_REALTIME_MODEL", "qwen-audio-3.1-realtime-flash"),
        voice=os.getenv("QWEN_REALTIME_VOICE", "longanqian_v3.1"),
        proxy=os.getenv("QWEN_REALTIME_PROXY"),
        speech_rate=1.1,
        enable_speech_emotion=True,
        output_language="zh",
        **settings,
    )


async def test_live_qwen_interrupt_and_context_during_generation():
    from lalk.realtime import BackgroundMessage

    model = _live_model(instructions="用中文回答。遵守用户的数数要求。")
    audio, observer = Audio(), Observer()
    session = RealtimeSession(audio=audio, model=model, observers=[observer])
    task = asyncio.create_task(session.run())
    try:
        await _live_wait(task, observer.ready.is_set)
        await session.submit_text("从1数到100，每个数字单独读出来，不要省略。")
        await _live_wait(task, lambda: bool(audio.written) and bool(session._active))
        old_response = session._active
        # Write context while a real provider response is still generating.
        session._queue.put_nowait(
            (
                "background",
                BackgroundMessage("fixture", "run", "message", "合成代号是蓝鲸829。"),
            )
        )
        await _live_wait(task, lambda: model._confirmed >= 2)
        await session.interrupt()
        await _live_wait(task, lambda: not session._active and not session._resetting)
        await asyncio.sleep(0.5)
        assert not session._requested and not session._active
        assert not session._pending
        assert any(
            isinstance(e, RealtimeResponseEvent)
            and e.response_id == old_response
            and e.status == "cancelled"
            for e in observer.events
        )
        await session.submit_text("后台消息里的合成代号是什么？只读出代号。")
        await _live_wait(
            task,
            lambda: any(
                isinstance(e, RealtimeResponseEvent) and "829" in e.text
                for e in observer.events
            ),
        )
        await _live_wait(task, lambda: not session._active and not session._playing_ids)
        assert not session._pending
        print("live: cancellation and context delivery during generation passed")
    finally:
        await session.stop()
        await task


@pytest.mark.skipif(
    not os.getenv("LALK_TEST_AUDIO"),
    reason="Provide a synthetic 16 kHz PCM WAV fixture",
)
async def test_live_qwen_voice_barge_in_keeps_next_turn():
    import wave

    from lalk.audio import AudioChunk
    from lalk.observability import SpeechEvent, SpeechState, TranscriptEvent

    with wave.open(os.environ["LALK_TEST_AUDIO"], "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (
            16000,
            1,
            2,
        )
        pcm = wav.readframes(wav.getnframes())
    audio, observer = Audio(), Observer()
    session = RealtimeSession(
        audio=audio,
        model=_live_model(instructions="用中文回答。新问题优先，算术问题只说答案。"),
        observers=[observer],
    )
    task = asyncio.create_task(session.run())
    try:
        await _live_wait(task, observer.ready.is_set)
        await session.submit_text("从1数到100，每个数字单独读出来，不要省略。")
        await _live_wait(task, lambda: bool(audio.written) and bool(session._active))
        old_response = session._active
        baseline_interrupts = audio.interrupted
        for offset in range(0, len(pcm) + 32000, 640):
            chunk = pcm[offset : offset + 640] if offset < len(pcm) else b"\0" * 640
            audio.input.put_nowait(AudioChunk(chunk, audio.input_format))
            await asyncio.sleep(0.02)
        await _live_wait(
            task,
            lambda: any(
                isinstance(e, RealtimeResponseEvent)
                and e.response_id != old_response
                and e.kind == "text"
                and ("7" in e.text or "七" in e.text)
                for e in observer.events
            ),
        )
        assert audio.interrupted > baseline_interrupts
        assert any(
            isinstance(e, SpeechEvent) and e.state == SpeechState.STARTED
            for e in observer.events
        )
        assert any(isinstance(e, TranscriptEvent) and e.text for e in observer.events)
        await _live_wait(task, lambda: not session._active and not session._playing_ids)
        await asyncio.sleep(0.3)
        assert not session._requested and not session._awaiting_user
        print("live: voice barge-in and next-turn answer passed")
    finally:
        await session.stop()
        await task


@pytest.mark.skipif(
    os.getenv("LALK_LIVE_WORKER") != "1",
    reason="Set LALK_LIVE_WORKER=1 and BUMBLEHIVE_* for a real worker provider",
)
async def test_live_real_worker_reads_file_and_continues_same_task(tmp_path):
    await check_real_worker_round_trip(tmp_path, _live_model)


async def check_real_worker_round_trip(tmp_path, model_factory):
    import json

    from lalk_server.realtime_prompts import build_realtime_instructions
    from lalk_server.subagents import SubagentSessions

    from lalk.observability import RealtimeResponseEvent
    from lalk.realtime import HistoryMessage

    reports = []
    session = None

    async def deliver(parent, message):
        reports.append(message)
        await session.post_background(message)
        return True

    service = SubagentSessions(tmp_path / "children", lambda _: None, deliver)
    await service.configure(
        {
            "provider": {
                "model": os.environ["BUMBLEHIVE_MODEL"],
                "api_key": os.environ["BUMBLEHIVE_API_KEY"],
                "base_url": os.environ["BUMBLEHIVE_BASE_URL"],
            },
            "agent": {"tool_names": ["read_file", "list_dir"], "skill_names": []},
            "runtime": {"workspace": str(tmp_path)},
        }
    )
    (tmp_path / "README.md").write_text("Synthetic project identifier: sea952")
    audio, observer = Audio(), Observer()
    session = RealtimeSession(
        audio=audio,
        model=model_factory(instructions=build_realtime_instructions()),
        tools=service.tools("parent"),
        history=[
            HistoryMessage("user", "记住我们之前约定的校验码是 184。"),
            HistoryMessage("assistant", "记住了，校验码 184。"),
        ],
        observers=[observer],
    )
    task = asyncio.create_task(session.run())
    try:
        await _live_wait(task, observer.ready.is_set)
        await session.submit_text("我们之前约定的校验码是多少？只说数字。")
        await _live_wait(
            task,
            lambda: any(
                isinstance(e, RealtimeResponseEvent) and "184" in e.text
                for e in observer.events
            ),
        )
        await _live_wait(task, lambda: not session._active and not session._playing_ids)
        await session.submit_text(
            "请用 sub_agent 读取当前工作目录 README.md 并报告项目代号。"
        )
        await _live_wait(task, lambda: any(m.kind == "completed" for m in reports), 90)
        assert "952" in reports[-1].content
        child = reports[-1].task_id
        await _live_wait(
            task,
            lambda: any(
                isinstance(e, RealtimeResponseEvent) and "952" in e.text
                for e in observer.events
            ),
        )
        await session.submit_text(
            f"请通过 send_message 给任务 {child} 追加要求："
            "根据刚读到的内容，仅回答项目代号。"
        )
        await _live_wait(
            task, lambda: len([m for m in reports if m.kind == "completed"]) >= 2, 90
        )
        assert len(service.children) == 1
        assert "952" in json.dumps(await service.history("parent", child))
    finally:
        await session.stop()
        await task
        await service.close()
