import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { initialRuntimeState, runtimeReducer } from "../runtime/reducer";
import type { Worker } from "../runtime/contracts";
vi.stubGlobal("window", { __LALK_SERVER_URL__: undefined });

it("shows incoming tool-generation progress while the worker has no completed tools", async () => {
  const { WorkersPanel } = await import("./WorkersPanel");
  const worker: Worker = { task_id: "t", parent_id: "p", run_id: "r", title: "生成网页",
    status: "running", result: "", tools: {}, live_text: "" };
  const state = runtimeReducer({ ...initialRuntimeState, workers: [worker] }, {
    type: "event", event: { seq: 1, stage: "listening", stage_started_at: null, type: "worker.activity", data: {
      task_id: "t", run_id: "r", activity: { phase: "generating_tool", tool: "write_file", characters: 5000 },
    } },
  });
  const markup = renderToStaticMarkup(<WorkersPanel workers={state.workers} selected={null} onSelect={() => {}} onClose={() => {}} />);
  expect(markup).toContain("正在生成 write_file 参数 · 5000 字符");
  expect(state.workers[0].tools).toEqual({});
});
