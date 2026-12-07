"""Application configuration and persistence."""

from pathlib import Path
from typing import Any, Literal

import bumblehive
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .storage import load_json, save_json


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AudioConfig(_ConfigModel):
    input_device: int | str | None = None
    output_device: int | str | None = None
    block_ms: int = Field(default=20, gt=0)
    capture_buffer_ms: int = Field(default=500, gt=0)
    latency: float | Literal["low", "high"] = "low"
    echo_cancellation: Literal["disabled", "preferred", "required"] = "preferred"
    noise_suppression: bool = False


class VADConfig(_ConfigModel):
    threshold: float = Field(default=0.7, ge=0, le=1)
    min_input_level: float = Field(default=0.0, ge=0, le=1)
    adaptive_input_level: bool = True
    speech_start_ms: int = Field(default=200, gt=0)
    speech_end_ms: int = Field(default=300, gt=0)


class TurnDetectionConfig(_ConfigModel):
    incomplete_timeout_ms: int = Field(default=3000, gt=0)


class InterruptionConfig(_ConfigModel):
    backchannel_filter_enabled: bool = True
    backchannel_phrases: list[str] | None = None


class QwenAudioASRSettings(_ConfigModel):
    api_key: str = Field(min_length=1)
    workspace_id: str = ""


class QwenAudioASRConfig(_ConfigModel):
    provider: Literal["qwen_audio"]
    settings: QwenAudioASRSettings


class VolcengineASRSettings(_ConfigModel):
    api_key: str = Field(min_length=1)
    resource_id: str = Field(default="volc.seedasr.sauc.duration", min_length=1)


class VolcengineASRConfig(_ConfigModel):
    provider: Literal["volcengine"]
    settings: VolcengineASRSettings


class VolcengineTTSSettings(_ConfigModel):
    api_key: str = Field(min_length=1)
    voice: str = "zh_female_vv_uranus_bigtts"
    resource_id: str = "seed-tts-2.0"
    sample_rate: Literal[8000, 16000, 22050, 24000, 32000, 44100, 48000] = 48000


class VolcengineTTSConfig(_ConfigModel):
    provider: Literal["volcengine"]
    settings: VolcengineTTSSettings


class QwenAudioTTSSettings(_ConfigModel):
    api_key: str = Field(min_length=1)
    workspace_id: str = ""
    voice: str = Field(default="longanhuan_v3.6", min_length=1)
    voice_kind: Literal["platform", "clone"] = "platform"
    sample_rate: Literal[8000, 16000, 22050, 24000, 44100, 48000] = 48000


class QwenAudioTTSConfig(_ConfigModel):
    provider: Literal["qwen_audio"]
    settings: QwenAudioTTSSettings


class ConversationInactivityConfig(_ConfigModel):
    timeout_seconds: float = Field(gt=0)
    max_followups: int = Field(gt=0, strict=True)
    on_exhausted: Literal["wait", "stop", "farewell"] = "wait"


class RealtimeConfig(_ConfigModel):
    provider: Literal["qwen", "openai"] = "qwen"
    api_key: str = Field(min_length=1)
    model: str = Field(min_length=1)
    url: str | None = None
    voice: str | None = None
    proxy: str | None = None
    instructions: str = ""  # Supplemental preferences; server base rules always apply.
    speech_rate: float = Field(default=1.0, ge=0.5, le=2.0)
    enable_speech_emotion: bool = True
    output_language: str = "zh"
    transcription_model: str = "gpt-4o-mini-transcribe"


class ProviderDrafts(_ConfigModel):
    """Saved editor values; only the selected runtime config must be complete."""

    asr: dict[str, dict[str, Any]] = Field(default_factory=dict)
    tts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    realtime: dict[str, dict[str, Any]] = Field(default_factory=dict)


class AppConfig(_ConfigModel):
    mode: Literal["pipeline", "realtime"] = "pipeline"
    realtime: RealtimeConfig | None = None
    pipeline_execution: Literal["single", "multi"] = "single"
    pipeline_router: dict[str, Any] | None = None
    provider_drafts: ProviderDrafts = Field(default_factory=ProviderDrafts)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    vad: VADConfig = Field(default_factory=VADConfig)
    turn_detection: TurnDetectionConfig = Field(default_factory=TurnDetectionConfig)
    interruption: InterruptionConfig = Field(default_factory=InterruptionConfig)
    asr: QwenAudioASRConfig | VolcengineASRConfig | None = Field(
        default=None, discriminator="provider"
    )
    bumblehive: dict[str, Any]
    opening_enabled: bool = Field(default=False, strict=True)
    send_audio_to_llm: bool = Field(default=False, strict=True)
    tts: VolcengineTTSConfig | QwenAudioTTSConfig | None = Field(
        default=None, discriminator="provider"
    )
    inactivity_policy: ConversationInactivityConfig | None = None

    @model_validator(mode="after")
    def validate_mode(self):
        if self.mode == "pipeline" and (self.asr is None or self.tts is None):
            raise ValueError("pipeline requires asr and tts")
        if self.mode == "realtime" and self.realtime is None:
            raise ValueError("realtime configuration is required")
        if self.mode == "pipeline" and self.pipeline_execution == "multi":
            if self.pipeline_router is None:
                raise ValueError("multi requires pipeline_router")
            self.validate_bumblehive(self.pipeline_router)
        return self

    @model_validator(mode="before")
    @classmethod
    def normalize_agent_content(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        # Older configs used the presence of pipeline_router as the selector.
        normalized.setdefault(
            "pipeline_execution",
            "multi" if normalized.get("pipeline_router") is not None else "single",
        )
        # Legacy flags must not discard content that is still present.
        normalized.pop("personalization_enabled", None)
        bumblehive_config = normalized.get("bumblehive")
        if not isinstance(bumblehive_config, dict):
            return normalized
        agent = bumblehive_config.get("agent")
        if not isinstance(agent, dict):
            return normalized
        agent = dict(agent)
        instructions = agent.get("instructions")
        if isinstance(instructions, str):
            if instructions.strip():
                agent["instructions"] = instructions.strip()
            else:
                agent.pop("instructions", None)
        if agent.get("dynamic_context") == {}:
            agent.pop("dynamic_context", None)
        normalized["bumblehive"] = {**bumblehive_config, "agent": agent}
        return normalized

    @field_validator("bumblehive")
    @classmethod
    def validate_bumblehive(cls, value: dict[str, Any]) -> dict[str, Any]:
        config = bumblehive.BumblehiveConfig.from_mapping(value)
        if not config.provider.api_key:
            raise ValueError("bumblehive.provider.api_key is required")
        return value


def load_config(path: Path) -> AppConfig | None:
    """Load the current configuration, or return None when it does not exist."""

    data = load_json(path)
    return AppConfig.model_validate(data) if data is not None else None


async def save_config(path: Path, config: AppConfig) -> None:
    """Atomically replace the application configuration."""

    await save_json(path, config.model_dump(mode="json"))
