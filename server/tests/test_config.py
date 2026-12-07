import json
from pathlib import Path

import pytest
from lalk_server.config import (
    AppConfig,
    load_config,
    save_config,
)


@pytest.mark.asyncio
async def test_volcengine_asr_round_trip(tmp_path, config_data):
    config_data["asr"] = {
        "provider": "volcengine", "settings": {"api_key": "seed-key"},
    }
    config = AppConfig.model_validate(config_data)
    assert config.asr.settings.resource_id == "volc.seedasr.sauc.duration"
    path = tmp_path / "config.json"
    await save_config(path, config)
    assert load_config(path) == config
    config_data["asr"]["settings"]["workspace_id"] = "wrong-provider-field"
    with pytest.raises(ValueError):
        AppConfig.model_validate(config_data)


@pytest.mark.asyncio
@pytest.mark.parametrize("send_audio_to_llm", [False, True])
async def test_config_round_trip_preserves_api_keys(
    tmp_path: Path,
    app_config: AppConfig,
    send_audio_to_llm: bool,
) -> None:
    path = tmp_path / "nested" / "config.json"
    app_config = app_config.model_copy(update={"send_audio_to_llm": send_audio_to_llm})

    await save_config(path, app_config)

    assert load_config(path) == app_config
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["asr"]["settings"]["api_key"] == "asr-secret"
    assert saved["tts"]["settings"]["api_key"] == "tts-secret"
    assert saved["bumblehive"]["provider"]["api_key"] == "agent-secret"
    assert path.stat().st_mode & 0o777 == 0o600


def test_invalid_config_is_not_silently_replaced(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"tts": {}}), encoding="utf-8")

    with pytest.raises(ValueError):
        load_config(path)


@pytest.mark.asyncio
async def test_noise_suppression_defaults_off_and_round_trips(
    app_config: AppConfig,
    tmp_path: Path,
) -> None:
    assert app_config.audio.noise_suppression is False
    app_config.audio.noise_suppression = True
    path = tmp_path / "config.json"
    await save_config(path, app_config)
    assert load_config(path).audio.noise_suppression is True


def test_vad_input_level_gate_has_one_bounded_setting(
    config_data: dict[str, object],
) -> None:
    config = AppConfig.model_validate(config_data)
    assert config.vad.min_input_level == 0.0
    assert config.vad.adaptive_input_level is True

    vad = config_data["vad"]
    assert isinstance(vad, dict)
    vad["min_input_level"] = 0.2
    assert AppConfig.model_validate(config_data).vad.min_input_level == 0.2

    vad["min_input_level"] = 1.1
    with pytest.raises(ValueError):
        AppConfig.model_validate(config_data)


def test_semantic_turn_detection_has_pipecat_timing_defaults(
    config_data: dict[str, object],
) -> None:
    config = AppConfig.model_validate(config_data)

    assert config.vad.speech_end_ms == 300
    assert config.turn_detection.incomplete_timeout_ms == 3000

    config_data["turn_detection"] = {"incomplete_timeout_ms": 0}
    with pytest.raises(ValueError):
        AppConfig.model_validate(config_data)


def test_interruption_filter_is_configurable(
    config_data: dict[str, object],
) -> None:
    config = AppConfig.model_validate(config_data)
    assert config.interruption.backchannel_filter_enabled is True
    assert config.interruption.backchannel_phrases is None

    config_data["interruption"] = {
        "backchannel_filter_enabled": False,
        "backchannel_phrases": ["嗯哼", "うんうん"],
    }
    interruption = AppConfig.model_validate(config_data).interruption

    assert interruption.backchannel_filter_enabled is False
    assert interruption.backchannel_phrases == ["嗯哼", "うんうん"]


def test_flat_provider_settings_are_rejected(config_data: dict[str, object]) -> None:
    asr = config_data["asr"]
    assert isinstance(asr, dict)
    settings = asr.pop("settings")
    assert isinstance(settings, dict)
    asr.update(settings)

    with pytest.raises(ValueError):
        AppConfig.model_validate(config_data)


def test_asr_workspace_id_is_optional(config_data: dict[str, object]) -> None:
    asr = config_data["asr"]
    assert isinstance(asr, dict)
    settings = asr["settings"]
    assert isinstance(settings, dict)
    settings.pop("workspace_id")

    config = AppConfig.model_validate(config_data)

    assert config.asr.settings.workspace_id == ""


def test_bumblehive_api_key_is_required(config_data: dict[str, object]) -> None:
    bumblehive = config_data["bumblehive"]
    assert isinstance(bumblehive, dict)
    provider = bumblehive["provider"]
    assert isinstance(provider, dict)
    provider.pop("api_key")

    with pytest.raises(ValueError, match="bumblehive.provider.api_key is required"):
        AppConfig.model_validate(config_data)


