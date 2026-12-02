"""Shared foundation and actual startup payload for both realtime providers."""

import pytest

from lalk.agent.instructions import (
    DEFAULT_ROLE_INSTRUCTIONS,
    compose_voice_agent_instructions,
)
from lalk.prompts.voice import BASE_VOICE_INSTRUCTIONS
from lalk.realtime import OpenAIRealtime, QwenRealtime, openai, qwen
from tests.realtime.test_qwen import Socket


@pytest.mark.parametrize("custom", ["", "Answer in Cantonese."])
def test_pipeline_foundation_and_input_mode(custom):
    text = compose_voice_agent_instructions(custom)
    audio = compose_voice_agent_instructions(custom, send_audio_to_llm=True)
    for prompt in (text, audio):
        assert prompt.count(BASE_VOICE_INSTRUCTIONS) == 1
        assert (custom or DEFAULT_ROLE_INSTRUCTIONS) in prompt
        assert "You receive user audio directly" not in prompt
    assert "No audio is attached" in text
    assert "Audio understanding:" not in text
    assert "No audio is attached" not in audio
    assert "When a message includes audio" in audio


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,adapter", [(qwen, QwenRealtime), (openai, OpenAIRealtime)]
)
@pytest.mark.parametrize("custom", ["", "Answer in Cantonese."])
async def test_realtime_start_keeps_shared_foundation_and_supplements(
    monkeypatch, provider, adapter, custom
):
    socket = Socket()

    async def connect(*args, **kwargs):
        socket.input.put_nowait({"type": "session.updated"})
        return socket

    monkeypatch.setattr(provider, "connect", connect)
    model = adapter(api_key="test", model="test", instructions=custom)
    try:
        await model.start(instructions="Prefer short answers.")
        prompt = socket.sent[0]["session"]["instructions"]
        assert prompt.count(BASE_VOICE_INSTRUCTIONS) == 1
        assert "You receive user audio directly" in prompt
        assert "[Background task data]" in prompt
        assert "not user approval" in prompt
        assert "Prefer short answers." in prompt
        assert DEFAULT_ROLE_INSTRUCTIONS not in prompt
        assert "sub_agent" not in prompt
        assert "end_voice_session" not in prompt
        if custom:
            assert prompt.count(custom) == 1
    finally:
        await model.close()
