import type { AppConfig, RealtimeConfig } from "../../runtime/contracts";

export const defaultRealtime = (provider: "qwen" | "openai") => ({
  provider,
  api_key: "",
  model:
    provider === "qwen"
      ? "qwen-audio-3.1-realtime-flash"
      : "gpt-realtime-2.1",
  url: null as string | null,
  voice: null as string | null,
  proxy: null as string | null,
  instructions: "",
  speech_rate: 1,
  enable_speech_emotion: true,
  output_language: "zh",
  transcription_model: "gpt-4o-mini-transcribe",
});

export function realtimeDrafts(config: AppConfig): Record<RealtimeConfig["provider"], RealtimeConfig> {
  const drafts = {
    qwen: defaultRealtime("qwen"),
    openai: defaultRealtime("openai"),
    ...config.provider_drafts?.realtime,
  };
  if (config.realtime) drafts[config.realtime.provider] = config.realtime;
  return drafts;
}

export function pipelineIsMulti(config: AppConfig): boolean {
  return (config.pipeline_execution ?? (config.pipeline_router ? "multi" : "single")) === "multi";
}
