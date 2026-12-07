import { useEffect, useMemo, useRef, useState } from "react";
import { cancelWorker, getWorkerHistory } from "../api/http";
import type { Worker } from "../runtime/contracts";
import { ConversationMessage, MessageParts } from "./ConversationMessage";
import { Icon } from "./DesktopUI";
import { workerMessages } from "./worker-messages";

const statusLabels: Record<string, string> = {
  pending: "已受理",
  running: "执行中",
  completed: "本轮完成",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
};
export function workerActivityLabel(worker: Worker): string {
  if (worker.status !== "running") return statusLabels[worker.status] ?? worker.status;
  const activity = worker.activity;
  if (activity?.phase === "generating_tool") {
    return `正在生成 ${activity.tool || "工具"} 参数 · ${activity.characters ?? 0} 字符`;
  }
  if (activity?.phase === "running_tool") return `正在执行 ${activity.tool || "工具"}`;
  if (activity?.phase === "thinking") return "正在生成回复";
  return "执行中";
}

export function WorkersPanel({
  workers,
  selected,
  onSelect,
  onClose,
}: {
  workers: Worker[];
  selected: string | null;
  onSelect: (id: string | null) => void;
  onClose: () => void;
}) {
  const worker = workers.find((w) => w.task_id === selected);
  return (
    <aside className="desktop-sidebar" aria-label="Sub Agent">
      <header className="side-heading">
        {selected && (
          <button
            className="ui-icon"
            aria-label="返回Sub Agent 列表"
            onClick={() => onSelect(null)}
          >
            <Icon name="back" />
          </button>
        )}
        <strong>{worker?.title ?? "Sub Agent"}</strong>
        {!selected && <span className="ui-tag">{workers.length}</span>}
        <button className="ui-icon" aria-label="关闭侧栏" onClick={onClose}>
          <Icon name="close" />
        </button>
      </header>
      {selected ? (
        worker ? (
          <WorkerConversation key={worker.task_id} worker={worker} />
        ) : (
          <div className="side-empty">正在等待任务信息…</div>
        )
      ) : (
        <>
          <p className="list-label">当前对话中的任务</p>
          <div className="worker-list">
            {workers.length ? (
              workers.map((w) => (
                <button
                  className="worker-list-row"
                  key={w.task_id}
                  onClick={() => onSelect(w.task_id)}
                >
                  <span className="worker-list-icon">
                    <Icon name="chat" />
                  </span>
                  <span>
                    <strong>{w.title}</strong>
                    <small>
                      <i
                        className={`status-dot ${w.status === "running" ? "connected" : ""}`}
                      />
                      {workerActivityLabel(w)}
                    </small>
                  </span>
                  <Icon name="arrow" />
                </button>
              ))
            ) : (
              <div className="side-empty">当前还没有后台任务。</div>
            )}
          </div>
        </>
      )}
    </aside>
  );
}

function WorkerConversation({ worker }: { worker: Worker }) {
  const [history, setHistory] = useState<unknown[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [cancelling, setCancelling] = useState(false);
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const active = worker.status === "pending" || worker.status === "running";
  useEffect(() => {
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const load = async () => {
      try {
        const response = await getWorkerHistory(worker.task_id);
        if (!disposed) {
          setHistory(response.messages);
          setError("");
        }
      } catch (e) {
        if (!disposed)
          setError(e instanceof Error ? e.message : "读取子会话失败");
      } finally {
        if (!disposed) {
          setLoading(false);
          if (active) timer = setTimeout(() => void load(), 1000);
        }
      }
    };
    void load();
    return () => {
      disposed = true;
      clearTimeout(timer);
    };
  }, [worker.task_id, worker.status, worker.run_id, active, retry]);
  const messages = useMemo(() => workerMessages(history, worker), [history, worker]);
  useEffect(() => {
    if (follow.current && scroll.current)
      scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [history, worker.tools, worker.live_text]);
  const cancel = async () => {
    setCancelling(true);
    try {
      await cancelWorker(worker.task_id);
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "取消任务失败");
    } finally {
      setCancelling(false);
    }
  };
  return (
    <>
      <div className="side-info">
        <span>
          <i className={`status-dot ${active ? "connected" : ""}`} />
          {workerActivityLabel(worker)}
        </span>
        {active && (
          <button
            className="ui-button"
            disabled={cancelling}
            onClick={() => void cancel()}
          >
            {cancelling ? "取消中…" : "取消任务"}
          </button>
        )}
      </div>
      {error && (
        <div className="settings-error" role="alert">
          {error}
          <button className="ui-button" onClick={() => setRetry((r) => r + 1)}>
            重试
          </button>
        </div>
      )}
      <div
        className="worker-messages"
        ref={scroll}
        onScroll={(e) => {
          const el = e.currentTarget;
          follow.current =
            el.scrollHeight - el.scrollTop - el.clientHeight < 72;
        }}
      >
        {loading && <p className="side-empty">正在读取对话…</p>}
        {messages.map((message, index) => (
          <div key={index}>
            {message.role === "Router" ? (
              <ConversationMessage
                role="Router"
                text={message.parts
                  .filter((p) => p.type === "text")
                  .map((p) => p.text)
                  .join("\n")}
              />
            ) : (
              <MessageParts
                parts={message.parts}
                role="Worker"
                streaming={message.streaming}
              />
            )}
          </div>
        ))}
        {!loading && messages.length === 0 && (
          <div className="side-empty">
            {worker.result || (active ? "正在准备任务…" : "暂无对话记录")}
          </div>
        )}
        {worker.status === "failed" && (
          <p className="settings-error">{worker.result}</p>
        )}
      </div>
      <footer className="side-footer">
        在主对话中补充要求，Router 会继续协调这个任务。
      </footer>
    </>
  );
}
