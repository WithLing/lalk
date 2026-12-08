import type { AssistantPart } from "../runtime/contracts";
import { MarkdownMessage } from "./MarkdownMessage";
import { ToolPart } from "./ToolPart";
import { Icon } from "./DesktopUI";
import { SubAgentCall, WorkerReport } from "./SubAgentActivity";

export function ConversationMessage({
  role,
  text,
  streaming = false,
}: {
  role: "用户" | "助手" | "Router" | "Worker";
  text: string;
  streaming?: boolean;
}) {
  const user = role === "用户" || role === "Router";
  return (
    <article
      className={`message-row ${user ? "user-row" : "assistant-row"}`}
      aria-label={`${role}消息`}
    >
      <div className="message-author">{role}</div>
      <div className="message-content">
        <MarkdownMessage>{text}</MarkdownMessage>
        {streaming && <span className="stream-caret" />}
      </div>
    </article>
  );
}

export function MessageParts({
  parts,
  role = "助手",
  streaming = false,
  onOpenWorker,
}: {
  parts: AssistantPart[];
  role?: "助手" | "Worker";
  streaming?: boolean;
  onOpenWorker?: (id: string) => void;
}) {
  return (
    <>
      {parts.map((part, index) => {
        if (part.type === "text")
          return (
            <ConversationMessage
              key={`text-${index}`}
              role={role}
              text={part.text}
              streaming={streaming && index === parts.length - 1}
            />
          );
        if (part.type === "worker_report")
          return <WorkerReport key={`${part.task_id}-${part.run_id}-${index}`} part={part} onOpenWorker={onOpenWorker} />;
        if (part.name === "sub_agent")
          return <SubAgentCall key={part.call_id} part={part} onOpenWorker={onOpenWorker} />;
        let taskId: string | undefined;
        if (part.name === "sub_agent" || part.name === "send_message") {
          try {
            const result = JSON.parse(part.result ?? "{}");
            if (typeof result.task_id === "string") taskId = result.task_id;
          } catch {
            /* Plain-text tool output still appears below. */
          }
        }
        return (
          <div key={part.call_id} className="message-tool">
            <ToolPart part={part} />
            {taskId && onOpenWorker && (
              <button
                className="task-link"
                onClick={() => onOpenWorker(taskId!)}
              >
                <Icon name="tasks" />
                <span>查看Sub Agent 对话</span>
                <Icon name="arrow" />
              </button>
            )}
          </div>
        );
      })}
    </>
  );
}
