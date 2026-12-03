import { expect, it } from "vitest";
import type { RuntimeEventMessage, Turn } from "./contracts";
import { initialRuntimeState, runtimeReducer } from "./reducer";

it("merges realtime deltas and accepts the final snapshot without duplicating text", () => {
  let seq = 0;
  let state = initialRuntimeState;
  const dispatch = (
    type: RuntimeEventMessage["type"],
    data: Record<string, unknown>,
  ) => {
    state = runtimeReducer(state, {
      type: "event",
      event: { seq: ++seq, type, data, stage: "thinking", stage_started_at: 1 },
    });
  };
  const turn: Turn = {
    session_id: "s", turn_id: 1, source: "voice", user_text: "你好",
    state: "started", metrics: null, error: null,
    assistant: { parts: [], playback_state: null, spoken_text: "" },
  };
  dispatch("realtime.update", { turns: [turn] });
  const logsBeforeText = state.logs.length;
  for (let i = 0; i < 100; i++) {
    dispatch("assistant.text.delta", { session_id: "s", turn_id: 1, delta: "字" });
  }
  expect(state.turns[0].assistant.parts).toEqual([{ type: "text", text: "字".repeat(100) }]);
  expect(state.logs).toHaveLength(logsBeforeText);
  dispatch("realtime.update", { turns: [{
    ...turn, state: "completed",
    assistant: { ...turn.assistant, parts: [{ type: "text", text: "字".repeat(100) }] },
  }] });
  expect(state.turns).toHaveLength(1);
  expect(state.turns[0].assistant.parts).toEqual([{ type: "text", text: "字".repeat(100) }]);
  expect(state.turns[0].state).toBe("completed");
});
