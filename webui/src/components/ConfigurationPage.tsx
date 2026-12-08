import { useEffect, useMemo, useRef, useState } from "react";
import { openUrl } from "@tauri-apps/plugin-opener";
import {
  ttsConfig,
  ttsDrafts,
  type TTSDraft,
  type TTSProvider,
} from "./configuration/tts";
import { defaultRealtime, realtimeDrafts as restoreRealtimeDrafts, pipelineIsMulti } from "./configuration/providers";
import { getModels } from "../api/http";
import type { AppConfig } from "../runtime/contracts";
import { Icon, Overlay, Switch } from "./DesktopUI";
import {
  ASRConfiguration,
  asrDrafts,
  buildASRConfig,
  type ASRProvider,
} from "./configuration/ASRConfiguration";
import {
  asObject,
  asText,
  createContextRows,
  DEFAULT_CONFIG,
  generationControlsFromConfig,
  mergeAgentPersonalization,
  mergeGenerationConfig,
  type VoiceKind,
} from "./configuration/model";

type Step =
  "asr" | "agent" | "router" | "tts" | "realtime" | "voice" | "behavior" | "audio";
type SaveState = "idle" | "saving" | "saved";

const VOICE_LIBRARY_URL =
  "https://console.volcengine.com/speech/new/voices?_vtm_=a441938.b921646.c67268_0.d65110_0.0.143_7665551159285597696&projectName=default";
const INVALID_STORED_CONFIG_MESSAGE =
  "现有配置来自旧版本，请重新填写当前版本的配置后保存。";

const readableLoadError = (message: string | null) =>
  message ? INVALID_STORED_CONFIG_MESSAGE : "";

