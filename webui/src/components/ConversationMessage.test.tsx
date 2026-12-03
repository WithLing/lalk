import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import type { Turn } from "../runtime/contracts";
import { ConversationTurn } from "./ConversationPanel";
import { MessageParts } from "./ConversationMessage";

it("shows an interruption without inventing a played transcript or empty user bubble", () => {
  const turn: Turn = {
    session_id: "session",
    turn_id: 1,
    source: "text",
    user_text: "",
    state: "interrupted",
    assistant: {
      parts: [{ type: "text", text: "Unaligned generated text" }],
      spoken_text: "",
      playback_state: "interrupted",
    },
    metrics: null,
    error: null,
  };
  const markup = renderToStaticMarkup(<ConversationTurn turn={turn} />);
  expect(markup).toContain("你打断了上一条回复");
  expect(markup).not.toContain("用户消息");
  expect(markup).not.toContain("Unaligned generated text");
});
it("links a completed delegation tool to its worker without claiming the task is finished", () => {
  const markup = renderToStaticMarkup(
    <MessageParts
      parts={[
        {
          type: "tool",
          name: "sub_agent",
          call_id: "call",
          arguments: { title: "Test" },
          state: "succeeded",
          result: '{"status":"pending","task_id":"task"}',
          elapsed_ms: 1,
        },
      ]}
      onOpenWorker={() => undefined}
    />,
  );
  expect(markup).toContain('aria-expanded="false"');
  expect(markup).toContain("已委派后台任务");
  expect(markup).toContain("查看子 Agent 对话");
});
