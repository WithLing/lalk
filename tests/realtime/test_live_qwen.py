"""Opt-in network smoke: synthetic prompts only, no microphone or project files."""

# ruff: noqa: ASYNC110

import asyncio
import os

import bumblehive
import pytest
from bumblehive.providers import ModelProvider, ModelResponse, manager

from lalk import RealtimeSession
from lalk.agent import SubAgentTool
from lalk.observability import BackgroundTaskEvent, RealtimeResponseEvent
from lalk.realtime import QwenRealtime, Tool
from tests.realtime.helpers import Audio, Observer

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("LALK_LIVE_QWEN") != "1",
        reason="Set LALK_LIVE_QWEN=1 to use Qwen API",
    ),
]


async def test_live_qwen_tools_worker_and_audio(monkeypatch, tmp_path):
    release_worker, worker_started = asyncio.Event(), asyncio.Event()
    ordinary_called = asyncio.Event()

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            worker_started.set()
            await release_worker.wait()
            return ModelResponse(content="合成测试任务的结果是青鸟731。")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

    async def get_test_number():
        ordinary_called.set()
        return {"test_number": "4826"}

    monkeypatch.setattr(manager, "OpenAIChatCompletionsProvider", Provider)
    model = QwenRealtime(
        api_key=os.environ["DASHSCOPE_API_KEY"],
        url=os.getenv(
            "QWEN_REALTIME_URL", "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
        ),
        model=os.getenv("QWEN_REALTIME_MODEL", "qwen-audio-3.1-realtime-flash"),
        voice=os.getenv("QWEN_REALTIME_VOICE", "longanqian_v3.1"),
        instructions="这是合成内容测试。用户要求调用工具时必须实际调用。用中文简短回复。",
    )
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
            model=model,
            observers=[observer],
            tools=[
                SubAgentTool(runtime),
                Tool(
                    "get_test_number",
                    "读取合成测试数字",
                    {"type": "object", "properties": {}},
                    get_test_number,
                ),
            ],
        )
        task = asyncio.create_task(session.run())
        try:
            async with asyncio.timeout(75):
                ready_task = asyncio.create_task(observer.ready.wait())
                try:
                    await asyncio.wait(
                        {ready_task, task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if task.done():
                        await task
                finally:
                    ready_task.cancel()
                    await asyncio.gather(ready_task, return_exceptions=True)
                await session.submit_text(
                    "请立即调用 sub_agent，任务是生成一条合成测试结论。"
                    "提交后等我下一句话。"
                )
                await worker_started.wait()
                # Wait for the receipt response to finish before the next user text.
                while session._active or session._requested or session._writes_pending:
                    await asyncio.sleep(0.02)  # noqa: ASYNC110
                await session.submit_text(
                    "后台先继续工作。现在请调用 get_test_number 并读出返回的数字。"
                )
                await ordinary_called.wait()
                while not any(
                    isinstance(e, RealtimeResponseEvent) and "4826" in e.text
                    for e in observer.events
                ):
                    await asyncio.sleep(0.02)  # noqa: ASYNC110
                assert not release_worker.is_set()
                release_worker.set()
                while not any(
                    isinstance(e, RealtimeResponseEvent) and "731" in e.text
                    for e in observer.events
                ):
                    await asyncio.sleep(0.02)  # noqa: ASYNC110
                assert any(
                    isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
                    for e in observer.events
                )
                assert audio.written
        finally:
            release_worker.set()
            await session.stop()
            await task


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
    import time

    from lalk.observability import ToolCallStartedEvent

    (tmp_path / "README.md").write_text(
        "# 合成测试项目\n这是用于记录气温的演示项目，项目代号是海鸥684。\n"
        "支持环境：dev 和 prod；没有指定环境时必须向 parent 询问，然后结束这一轮。\n",
        encoding="utf-8",
    )
    config = {
        "provider": {
            "model": os.environ["BUMBLEHIVE_MODEL"],
            "api_key": os.environ["BUMBLEHIVE_API_KEY"],
            "base_url": os.environ["BUMBLEHIVE_BASE_URL"],
        },
        "agent": {
            "tool_names": ["read_file", "list_dir"],
            "skill_names": [],
            "instructions": (
                "这是合成验收测试。只读取工作目录的 README.md。"
                "用中文回答，不做无关检查。按文件里的验收要求，缺环境时用 "
                "send_message 向 parent 询问并设置 request_reply=True，然后结束本轮。"
                "收到环境选择后回报项目代号和所选环境，不再追问。"
            ),
        },
        "runtime": {"workspace": str(tmp_path), "max_iterations": 8},
    }
    async with bumblehive.BumblehiveRuntime.from_config(config) as runtime:
        audio, observer = Audio(), Observer()
        component = SubAgentTool(runtime)
        session = RealtimeSession(
            audio=audio,
            model=model_factory(
                instructions=(
                    "用中文简短回答。复杂文件任务交给后台助手。"
                    f"worker 工作目录是 {tmp_path}。"
                    "收到后台的问题时询问用户，把用户回答送回对应任务。"
                )
            ),
            tools=[component],
            observers=[observer],
        )
        task = asyncio.create_task(session.run())
        try:
            await _live_wait(task, observer.ready.is_set)
            start = time.monotonic()
            await session.submit_text("帮我读一下当前项目的 README，看看它是做什么的。")
            await _live_wait(
                task,
                lambda: any(
                    isinstance(e, BackgroundTaskEvent) and e.kind == "started"
                    for e in observer.events
                ),
            )
            delegated_ms = round((time.monotonic() - start) * 1000)
            await _live_wait(
                task,
                lambda: any(
                    isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
                    for e in observer.events
                ),
                deadline_secs=90,
            )
            assert not [
                e.content
                for e in observer.events
                if isinstance(e, BackgroundTaskEvent) and e.kind == "failed"
            ]
            questions = [
                e
                for e in observer.events
                if isinstance(e, BackgroundTaskEvent)
                and e.kind == "message"
                and e.request_reply
            ]
            assert questions, "worker must ask parent for missing environment"
            task_id = questions[0].task_id
            await _live_wait(
                task,
                lambda: (
                    any(
                        isinstance(e, RealtimeResponseEvent) and "环境" in e.text
                        for e in observer.events
                    )
                    and not session._active
                    and not session._requested
                    and not session._writes_pending
                ),
            )
            await session.submit_text("选 prod，请把这个答案告诉刚才的后台助手。")
            await _live_wait(
                task,
                lambda: (
                    len(
                        [
                            e
                            for e in observer.events
                            if isinstance(e, BackgroundTaskEvent)
                            and e.kind == "completed"
                        ]
                    )
                    == 2
                ),
                deadline_secs=90,
            )
            reports = [
                e
                for e in observer.events
                if isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
            ]
            assert {e.task_id for e in reports} == {task_id}
            assert (
                "684" in reports[-1].content and "prod" in reports[-1].content.lower()
            )
            assert any(
                isinstance(e, ToolCallStartedEvent) and e.name == "send_message"
                for e in observer.events
            )
            await _live_wait(
                task,
                lambda: any(
                    isinstance(e, RealtimeResponseEvent)
                    and "684" in e.text
                    and "prod" in e.text.lower()
                    for e in observer.events
                ),
            )
            assert audio.written
            print(f"live: real worker round trip passed; dispatch={delegated_ms}ms")
        finally:
            await session.stop()
            await task


async def test_live_silent_progress_and_pending_status(monkeypatch, tmp_path):
    from bumblehive.protocols import ToolCall

    entered, release_progress, release_result = (asyncio.Event() for _ in range(3))

    class Provider(ModelProvider):
        def __init__(self, **kwargs):
            pass

        async def generate(self, request):
            if request.messages[-1]["role"] != "tool":
                entered.set()
                await release_progress.wait()
                return ModelResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=[
                        ToolCall(
                            "progress",
                            "send_message",
                            {
                                "target": "parent",
                                "message": "正在核对合成资料，尚未完成。",
                                "request_reply": False,
                            },
                        )
                    ],
                )
            await release_result.wait()
            return ModelResponse(content="合成测试已完成，结果代号是海风952。")

        async def generate_stream(self, request, *, callbacks=None):
            return await self.generate(request)

        async def close(self):
            pass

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
            model=_live_model(
                instructions="用中文简短回答，依据实际回执与进度说明状态。"
            ),
            tools=[SubAgentTool(runtime)],
            observers=[observer],
        )
        task = asyncio.create_task(session.run())
        try:
            await _live_wait(task, observer.ready.is_set)
            await session.submit_text("请派后台助手整理合成资料，完成后告诉我。")
            await _live_wait(task, entered.is_set)
            await _live_wait(
                task,
                lambda: (
                    not session._active
                    and not session._requested
                    and not session._writes_pending
                    and not session._playing_ids
                ),
            )
            started_count = len(
                [
                    e
                    for e in observer.events
                    if isinstance(e, RealtimeResponseEvent) and e.kind == "started"
                ]
            )
            release_progress.set()
            await _live_wait(
                task,
                lambda: any(
                    isinstance(e, BackgroundTaskEvent) and e.kind == "message"
                    for e in observer.events
                ),
            )
            await _live_wait(task, lambda: not session._writes_pending)
            await asyncio.sleep(0.4)
            assert (
                len(
                    [
                        e
                        for e in observer.events
                        if isinstance(e, RealtimeResponseEvent) and e.kind == "started"
                    ]
                )
                == started_count
            )
            before = len(observer.events)
            await session.submit_text("后台任务完成了吗？请依据收到的进度简短回答。")
            await _live_wait(
                task,
                lambda: any(
                    isinstance(e, RealtimeResponseEvent) and e.kind == "text"
                    for e in observer.events[before:]
                ),
            )
            status = " ".join(
                e.text
                for e in observer.events[before:]
                if isinstance(e, RealtimeResponseEvent) and e.kind == "text"
            )
            assert any(
                word in status
                for word in (
                    "还没",
                    "未完成",
                    "尚未",
                    "还在",
                    "正在",
                    "还需要",
                    "核对中",
                )
            ), status
            assert not any(
                isinstance(e, BackgroundTaskEvent) and e.kind == "completed"
                for e in observer.events
            )
            print(f"live pending-status answer: {status}")
            release_result.set()
            await _live_wait(
                task,
                lambda: any(
                    isinstance(e, RealtimeResponseEvent) and "952" in e.text
                    for e in observer.events
                ),
            )
        finally:
            release_progress.set()
            release_result.set()
            await session.stop()
            await task
