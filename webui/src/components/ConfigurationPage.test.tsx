import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { DEFAULT_CONFIG } from "./configuration/model";
import type { AppConfig } from "../runtime/contracts";
vi.stubGlobal("window", { __LALK_SERVER_URL__: undefined });
const props = {
  active: false,
  loadError: null,
  loading: false,
  requestError: null,
  onBack: vi.fn(),
  onRetry: vi.fn(),
  onSave: vi.fn(),
};
const render = async (
  config: AppConfig | null = DEFAULT_CONFIG,
  overrides = {},
) => {
  const { ConfigurationPage } = await import("./ConfigurationPage");
  return renderToStaticMarkup(
    <ConfigurationPage {...props} config={config} {...overrides} />,
  );
};
describe("configuration workspace", () => {
  it("provides pipeline entry points and an always-visible prompt with no fake context rows", async () => {
    const markup = await render();
    for (const text of [
      "语音识别",
      "模型",
      "语音合成",
      "对话行为",
      "Agent 补充提示词",
      "添加全局信息",
    ])
      expect(markup).toContain(text);
    for (const text of [
      "个性化",
      "信息名称 1",
      "轮次检测",
      "主动来电",
      "销售",
      "深色",
    ])
      expect(markup).not.toContain(text);
  });
  it("shows mode-specific realtime controls and keeps worker context separate", async () => {
    const markup = await render({ ...DEFAULT_CONFIG, mode: "realtime" });
    for (const text of [
      "Router 补充提示词",
      "后台 Agent 全局信息",
      "后台 Agent",
      "音色",
      "音频",
    ])
      expect(markup).toContain(text);
    for (const text of ["语音识别", "语音合成", "管理对话行为", "个性化"])
      expect(markup).not.toContain(text);
  });
  it("restores saved prompt and global information without enabling another control", async () => {
    const markup = await render({
      ...DEFAULT_CONFIG,
      bumblehive: {
        ...DEFAULT_CONFIG.bumblehive,
        agent: {
          instructions: "Keep replies short",
          dynamic_context: { Project: "Example" },
        },
      },
    });
    expect(markup).toContain("Keep replies short");
    expect(markup).toContain('value="Project"');
    expect(markup).toContain('value="Example"');
  });
  it("keeps return enabled but locks edits while sessions or workers are running", async () => {
    const markup = await render(DEFAULT_CONFIG, { active: true });
    expect(markup).toMatch(/<fieldset class="settings-layout" disabled=""/);
    expect(
      markup.match(/<button class="ui-button configuration-back"[^>]*>/)?.[0],
    ).not.toContain("disabled");
    expect(markup).toContain("语音会话或后台任务运行中");
  });
  it("keeps loading and retry states separate from an empty configuration", async () => {
    expect(await render(null, { loading: true })).toContain(
      "正在读取已保存的配置",
    );
    const failed = await render(null, { requestError: "服务未连接" });
    expect(failed).toContain("重新读取");
    expect(failed).not.toContain("保存更改");
  });
  it("shows a readable old configuration error", async () => {
    const markup = await render(null, {
      loadError: "7 validation errors for AppConfig",
    });
    expect(markup).toContain("现有配置来自旧版本");
    expect(markup).not.toContain("validation errors");
  });
  it("retains the unsaved changes confirmation", async () => {
    const { ConfigurationLeaveDialog } = await import("./ConfigurationPage");
    const markup = renderToStaticMarkup(
      <ConfigurationLeaveDialog onCancel={vi.fn()} onConfirm={vi.fn()} />,
    );
    expect(markup).toContain("<dialog");
    expect(markup).toContain("继续编辑");
    expect(markup).toContain("放弃更改并返回");
  });
});


it("restores pipeline collaboration with separate Router and Worker settings", async () => {
  const markup = await render({
    ...DEFAULT_CONFIG,
    pipeline_router: {
      provider: { model: "fast-router" },
      agent: { instructions: "router preference" },
    },
    bumblehive: {
      provider: { model: "worker-model" },
      agent: { instructions: "worker preference", dynamic_context: { Project: "project" } },
    },
  });
  for (const text of ["Router 补充提示词", "router preference", "后台 Agent 全局信息", "fast-router", "worker-model", "Router + Worker", "语音识别", "语音合成"])
    expect(markup).toContain(text);
  expect(markup).not.toContain("worker preference");
});


it("shows Single's prompt even when Router settings are retained", async () => {
  const markup = await render({
    ...DEFAULT_CONFIG,
    pipeline_execution: "single",
    pipeline_router: { agent: { instructions: "Inactive router prompt" } },
    bumblehive: { ...DEFAULT_CONFIG.bumblehive, agent: { instructions: "Single prompt" } },
  });
  expect(markup).toContain("Single prompt");
  expect(markup).not.toContain("Inactive router prompt");
  expect(markup).toContain("Agent 补充提示词");
  expect(markup).not.toContain("Router 补充提示词");
});
