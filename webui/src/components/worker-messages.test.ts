import { describe, expect, it } from "vitest";
import type { Worker } from "../runtime/contracts";
import { workerMessages } from "./worker-messages";
const worker: Worker = {
  task_id: "task",
  parent_id: "main",
  title: "Read file",
  status: "completed",
  run_id: "run",
  result: "Done",
  tools: {
    call: {
      call_id: "call", name: "edit_file", arguments: {path: "README.md"},
      state: "failed", elapsed_ms: 200, run_id: "run",
      file_changes: [{path: "README.md", added: 1, deleted: 0,
        unified_diff: "@@ -1 +1,2 @@\n old\n+new"}],
    },
  },
  live_text: "",
};
const history = [
  { role: "user", content: "Update readme" },
  {
    role: "assistant",
    content: "Checking",
    tool_calls: [
      {
        id: "call",
        function: { name: "edit_file", arguments: '{"path":"README.md"}' },
      },
    ],
  },
  { role: "tool", tool_call_id: "call", content: "Permission denied" },
  { role: "assistant", content: "Could not update" },
];
describe("worker chat adapter", () => {
  it("uses history once and enriches the same tool with failure, timing and file changes", () => {
    const messages = workerMessages(history, worker);
    expect(messages[0]).toEqual({
      role: "Router",
      parts: [{ type: "text", text: "Update readme" }],
    });
    const tools = messages
      .flatMap((m) => m.parts)
      .filter((p) => p.type === "tool");
    expect(tools).toHaveLength(1);
    expect(tools[0]).toMatchObject({
      name: "edit_file",
      state: "failed",
      elapsed_ms: 200,
      result: "Permission denied",
      file_changes: [{ path: "README.md", added: 1 }],
    });
    expect(messages.at(-1)?.parts).toEqual([
      { type: "text", text: "Could not update" },
    ]);
  });
  it("shows a not-yet-checkpointed tool, but removes the duplicate once history catches up", () => {
    const active = { ...worker, status: "running" };
    expect(
      workerMessages([], active)
        .flatMap((m) => m.parts)
        .filter((p) => p.type === "tool"),
    ).toHaveLength(1);
    expect(
      workerMessages(history, active)
        .flatMap((m) => m.parts)
        .filter((p) => p.type === "tool"),
    ).toHaveLength(1);
  });
  it("shows only the current unfinished response, not previous run deltas", () => {
    const active: Worker = {
      ...worker,
      status: "running",
      tools: {},
      live_text: "Working",
    };
    expect(workerMessages([], active)).toEqual([
      {
        role: "Worker",
        parts: [{ type: "text", text: "Working" }],
        streaming: true,
      },
    ]);
  });
});
