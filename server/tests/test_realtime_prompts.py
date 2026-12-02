import pytest
from lalk_server.config import AppConfig
from lalk_server.realtime_prompts import (
    ROUTER_INSTRUCTIONS,
    build_realtime_instructions,
)
from lalk_server.runtime import RuntimeController
from lalk_server.subagents import Child

from lalk.prompts.voice import BASE_VOICE_INSTRUCTIONS


def test_supplement_never_replaces_base_or_collaboration_rules():
    assert build_realtime_instructions("  ") == build_realtime_instructions()
    custom = "用英文回复，担任旅行助手。"
    result = build_realtime_instructions(custom)
    assert BASE_VOICE_INSTRUCTIONS not in result
    assert result.startswith(ROUTER_INSTRUCTIONS.strip())
    assert ROUTER_INSTRUCTIONS.strip() in result
    assert result.endswith(custom)
    assert result.index(ROUTER_INSTRUCTIONS.strip()) < result.index(custom)


@pytest.mark.parametrize("provider", ["qwen", "openai"])
def test_dynamic_task_data_does_not_enter_system_instructions(
    tmp_path, config_data, provider
):
    controller = RuntimeController(tmp_path / "config.json")
    cfg = AppConfig.model_validate(
        {
            **config_data,
            "mode": "realtime",
            "asr": None,
            "tts": None,
            "realtime": {
                "provider": provider,
                "model": "test",
                "api_key": "test",
                "instructions": "优先使用英文。",
            },
        }
    )
    child = Child(
        "task-1", controller.conversation_id, "task", result="TASK_RESULT_MARKER"
    )
    controller.subagents.children[child.task_id] = child
    controller._realtime_messages = [
        {"role": "user", "content": "[Background task data]\nTASK_RESULT_MARKER"}
    ]
    session = controller._build_realtime(cfg)
    assert session._audio.output_format.sample_rate == 48_000
    instructions = session._model._settings["instructions"]
    assert instructions.count(BASE_VOICE_INSTRUCTIONS) == 1
    assert ROUTER_INSTRUCTIONS.strip() in instructions
    assert "优先使用英文。" in instructions
    assert "TASK_RESULT_MARKER" not in instructions
    assert "TASK_RESULT_MARKER" in session._history[0].content
    assert "TASK_RESULT_MARKER" not in session._history[-1].content
    assert '"tasks"' not in session._history[-1].content
    assert session._history[-1].role == "user"
    assert session._history[-1].content.startswith("[Background task data]")
    assert cfg.realtime.instructions == "优先使用英文。"


def test_worker_keeps_bumblehive_baseline_with_custom_preferences():
    from bumblehive.agent.context.builder import load_prompt
    from lalk_server.realtime_prompts import (
        WORKER_INSTRUCTIONS,
        build_worker_instructions,
    )

    baseline = load_prompt("agent_instructions.md").strip()
    for custom in ("", "使用中文交付测试结果。"):
        result = build_worker_instructions(custom)
        assert result.startswith(baseline)
        assert BASE_VOICE_INSTRUCTIONS not in result
        assert "Speech interface:" not in result
        assert WORKER_INSTRUCTIONS.strip() in result
        if custom:
            assert result.endswith(custom)
