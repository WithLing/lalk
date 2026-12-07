import type { AppConfig, TTSDraft } from "../../runtime/contracts";
import {
  resourceIdForVoiceKind,
  voiceKindFromResourceId,
} from "./model";

export type TTSProvider = AppConfig["tts"]["provider"];
export type { TTSDraft } from "../../runtime/contracts";

export function ttsDrafts(
  config: AppConfig["tts"],
  saved: Partial<Record<TTSProvider, TTSDraft>> = {},
): Record<TTSProvider, TTSDraft> {
  const empty = (): TTSDraft => ({
    apiKey: "",
    workspaceId: "",
    voiceKind: "platform",
    platformVoiceId: "",
    cloneVoiceId: "",
    sampleRate: 48000,
  });
  const drafts = {
    volcengine: empty(),
    qwen_audio: { ...empty(), platformVoiceId: "longanhuan_v3.6" },
    ...saved,
  };
  const kind =
    config.provider === "volcengine"
      ? voiceKindFromResourceId(config.settings.resource_id)
      : config.settings.voice_kind;
  drafts[config.provider] = {
    apiKey: config.settings.api_key,
    workspaceId:
      config.provider === "qwen_audio" ? config.settings.workspace_id : "",
    voiceKind: kind,
    platformVoiceId: kind === "platform" ? config.settings.voice : drafts[config.provider].platformVoiceId,
    cloneVoiceId: kind === "clone" ? config.settings.voice : drafts[config.provider].cloneVoiceId,
    sampleRate: config.settings.sample_rate,
    resourceId:
      config.provider === "volcengine"
        ? config.settings.resource_id
        : undefined,
  };
  return drafts;
}

export function ttsConfig(
  provider: TTSProvider,
  draft: TTSDraft,
): AppConfig["tts"] {
  const common = {
    api_key: draft.apiKey.trim(),
    voice: (draft.voiceKind === "clone"
      ? draft.cloneVoiceId
      : draft.platformVoiceId
    ).trim(),
  };
  if (provider === "qwen_audio") {
    return {
      provider,
      settings: {
        ...common,
        workspace_id: draft.workspaceId.trim(),
        voice_kind: draft.voiceKind,
        sample_rate: draft.sampleRate === 32000 ? 48000 : draft.sampleRate,
      },
    };
  }
  return {
    provider,
    settings: {
      ...common,
      resource_id:
        draft.resourceId &&
        voiceKindFromResourceId(draft.resourceId) === draft.voiceKind
          ? draft.resourceId
          : resourceIdForVoiceKind(draft.voiceKind),
      sample_rate: draft.sampleRate,
    },
  };
}
