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
  expect(markup).toContain("查看Sub Agent 对话");
});


it("shows tools immediately while text follows audio playback", () => {
  const turn: Turn = {
    session_id: "session", turn_id: 1, source: "text", user_text: "开始任务",
    state: "started", metrics: null, error: null,
    assistant: {
      parts: [
        { type: "text", text: "我来处理这个任务。" },
        { type: "tool", call_id: "pending-call", name: "read_file",
          arguments: { path: "README.md" }, state: "running", result: null, elapsed_ms: null },
      ],
      spoken_text: "", playback_state: null,
    },
  };
  const markup = renderToStaticMarkup(<ConversationTurn turn={turn} />);
  expect(markup).not.toContain("我来处理这个任务。");
  expect(markup).toContain("README.md");
  expect(markup).toContain("tool-step-spinner");
  const playing = renderToStaticMarkup(<ConversationTurn turn={{
    ...turn, assistant: { ...turn.assistant, spoken_text: "我来处理" },
  }} />);
  expect(playing).toContain("我来处理");
  expect(playing).not.toContain("这个任务");
  expect(playing).toContain("README.md");
  const completed = renderToStaticMarkup(<ConversationTurn turn={{ ...turn, state: "completed" }} />);
  expect(completed).toContain("我来处理这个任务。");
  expect(completed).toContain("README.md");
  const interrupted = renderToStaticMarkup(<ConversationTurn turn={{ ...turn, state: "interrupted" }} />);
  expect(interrupted).not.toContain("我来处理这个任务。");
  expect(interrupted).toContain("README.md");
});
