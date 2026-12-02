import { useState } from "react";
import { cancelWorker, getWorkerHistory } from "../api/http";
import type { Worker } from "../runtime/contracts";

const statusLabels: Record<string, string> = {
  pending: "已受理", running: "执行中", completed: "本轮完成",
  failed: "失败", cancelled: "已取消", interrupted: "已中断",
};

export function WorkersPanel({ workers }: { workers: Worker[] }) {
  const [history, setHistory] = useState<Record<string, unknown[]>>({});
  const [error, setError] = useState("");

  async function showHistory(taskId: string) {
    try {
      const result = await getWorkerHistory(taskId);
      setHistory((current) => ({ ...current, [taskId]: result.messages }));
      setError("");
    } catch (e) { setError(String(e)); }
  }

  async function cancel(taskId: string) {
    try {
      await cancelWorker(taskId);
      setError("");
    } catch (e) { setError(String(e)); }
  }

  if (!workers.length) return null;
  return (
    <section aria-label="后台任务" className="workers-panel">
      <h3>后台任务</h3>
      {error && <p role="alert">{error}</p>}
      {workers.map((worker) => (
        <details key={worker.task_id}>
          <summary>{worker.title} · {statusLabels[worker.status] ?? worker.status}</summary>
          <small>任务 {worker.task_id}</small>
          <p>{worker.result}</p>
          <button onClick={() => void showHistory(worker.task_id)}>查看会话历史</button>
          {["pending", "running"].includes(worker.status) && (
            <button onClick={() => void cancel(worker.task_id)}>取消任务</button>
          )}
          <p>在对话中提及此任务即可追加要求，沿原历史继续。</p>
          <details>
            <summary>执行记录（{worker.trace.length}）</summary>
            {worker.trace.map((event, i) => (
              <details key={i}>
                <summary>{event.kind}</summary>
                <pre>{JSON.stringify(event.payload, null, 2)}</pre>
              </details>
            ))}
          </details>
          {history[worker.task_id] && <pre>{JSON.stringify(history[worker.task_id], null, 2)}</pre>}
        </details>
      ))}
    </section>
  );
}