export function ConfigurationPage({
  config,
  active,
  loadError,
  loading,
  requestError,
  backLabel = "返回对话",
  onBack,
  onRetry,
  onSave,
}: {
  config: AppConfig | null;
  active: boolean;
  loadError: string | null;
  loading: boolean;
  requestError: string | null;
  backLabel?: string;
  onBack: () => void;
  onRetry: () => void;
  onSave: (config: AppConfig) => Promise<void>;
}) {
  const base = useMemo(() => {
    const value = structuredClone(config ?? DEFAULT_CONFIG);
    value.asr ??= structuredClone(DEFAULT_CONFIG.asr);
    value.tts ??= structuredClone(DEFAULT_CONFIG.tts);
    return value;
  }, [config]);
  const [mode, setMode] = useState(base.mode ?? "pipeline");
  const [pipelineRouterEnabled, setPipelineRouterEnabled] = useState(pipelineIsMulti(base));
  const [pipelineRouter, setPipelineRouter] = useState<Record<string, unknown>>(
    base.pipeline_router ?? { provider: { ...asObject(base.bumblehive.provider) } },
  );
  const collaboration = mode === "realtime" || pipelineRouterEnabled;
  const routerProvider = asObject(pipelineRouter.provider);
  const routerAgent = asObject(pipelineRouter.agent);
  const routerGeneration = generationControlsFromConfig(asObject(pipelineRouter.generation));
  const updateRouterProvider = (key: string, value: string) => setPipelineRouter((current) => ({
    ...current, provider: { ...asObject(current.provider), type: "openai_chat_completions", [key]: value },
  }));
  const updateRouterInstructions = (instructions: string) => setPipelineRouter((current) => ({
    ...current, agent: { ...asObject(current.agent), instructions },
  }));
  const [realtime, setRealtime] = useState(
    base.realtime ?? defaultRealtime("qwen"),
  );
  const realtimeDrafts = useRef(restoreRealtimeDrafts(base));
  const switchRealtimeProvider = (provider: "qwen" | "openai") => {
    realtimeDrafts.current[realtime.provider] = realtime;
    setRealtime(realtimeDrafts.current[provider]);
    markDirty();
  };
  const providerConfig = asObject(base.bumblehive.provider);
  const agentConfig = asObject(base.bumblehive.agent);
  const generationConfig = asObject(base.bumblehive.generation);
  const initialGeneration = generationControlsFromConfig(generationConfig);

  const [step, setStep] = useState<Step | null>(null);
  const [instructions, setInstructions] = useState(
    asText(agentConfig.instructions),
  );
  const [rows, setRows] = useState(() =>
    createContextRows(asObject(agentConfig.dynamic_context)),
  );
  const [agentBaseUrl, setAgentBaseUrl] = useState(
    asText(providerConfig.base_url),
  );
  const [agentModel, setAgentModel] = useState(asText(providerConfig.model));
  const [agentApiKey, setAgentApiKey] = useState(
    asText(providerConfig.api_key),
  );
  const [asrProvider, setAsrProvider] = useState<ASRProvider>(
    base.asr.provider,
  );
  const [asrSettings, setAsrSettings] = useState(() => asrDrafts(base.asr, base.provider_drafts?.asr));
  const [thinkingEnabled, setThinkingEnabled] = useState(
    initialGeneration.thinkingEnabled,
  );
  const [sendAudioToLlm, setSendAudioToLlm] = useState(base.send_audio_to_llm);
  const [reasoningEffort, setReasoningEffort] = useState(
    initialGeneration.reasoningEffort,
  );
  const [modelSearch, setModelSearch] = useState("");
  const [modelOptions, setModelOptions] = useState<string[]>([]);
  const [modelLoading, setModelLoading] = useState(false);
  const [modelError, setModelError] = useState("");
  useEffect(() => { setModelOptions([]); setModelError(""); setModelSearch(""); }, [step]);
  const [openingEnabled, setOpeningEnabled] = useState(base.opening_enabled);
  const [noiseSuppression, setNoiseSuppression] = useState(
    base.audio.noise_suppression,
  );
  const [backchannelFilterEnabled, setBackchannelFilterEnabled] = useState(
    base.interruption.backchannel_filter_enabled,
  );
  const [followupEnabled, setFollowupEnabled] = useState(
    base.inactivity_policy !== null,
  );
  const [followupTimeout, setFollowupTimeout] = useState(
    String(base.inactivity_policy?.timeout_seconds ?? 3),
  );
  const [maximumFollowups, setMaximumFollowups] = useState(
    String(base.inactivity_policy?.max_followups ?? 3),
  );
  const [exhaustedAction, setExhaustedAction] = useState<
    "wait" | "stop" | "farewell"
  >(base.inactivity_policy?.on_exhausted ?? "wait");
  const [ttsProvider, setTtsProvider] = useState<TTSProvider>(
    base.tts.provider,
  );
  const [ttsForms, setTtsForms] = useState(() => ttsDrafts(base.tts, base.provider_drafts?.tts));
  const ttsForm = ttsForms[ttsProvider];
  const {
    apiKey: ttsApiKey,
    voiceKind,
    platformVoiceId,
    cloneVoiceId,
  } = ttsForm;
  const updateTts = (patch: Partial<TTSDraft>) =>
    setTtsForms((previous) => ({
      ...previous,
      [ttsProvider]: { ...previous[ttsProvider], ...patch },
    }));
  const [error, setError] = useState(readableLoadError(loadError));
  const [dirty, setDirty] = useState(false);
  const [leaveConfirmationOpen, setLeaveConfirmationOpen] = useState(false);
  const [saveState, setSaveState] = useState<SaveState>("idle");
  const saveNoticeTimerRef = useRef<number | null>(null);
  const agentReady = Boolean(
    agentBaseUrl.trim() && agentModel.trim() && agentApiKey.trim(),
  );
  const asrReady = Boolean(asrSettings[asrProvider].api_key.trim());
  const voiceId = voiceKind === "clone" ? cloneVoiceId : platformVoiceId;
  const ttsReady = Boolean(ttsApiKey.trim() && voiceId.trim());
  const followupTimeoutValue = Number(followupTimeout);
  const maximumFollowupsValue = Number(maximumFollowups);
  const followupError = followupEnabled
    ? !Number.isFinite(followupTimeoutValue) || followupTimeoutValue <= 0
      ? "询问间隔必须大于 0 秒。"
      : !Number.isInteger(maximumFollowupsValue) || maximumFollowupsValue <= 0
        ? "最多询问次数必须是大于 0 的整数。"
        : ""
    : "";

  useEffect(() => {
    if (!config) return;
    const stored = structuredClone(config);
    stored.asr ??= structuredClone(DEFAULT_CONFIG.asr);
    stored.tts ??= structuredClone(DEFAULT_CONFIG.tts);
    setMode(stored.mode ?? "pipeline");
    setPipelineRouterEnabled(pipelineIsMulti(stored));
    setPipelineRouter(stored.pipeline_router ?? { provider: { ...asObject(stored.bumblehive.provider) } });
    setRealtime(stored.realtime ?? defaultRealtime("qwen"));
    realtimeDrafts.current = restoreRealtimeDrafts(stored);
    const storedProvider = asObject(stored.bumblehive.provider);
    const storedAgent = asObject(stored.bumblehive.agent);
    const storedGeneration = generationControlsFromConfig(
      asObject(stored.bumblehive.generation),
    );
    const storedBaseUrl = asText(storedProvider.base_url);
    const storedModel = asText(storedProvider.model);
    const storedAgentApiKey = asText(storedProvider.api_key);

    setInstructions(asText(storedAgent.instructions));
    setRows(createContextRows(asObject(storedAgent.dynamic_context)));
    setAgentBaseUrl(storedBaseUrl);
    setAgentModel(storedModel);
    setAgentApiKey(storedAgentApiKey);
    setAsrProvider(stored.asr.provider);
    setAsrSettings(asrDrafts(stored.asr, stored.provider_drafts?.asr));
    setThinkingEnabled(storedGeneration.thinkingEnabled);
    setSendAudioToLlm(stored.send_audio_to_llm);
    setReasoningEffort(storedGeneration.reasoningEffort);
    setOpeningEnabled(stored.opening_enabled);
    setNoiseSuppression(stored.audio.noise_suppression);
    setBackchannelFilterEnabled(stored.interruption.backchannel_filter_enabled);
    setFollowupEnabled(stored.inactivity_policy !== null);
    setFollowupTimeout(String(stored.inactivity_policy?.timeout_seconds ?? 3));
    setMaximumFollowups(String(stored.inactivity_policy?.max_followups ?? 3));
    setExhaustedAction(stored.inactivity_policy?.on_exhausted ?? "wait");
    setTtsProvider(stored.tts.provider);
    setTtsForms(ttsDrafts(stored.tts, stored.provider_drafts?.tts));
    setDirty(false);
    setLeaveConfirmationOpen(false);
  }, [config]);

  useEffect(() => {
    if (loadError) setError(readableLoadError(loadError));
  }, [loadError]);

  useEffect(
    () => () => {
      if (saveNoticeTimerRef.current !== null) {
        window.clearTimeout(saveNoticeTimerRef.current);
      }
    },
    [],
  );

  const handleBack = () => {
    if (dirty) {
      setLeaveConfirmationOpen(true);
      return;
    }
    onBack();
  };

  const discardAndLeave = () => {
    setLeaveConfirmationOpen(false);
    onBack();
  };

  if (loading || requestError) {
    return (
      <main className="settings-page">
        <div className="configuration-scroll">
          <section className="configuration-shell">
            <header className="desktop-topbar">
              <button className="ui-button" onClick={handleBack}>
                <Icon name="back" />
                {backLabel}
              </button>
              <strong>配置</strong>
            </header>
            <section
              className={`configuration-load-state ${requestError ? "failed" : ""}`}
            >
              {loading && <i className="model-spinner" aria-hidden="true" />}
              <strong>
                {loading ? "正在读取已保存的配置" : "暂时无法读取配置"}
              </strong>
              <p>
                {loading
                  ? "正在等待本地服务连接，读取完成后会自动填入，无需重新配置。"
                  : requestError}
              </p>
              {requestError && (
                <button type="button" onClick={onRetry}>
                  重新读取
                </button>
              )}
            </section>
          </section>
        </div>
      </main>
    );
  }

  const editingRouter = step === "router";
  const modelBaseUrl = editingRouter ? asText(routerProvider.base_url) : agentBaseUrl;
  const modelApiKey = editingRouter ? asText(routerProvider.api_key) : agentApiKey;
  const modelName = editingRouter ? asText(routerProvider.model) : agentModel;
  const setModelName = (value: string) => editingRouter ? updateRouterProvider("model", value) : setAgentModel(value);
  const modelThinking = editingRouter ? routerGeneration.thinkingEnabled : thinkingEnabled;
  const modelEffort = editingRouter ? routerGeneration.reasoningEffort : reasoningEffort;
  const updateRouterGeneration = (controls: Partial<typeof routerGeneration>) => setPipelineRouter((current) => ({
    ...current, generation: mergeGenerationConfig(asObject(current.generation), { ...routerGeneration, ...controls }),
  }));
  const selectableModels = Array.from(
    new Set([modelName, ...modelOptions].filter(Boolean)),
  );
  const visibleModels = selectableModels.filter((model) =>
    model.toLowerCase().includes(modelSearch.trim().toLowerCase()),
  );
  const markDirty = () => {
    if (saveNoticeTimerRef.current !== null) {
      window.clearTimeout(saveNoticeTimerRef.current);
      saveNoticeTimerRef.current = null;
    }
    setDirty(true);
    setSaveState("idle");
    setError("");
  };

  const changeAgent = (change: () => void) => {
    change();
    markDirty();
  };

  const updateRow = (id: string, field: "name" | "value", value: string) => {
    setRows((current) =>
      current.map((row) => (row.id === id ? { ...row, [field]: value } : row)),
    );
    markDirty();
  };

  const loadModels = async () => {
    if (!modelBaseUrl.trim() || !modelApiKey.trim()) {
      setModelError("请先填写 Base URL 和 API Key，也可以直接输入模型 ID。");
      return;
    }
    setModelLoading(true);
    setModelError("");
    try {
      const response = await getModels(modelBaseUrl.trim(), modelApiKey.trim());
      setModelOptions(
        Array.from(
          new Set(response.models.map((model) => model.trim()).filter(Boolean)),
        ),
      );
    } catch (reason) {
      setModelOptions([]);
      setModelError(
        reason instanceof Error ? reason.message : "模型列表加载失败",
      );
    } finally {
      setModelLoading(false);
    }
  };

  const chooseModel = (model: string) => {
    const value = model.trim();
    if (!value) return;
    changeAgent(() => setModelName(value));
    setModelSearch("");
  };

  const buildConfig = (): AppConfig => {
    const dynamicContext = Object.fromEntries(
      rows
        .filter((row) => row.name.trim())
        .map((row) => [row.name.trim(), row.value.trim()]),
    );
    return {
      ...base,
      mode,
      pipeline_execution: pipelineRouterEnabled ? "multi" : "single",
      pipeline_router: pipelineRouter,
      provider_drafts: {
        asr: asrSettings,
        tts: ttsForms,
        realtime: { ...realtimeDrafts.current, [realtime.provider]: realtime },
      },
      realtime:
        mode === "realtime" || realtime.api_key.trim()
          ? {
              ...realtime,
              api_key: realtime.api_key.trim(),
              model: realtime.model.trim(),
              instructions: realtime.instructions.trim(),
            }
          : base.realtime,
      audio: {
        ...base.audio,
        noise_suppression: noiseSuppression,
      },
      asr: buildASRConfig(asrProvider, asrSettings),
      bumblehive: {
        ...base.bumblehive,
        provider: {
          ...asObject(base.bumblehive.provider),
          type: "openai_chat_completions",
          model: agentModel.trim(),
          api_key: agentApiKey.trim(),
          base_url: agentBaseUrl.trim(),
        },
        generation: mergeGenerationConfig(
          asObject(base.bumblehive.generation),
          { thinkingEnabled, reasoningEffort },
        ),
        agent: mergeAgentPersonalization(
          asObject(base.bumblehive.agent),
          instructions.trim(),
          dynamicContext,
        ),
      },
      opening_enabled: openingEnabled,
      send_audio_to_llm: sendAudioToLlm,
      interruption: {
        ...base.interruption,
        backchannel_filter_enabled: backchannelFilterEnabled,
      },
      tts: ttsConfig(ttsProvider, ttsForm),
      inactivity_policy: followupEnabled
        ? {
            timeout_seconds: followupTimeoutValue,
            max_followups: maximumFollowupsValue,
            on_exhausted: exhaustedAction,
          }
        : null,
    };
  };

  const save = async () => {
    if (
      rows.some((row) => Boolean(row.name.trim()) !== Boolean(row.value.trim()))
    ) {
      setError("请补齐全局信息的名称和内容，或删除该行。");
      return;
    }
    const names = rows.map((r) => r.name.trim()).filter(Boolean);
    if (new Set(names).size !== names.length) {
      setError("全局信息名称不能重复。");
      return;
    }
    if (
      mode === "realtime" &&
      realtime.provider === "qwen" &&
      (!Number.isFinite(realtime.speech_rate) ||
        realtime.speech_rate < 0.5 ||
        realtime.speech_rate > 2)
    ) {
      setError("语速应在 0.5 到 2 之间。");
      setStep("voice");
      return;
    }
    if (
      mode === "realtime" &&
      (!realtime.api_key.trim() || !realtime.model.trim())
    ) {
      setError("请填写 Realtime API Key 和模型名称。");
      return;
    }
    if (mode === "pipeline" && pipelineRouterEnabled &&
      (!asText(routerProvider.base_url).trim() || !asText(routerProvider.api_key).trim() || !asText(routerProvider.model).trim())) {
      setError("请完整填写 Router 的 Base URL、API Key 和模型名称。");
      setStep("router");
      return;
    }
    if (mode === "pipeline" && !asrReady) {
      setError("请填写语音识别服务的 API Key。");
      setStep("asr");
      return;
    }
    if (!agentReady) {
      setError("请完整填写 Base URL、API Key 和模型名称。");
      setStep("agent");
      return;
    }
    if (mode === "pipeline" && !ttsReady) {
      setError("请选择语音服务，并填写 API Key 和音色 ID。");
      setStep("tts");
      return;
    }
    if (followupError) {
      setError(followupError);
      setMode("pipeline");
      setStep("behavior");
      return;
    }
    if (active) {
      setError("语音会话或后台任务运行中，请结束后再保存配置。");
      return;
    }
    setSaveState("saving");
    setError("");
    try {
      await onSave(buildConfig());
      setDirty(false);
      setSaveState("saved");
      if (saveNoticeTimerRef.current !== null) {
        window.clearTimeout(saveNoticeTimerRef.current);
      }
      saveNoticeTimerRef.current = window.setTimeout(() => {
        saveNoticeTimerRef.current = null;
        setSaveState("idle");
      }, 2_800);
    } catch (reason) {
      setSaveState("idle");
      setError(reason instanceof Error ? reason.message : "配置保存失败");
    }
  };

  const saveButtonLabel =
    saveState === "saving"
      ? "正在保存…"
      : saveState === "saved"
        ? "已保存"
        : "保存更改";
  const group = (
    title: string,
    description: string,
    value: string,
    target: Step,
    voice = false,
  ) => (
    <section className="settings-group">
      <div className="settings-group-title">
        <strong>{title}</strong>
        <button
          type="button"
          className="ui-icon"
          aria-label={`配置${title}`}
          onClick={() => setStep(target)}
        >
          <Icon name="settings" />
        </button>
      </div>
      <p>{description}</p>
      <button
        type="button"
        className="settings-choice"
        onClick={() => setStep(target)}
      >
        {voice && <i className="voice-swatch" />}
        <span>{value || "尚未配置"}</span>
        <Icon name="arrow" />
      </button>
    </section>
  );
  const drawerTitle = (
    {
      asr: "语音识别设置",
      agent: collaboration ? "后台 Agent 设置" : "模型设置",
      router: "Router 模型设置",
      tts: "语音合成设置",
      realtime: "Realtime 模型设置",
      voice: "Realtime 音色设置",
      behavior: "对话行为",
      audio: "音频设置",
    } as const
  )[step ?? "agent"];
  const field = (
    label: string,
    value: string,
    update: (value: string) => void,
    type = "text",
    hint?: string,
  ) => (
    <label className="settings-field">
      {label}
      {hint && <small>{hint}</small>}
      <input
        type={type}
        value={value}
        onChange={(e) => changeAgent(() => update(e.target.value))}
      />
    </label>
  );
  const toggle = (
    label: string,
    checked: boolean,
    update: (value: boolean) => void,
    description?: string,
  ) => (
    <Switch
      label={label}
      checked={checked}
      description={description}
      onChange={(value) => changeAgent(() => update(value))}
    />
  );

  return (
    <main className="settings-page">
      <header className="desktop-topbar">
        <button className="ui-button configuration-back" onClick={handleBack}>
          <Icon name="back" />
          {backLabel}
        </button>
        <strong>配置</strong>
        <div className="toolbar-actions">
          <span className="save-state" role="status">
            {saveState === "saved" ? "已保存" : dirty ? "未保存" : ""}
          </span>
          <button
            className="ui-button ui-primary"
            disabled={
              active || saveState === "saving" || (config !== null && !dirty)
            }
            onClick={() => void save()}
          >
            {saveButtonLabel}
          </button>
        </div>
      </header>
      {active && (
        <div className="settings-notice" role="status">
          语音会话或后台任务运行中，结束后可修改并保存配置。
        </div>
      )}
      {error && (
        <div className="settings-error" role="alert">
          {error}
        </div>
      )}
      <fieldset
        className="settings-layout"
        disabled={active || saveState === "saving"}
      >
        <section className="settings-editor">
          <div className="prompt-heading">
            <Icon name="chat" />
            <h2>
              {collaboration ? "Router 补充提示词" : "Agent 补充提示词"}
            </h2>
          </div>
          <div className="prompt-editor">
            <textarea
              aria-label={
                collaboration ? "Router 补充提示词" : "Agent 补充提示词"
              }
              value={mode === "realtime" ? realtime.instructions : pipelineRouterEnabled ? asText(routerAgent.instructions) : instructions}
              placeholder="输入角色、表达风格或业务偏好…"
              onChange={(e) =>
                changeAgent(() =>
                  mode === "realtime"
                    ? setRealtime({ ...realtime, instructions: e.target.value })
                    : pipelineRouterEnabled ? updateRouterInstructions(e.target.value) : setInstructions(e.target.value),
                )
              }
            />
            <footer>
              <span>追加到基础提示词；留空沿用默认规则</span>
            </footer>
          </div>
          <div className="context-heading">
            <h2>{collaboration ? "后台 Agent 全局信息" : "全局信息"}</h2>
            <button
              className="ui-button ui-outline"
              onClick={() =>
                changeAgent(() =>
                  setRows((r) => [
                    ...r,
                    { id: crypto.randomUUID(), name: "", value: "" },
                  ]),
                )
              }
            >
              <Icon name="plus" />
              添加全局信息
            </button>
          </div>
          <p className="settings-help">
            提供{collaboration ? "后台 Agent" : "助手"}
            需要了解的固定背景。
          </p>
          <div className="context-rows">
            {rows.map((row, index) => (
              <div className="context-row" key={row.id}>
                <input
                  aria-label={`信息名称 ${index + 1}`}
                  placeholder="信息名称"
                  value={row.name}
                  onChange={(e) => updateRow(row.id, "name", e.target.value)}
                />
                <input
                  aria-label={`信息内容 ${index + 1}`}
                  placeholder="填写具体信息"
                  value={row.value}
                  onChange={(e) => updateRow(row.id, "value", e.target.value)}
                />
                <button
                  className="ui-icon"
                  aria-label={`删除全局信息 ${index + 1}`}
                  onClick={() =>
                    changeAgent(() =>
                      setRows((r) => r.filter((item) => item.id !== row.id)),
                    )
                  }
                >
                  <Icon name="close" />
                </button>
              </div>
            ))}
          </div>
        </section>
        <aside className="settings-options">
          <section className="settings-group">
            <strong>对话模式</strong>
            <p>选择语音对话的运行方式。</p>
            <div className="mode-segment">
              <button
                aria-pressed={mode === "pipeline"}
                onClick={() => changeAgent(() => setMode("pipeline"))}
              >
                Pipeline
              </button>
              <button
                aria-pressed={mode === "realtime"}
                onClick={() => changeAgent(() => setMode("realtime"))}
              >
                Realtime
              </button>
            </div>
          </section>
          {mode === "realtime" ? (
            <>
              {group("模型", "选择实时语音模型。", realtime.model, "realtime")}
              {group(
                "音色",
                "选择实时对话使用的声音。",
                realtime.voice || "默认音色",
                "voice",
                true,
              )}
              {group(
                "后台 Agent",
                "执行复杂任务，保持主对话继续。",
                agentModel,
                "agent",
              )}
              {group(
                "音频",
                "麦克风输入处理。",
                noiseSuppression ? "增强降噪已开启" : "增强降噪已关闭",
                "audio",
              )}
            </>
          ) : (
            <>
              <section className="settings-group">
                <strong>任务执行方式</strong>
                <p>Single 由当前 Agent 执行；Multi 由 Router 分发给 Sub Agent。</p>
                <div className="mode-segment">
                  <button aria-pressed={!pipelineRouterEnabled} onClick={() => changeAgent(() => setPipelineRouterEnabled(false))}>Single</button>
                  <button aria-pressed={pipelineRouterEnabled} onClick={() => changeAgent(() => setPipelineRouterEnabled(true))}>Multi</button>
                </div>
              </section>
              {group(
                "语音识别",
                "将输入语音转换为文字。",
                asrProvider === "qwen_audio" ? "阿里云" : "火山引擎",
                "asr",
              )}
              {pipelineRouterEnabled && group("Router", "承接对话、快速查询与任务分发。", asText(routerProvider.model), "router")}
              {group(
                pipelineRouterEnabled ? "后台 Agent" : "模型",
                "连接兼容 OpenAI 的语言模型服务。",
                agentModel,
                "agent",
              )}
              {group(
                "语音合成",
                "选择语音服务与音色。",
                `${ttsProvider === "qwen_audio" ? "阿里云" : "火山引擎"} · ${voiceId || "未选择音色"}`,
                "tts",
                true,
              )}
              {group(
                "对话行为",
                "开场、打断、降噪与无响应处理。",
                "管理对话行为",
                "behavior",
              )}
            </>
          )}
        </aside>
      </fieldset>
      {step && (
        <Overlay drawer title={drawerTitle} onClose={() => setStep(null)}>
          <fieldset
            className="settings-drawer-body"
            disabled={active || saveState === "saving"}
          >
            {step === "asr" && (
              <ASRConfiguration
                provider={asrProvider}
                drafts={asrSettings}
                disabled={active}
                onProviderChange={(p) => changeAgent(() => setAsrProvider(p))}
                onChange={(d) => changeAgent(() => setAsrSettings(d))}
              >
                {null}
              </ASRConfiguration>
            )}
            {(step === "agent" || step === "router") && (
              <>
                {field(
                  "Base URL",
                  modelBaseUrl,
                  editingRouter ? (v) => updateRouterProvider("base_url", v) : setAgentBaseUrl,
                  "url",
                  "模型服务地址。",
                )}
                {field("API Key", modelApiKey, editingRouter ? (v) => updateRouterProvider("api_key", v) : setAgentApiKey, "password")}
                {field(
                  "模型",
                  modelName,
                  setModelName,
                  "text",
                  "可直接填写模型 ID，或从服务获取模型列表。",
                )}
                <div className="models-actions">
                  <span className="settings-help">
                    {modelOptions.length
                      ? `${modelOptions.length} 个模型`
                      : "支持手动输入模型 ID"}
                  </span>
                  <button
                    className="ui-button ui-outline"
                    disabled={modelLoading}
                    onClick={() => void loadModels()}
                  >
                    {modelLoading
                      ? "正在获取…"
                      : modelOptions.length
                        ? "刷新模型列表"
                        : "获取模型列表"}
                  </button>
                </div>
                {modelError && (
                  <p className="settings-error" role="alert">
                    {modelError}
                  </p>
                )}
                {modelOptions.length > 0 && (
                  <div className="models-picker">
                    <input
                      aria-label="搜索模型"
                      placeholder="搜索模型"
                      value={modelSearch}
                      onChange={(e) => setModelSearch(e.target.value)}
                    />
                    <div>
                      {visibleModels.length ? (
                        visibleModels.map((m) => (
                          <button
                            className="model-option"
                            key={m}
                            aria-pressed={modelName === m}
                            onClick={() => chooseModel(m)}
                          >
                            {m}
                          </button>
                        ))
                      ) : (
                        <p className="settings-help">
                          没有匹配项，可手动输入模型 ID。
                        </p>
                      )}
                    </div>
                  </div>
                )}
                {toggle(
                  "思考模式",
                  modelThinking,
                  editingRouter ? (v) => updateRouterGeneration({ thinkingEnabled: v }) : setThinkingEnabled,
                  "开启时使用模型默认思考行为。",
                )}
                {modelThinking &&
                  field(
                    "推理强度",
                    modelEffort,
                    editingRouter ? (v) => updateRouterGeneration({ reasoningEffort: v }) : setReasoningEffort,
                    "text",
                    "按模型支持的值填写，如 high、max；留空使用默认值。",
                  )}
                {mode === "pipeline" && (!pipelineRouterEnabled || editingRouter) ? (
                  toggle(
                    "语音理解增强",
                    sendAudioToLlm,
                    setSendAudioToLlm,
                    "将原始语音一起发送给模型，辅助理解内容和情绪。需模型支持音频输入。",
                  )
                ) : (
                  <label className="settings-field">
                    Worker 补充提示词
                    <small>追加到后台 Agent 基础规则；留空使用默认规则。</small>
                    <textarea
                      value={instructions}
                      onChange={(e) =>
                        changeAgent(() => setInstructions(e.target.value))
                      }
                    />
                  </label>
                )}
              </>
            )}
            {step === "tts" && (
              <>
                <label className="settings-field">
                  语音服务
                  <select
                    value={ttsProvider}
                    onChange={(e) =>
                      changeAgent(() =>
                        setTtsProvider(e.target.value as TTSProvider),
                      )
                    }
                  >
                    <option value="qwen_audio">阿里云</option>
                    <option value="volcengine">火山引擎</option>
                  </select>
                </label>
                {field(
                  "API Key",
                  ttsApiKey,
                  (v) => updateTts({ apiKey: v }),
                  "password",
                )}
                {ttsProvider === "qwen_audio" &&
                  field(
                    "Workspace ID（可选）",
                    ttsForm.workspaceId,
                    (v) => updateTts({ workspaceId: v }),
                    "text",
                    "留空使用公共端点。",
                  )}
                <label className="settings-field">
                  音色类型
                  <select
                    value={voiceKind}
                    onChange={(e) =>
                      changeAgent(() =>
                        updateTts({ voiceKind: e.target.value as VoiceKind }),
                      )
                    }
                  >
                    <option value="platform">平台音色</option>
                    <option value="clone">克隆音色</option>
                  </select>
                </label>
                {field(
                  "音色 ID",
                  voiceId,
                  (v) =>
                    updateTts(
                      voiceKind === "clone"
                        ? { cloneVoiceId: v }
                        : { platformVoiceId: v },
                    ),
                  "text",
                  voiceKind === "clone"
                    ? "填写已在平台创建的克隆音色 ID。"
                    : "填写平台提供的音色 ID。",
                )}
                {ttsProvider === "volcengine" && voiceKind === "platform" && (
                  <a
                    className="voice-library"
                    href={VOICE_LIBRARY_URL}
                    target="_blank"
                    rel="noreferrer"
                    onClick={(e) => {
                      if (!("__TAURI_INTERNALS__" in window)) return;
                      e.preventDefault();
                      void openUrl(VOICE_LIBRARY_URL).catch(() =>
                        setError("无法打开音色库，请稍后重试。"),
                      );
                    }}
                  >
                    前往平台音色库 ↗
                  </a>
                )}
              </>
            )}
            {(step === "behavior" || step === "audio") && (
              <>
                {step === "behavior" && (
                  <>
                    {toggle(
                      "主动开启对话",
                      openingEnabled,
                      setOpeningEnabled,
                      "开启语音后，助手根据提示词主动开始对话。",
                    )}
                    {toggle(
                      "误打断过滤",
                      backchannelFilterEnabled,
                      setBackchannelFilterEnabled,
                      "播放期间的简短附和词不会中断回应。",
                    )}
                  </>
                )}
                {toggle(
                  "增强降噪",
                  noiseSuppression,
                  setNoiseSuppression,
                  "降低麦克风中的背景噪声。",
                )}
                {step === "behavior" && (
                  <>
                    {toggle(
                      "无响应时主动询问",
                      followupEnabled,
                      setFollowupEnabled,
                      "进入聆听后，用户长时间没有回应时主动询问。",
                    )}
                    {followupEnabled && (
                      <div className="dependent-fields">
                        {field(
                          "询问间隔（秒）",
                          followupTimeout,
                          setFollowupTimeout,
                          "number",
                          "从播放结束、重新进入聆听时开始计时。",
                        )}
                        {field(
                          "最多询问次数",
                          maximumFollowups,
                          setMaximumFollowups,
                          "number",
                        )}
                        <label className="settings-field">
                          达到上限后
                          <select
                            value={exhaustedAction}
                            onChange={(e) =>
                              changeAgent(() =>
                                setExhaustedAction(
                                  e.target.value as typeof exhaustedAction,
                                ),
                              )
                            }
                          >
                            <option value="wait">继续聆听</option>
                            <option value="stop">关闭语音</option>
                            <option value="farewell">告别后关闭</option>
                          </select>
                        </label>
                        {followupError && (
                          <p className="settings-error">{followupError}</p>
                        )}
                      </div>
                    )}
                  </>
                )}
              </>
            )}
            {step === "realtime" && (
              <>
                <label className="settings-field">
                  服务提供商
                  <select
                    value={realtime.provider}
                    onChange={(e) =>
                      switchRealtimeProvider(
                        e.target.value as "qwen" | "openai",
                      )
                    }
                  >
                    <option value="qwen">Qwen</option>
                    <option value="openai">OpenAI</option>
                  </select>
                </label>
                {field("模型", realtime.model, (model) =>
                  setRealtime({ ...realtime, model }),
                )}
                {field(
                  "API Key",
                  realtime.api_key,
                  (api_key) => setRealtime({ ...realtime, api_key }),
                  "password",
                )}
                {field(
                  "WebSocket 地址（可选）",
                  realtime.url ?? "",
                  (url) =>
                    setRealtime({ ...realtime, url: url.trim() || null }),
                  "text",
                  "留空使用默认地址。",
                )}
                {field(
                  "代理地址（可选）",
                  realtime.proxy ?? "",
                  (proxy) =>
                    setRealtime({ ...realtime, proxy: proxy.trim() || null }),
                  "text",
                  "留空直连。",
                )}
              </>
            )}
            {step === "voice" && (
              <>
                {field(
                  "音色",
                  realtime.voice ?? "",
                  (voice) => setRealtime({ ...realtime, voice: voice || null }),
                  "text",
                  "留空使用默认音色。",
                )}
                {realtime.provider === "qwen" && (
                  <>
                    <label className="settings-field">
                      语速
                      <input
                        type="number"
                        min="0.5"
                        max="2"
                        step="0.1"
                        value={realtime.speech_rate}
                        onChange={(e) =>
                          changeAgent(() =>
                            setRealtime({
                              ...realtime,
                              speech_rate: Number(e.target.value),
                            }),
                          )
                        }
                      />
                    </label>
                    {toggle(
                      "输出情绪增强",
                      realtime.enable_speech_emotion,
                      (enable_speech_emotion) =>
                        setRealtime({ ...realtime, enable_speech_emotion }),
                    )}
                    {field(
                      "输出语言",
                      realtime.output_language,
                      (output_language) =>
                        setRealtime({ ...realtime, output_language }),
                    )}
                  </>
                )}
              </>
            )}
          </fieldset>
          <footer className="drawer-footer">
            <span>关闭后在配置页统一保存</span>
            <button
              className="ui-button ui-primary"
              onClick={() => setStep(null)}
            >
              完成
            </button>
          </footer>
        </Overlay>
      )}
      {leaveConfirmationOpen && (
        <ConfigurationLeaveDialog
          onCancel={() => setLeaveConfirmationOpen(false)}
          onConfirm={discardAndLeave}
        />
      )}
    </main>
  );
}

export function ConfigurationLeaveDialog({
  onCancel,
  onConfirm,
}: {
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <Overlay title="放弃未保存的更改？" onClose={onCancel}>
      <p className="dialog-copy">
        当前修改尚未保存。返回后这些修改会丢失，但正在进行的语音对话不会中断。
      </p>
      <footer className="dialog-actions">
        <button className="ui-button ui-outline" onClick={onCancel}>
          继续编辑
        </button>
        <button className="ui-button ui-primary" onClick={onConfirm}>
          放弃更改并返回
        </button>
      </footer>
    </Overlay>
  );
}
