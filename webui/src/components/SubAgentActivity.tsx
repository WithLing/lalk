import type { ToolPart, WorkerReportPart } from "../runtime/contracts";
import { Icon } from "./DesktopUI";
import { MarkdownMessage } from "./MarkdownMessage";

type OpenWorker = { onOpenWorker?: (id: string) => void };

function WorkerLink({ taskId, onOpenWorker }: OpenWorker & { taskId?: string }) {
  if (!taskId || !onOpenWorker) return null;
  return (
    <button type="button" className="subagent-link" onClick={() => onOpenWorker(taskId)}>
      查看 Sub Agent 对话 <Icon name="arrow" />
    </button>
  );
}

export function SubAgentCall({ part, onOpenWorker }: OpenWorker & { part: ToolPart }) {
  let receipt: { task_id?: string; error?: string } = {};
  try { receipt = JSON.parse(part.result ?? "{}") ?? {}; } catch { /* Plain-text errors stay visible below. */ }
  const taskId = typeof receipt.task_id === "string" ? receipt.task_id : undefined;
  const title = typeof part.arguments.title === "string" ? part.arguments.title : "后台任务";
  const task = typeof part.arguments.task === "string" ? part.arguments.task : "";
  const status = part.state === "running" ? "正在派发" : part.state === "failed" ? "派发失败" : "已派发";
  return (
    <details className={`subagent-disclosure ${part.state}`} aria-label={`调用 Sub Agent · ${title}`}>
      <summary>
        <Icon name="tasks" />
        <span className="subagent-heading">调用 Sub Agent · {title}</span>
        <span className="subagent-status">{status}</span>
        <span className="subagent-chevron"><Icon name="arrow" /></span>
      </summary>
      <div className="subagent-body">
        <div className="subagent-caption">任务要求</div>
        <MarkdownMessage>{task || "正在准备任务内容…"}</MarkdownMessage>
        <div className={`subagent-receipt${part.state === "failed" ? " error" : ""}`}>
          {part.state === "running" ? "正在启动后台任务…" : part.state === "failed"
            ? receipt.error || part.result || "任务派发失败"
            : "调用回执：后台任务已启动"}
        </div>
        <WorkerLink taskId={taskId} onOpenWorker={onOpenWorker} />
      </div>
    </details>
  );
}

export function WorkerReport({ part, onOpenWorker }: OpenWorker & { part: WorkerReportPart }) {
  const status = part.kind === "completed" ? "已完成" : part.kind === "failed" ? "失败" : "需要回应";
  return (
    <details className={`subagent-disclosure ${part.kind}`} aria-label={`Sub Agent 返回 · ${part.title}`}>
      <summary>
        <Icon name="chat" />
        <span className="subagent-heading">Sub Agent 返回 · {part.title}</span>
        <span className="subagent-status">{status}</span>
        <span className="subagent-chevron"><Icon name="arrow" /></span>
      </summary>
      <div className="subagent-body">
        <div className="subagent-caption">Sub Agent 原始结果</div>
        <MarkdownMessage>{part.content || "任务已结束，未返回文字内容。"}</MarkdownMessage>
        <WorkerLink taskId={part.task_id} onOpenWorker={onOpenWorker} />
      </div>
    </details>
  );
}