@pytest.mark.parametrize("field", ["opening_enabled", "send_audio_to_llm"])
def test_session_option_is_disabled_by_default_and_requires_a_boolean(
    config_data: dict[str, object],
    field: str,
) -> None:
    assert getattr(AppConfig.model_validate(config_data), field) is False

    config_data[field] = True
    assert getattr(AppConfig.model_validate(config_data), field) is True

    config_data[field] = 1
    with pytest.raises(ValueError):
        AppConfig.model_validate(config_data)


@pytest.mark.parametrize("legacy_flag", [None, False, True])
def test_custom_content_ignores_legacy_switch(config_data, legacy_flag):
    if legacy_flag is not None:
        config_data["personalization_enabled"] = legacy_flag
    config_data["bumblehive"]["agent"] = {
        "instructions": "  Be concise.  ",
        "dynamic_context": {"company": "Example"},
        "tool_names": [],
    }
    config = AppConfig.model_validate(config_data)
    assert "personalization_enabled" not in config.model_dump()
    assert config.bumblehive["agent"] == {
        "instructions": "Be concise.",
        "dynamic_context": {"company": "Example"},
        "tool_names": [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [
    {"instructions": "Be concise."},
    {"dynamic_context": {"company": "Example"}},
    {"instructions": "Be concise.", "dynamic_context": {"company": "Example"}},
])
async def test_custom_content_save_reload_and_clear(tmp_path, config_data, agent):
    config_data["personalization_enabled"] = False
    config_data["bumblehive"]["agent"] = agent
    path = tmp_path / "config.json"
    await save_config(path, AppConfig.model_validate(config_data))
    saved = json.loads(path.read_text())
    assert "personalization_enabled" not in saved
    assert load_config(path).bumblehive["agent"] == agent
    saved["bumblehive"]["agent"] = {
        "instructions": "  ", "dynamic_context": {}, "tool_names": []
    }
    await save_config(path, AppConfig.model_validate(saved))
    assert load_config(path).bumblehive["agent"] == {"tool_names": []}


def test_inactivity_policy_uses_one_optional_shape(
    config_data: dict[str, object],
) -> None:
    assert AppConfig.model_validate(config_data).inactivity_policy is None

    config_data["inactivity_policy"] = {
        "timeout_seconds": 0.1,
        "max_followups": 3,
    }
    policy = AppConfig.model_validate(config_data).inactivity_policy

    assert policy is not None
    assert policy.timeout_seconds == 0.1
    assert policy.max_followups == 3
    assert policy.on_exhausted == "wait"


@pytest.mark.parametrize(
    "inactivity_policy",
    [
        {"timeout_seconds": 0, "max_followups": 1},
        {"timeout_seconds": 1, "max_followups": 0},
        {"timeout_seconds": 1, "max_followups": 1.5},
        {"timeout_seconds": 1, "max_followups": 1, "on_exhausted": "invalid"},
        {"timeout_seconds": 1, "max_followups": 1, "enabled": True},
    ],
)
def test_invalid_inactivity_policy_is_rejected(
    config_data: dict[str, object],
    inactivity_policy: dict[str, object],
) -> None:
    config_data["inactivity_policy"] = inactivity_policy

    with pytest.raises(ValueError):
        AppConfig.model_validate(config_data)


@pytest.mark.asyncio
async def test_pipeline_selection_and_provider_drafts_survive_reload(
    tmp_path, config_data
):
    router = {
        **config_data["bumblehive"],
        "agent": {"instructions": "Router preference"},
    }
    config_data["pipeline_router"] = router
    # Existing installations keep Multi until explicitly switched to Single.
    config = AppConfig.model_validate(config_data)
    assert config.pipeline_execution == "multi"
    data = config.model_dump()
    data["pipeline_execution"] = "single"
    data["provider_drafts"] = {
        "asr": {"volcengine": {"api_key": "saved-asr", "resource_id": "custom"}},
        "tts": {"qwen_audio": {"apiKey": "saved-tts", "cloneVoiceId": "clone"}},
        "realtime": {"openai": {"api_key": "", "instructions": "Unfinished setup"}},
    }
    path = tmp_path / "config.json"
    await save_config(path, AppConfig.model_validate(data))
    restored = load_config(path)
    assert restored.pipeline_execution == "single"
    assert restored.pipeline_router == router
    assert restored.provider_drafts.model_dump() == data["provider_drafts"]
    data = restored.model_dump()
    data["pipeline_execution"] = "multi"
    assert AppConfig.model_validate(data).pipeline_router == router


def test_only_active_pipeline_router_requires_complete_settings(config_data):
    config_data["pipeline_execution"] = "single"
    config_data["pipeline_router"] = {"provider": {"api_key": ""}}
    config = AppConfig.model_validate(config_data)
    assert config.pipeline_router == config_data["pipeline_router"]
    config_data["pipeline_execution"] = "multi"
    with pytest.raises(ValueError):
        AppConfig.model_validate(config_data)
    config_data["pipeline_router"] = None
    with pytest.raises(ValueError, match="multi requires pipeline_router"):
        AppConfig.model_validate(config_data)
