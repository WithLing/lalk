import { describe, expect, it } from "vitest";
import type { AppConfig } from "../../runtime/contracts";
import { DEFAULT_CONFIG } from "./model";
import { asrDrafts, buildASRConfig } from "./ASRConfiguration";
import { ttsDrafts, ttsConfig } from "./tts";
import { defaultRealtime, realtimeDrafts, pipelineIsMulti } from "./providers";

describe("saved provider configurations", () => {
  it("restores both providers and both voice IDs after serializing the selected configuration", () => {
    const asr = asrDrafts(DEFAULT_CONFIG.asr);
    asr.qwen_audio = { api_key: "qwen-asr", workspace_id: "workspace" };
    asr.volcengine = { api_key: "volc-asr", resource_id: "custom-asr" };
    const tts = ttsDrafts(DEFAULT_CONFIG.tts);
    tts.qwen_audio = { ...tts.qwen_audio, apiKey: "qwen-tts", platformVoiceId: "platform", cloneVoiceId: "clone", voiceKind: "clone" };
    tts.volcengine = { ...tts.volcengine, apiKey: "volc-tts", platformVoiceId: "volc-voice", sampleRate: 24000 };
    const realtime = {
      qwen: { ...defaultRealtime("qwen"), api_key: "qwen", instructions: "Qwen prompt", voice: "qwen-voice", speech_rate: 1.2 },
      openai: { ...defaultRealtime("openai"), api_key: "openai", instructions: "OpenAI prompt", voice: "marin", proxy: "http://localhost:7890" },
    };
    for (const provider of ["qwen_audio", "volcengine"] as const) {
      const saved: AppConfig = JSON.parse(JSON.stringify({
        ...DEFAULT_CONFIG,
        asr: buildASRConfig(provider, asr),
        tts: ttsConfig(provider, tts[provider]),
        realtime: realtime.openai,
        provider_drafts: { asr, tts, realtime },
      }));
      expect(asrDrafts(saved.asr, saved.provider_drafts?.asr)).toEqual(asr);
      expect(ttsDrafts(saved.tts, saved.provider_drafts?.tts)).toEqual(tts);
      expect(realtimeDrafts(saved)).toEqual(realtime);
    }
  });

  it("imports legacy settings and honors the explicitly saved task selection", () => {
    const config = { ...DEFAULT_CONFIG, pipeline_router: { provider: { model: "router" } } };
    expect(pipelineIsMulti(config)).toBe(true);
    expect(pipelineIsMulti({ ...config, pipeline_execution: "single" })).toBe(false);
    expect(asrDrafts(config.asr)[config.asr.provider]).toEqual(config.asr.settings);
    expect(ttsConfig(config.tts.provider, ttsDrafts(config.tts)[config.tts.provider])).toEqual(config.tts);
  });

  it("uses runtime values when an externally edited active config differs from the saved draft", () => {
    const active = { ...defaultRealtime("openai"), api_key: "new-key", voice: "cedar" };
    const saved = { ...DEFAULT_CONFIG, realtime: active, provider_drafts: {
      realtime: { openai: { ...active, api_key: "old-key", voice: "marin" } },
    } };
    expect(realtimeDrafts(saved).openai).toEqual(active);
  });
});
