import type {
  AssistantPart,
  ToolPart,
  Worker,
} from "../runtime/contracts";
import { asObject, asText } from "./configuration/model";

export interface WorkerMessage {
  role: "Router" | "Worker";
  parts: AssistantPart[];
  streaming?: boolean;
}
const contentText = (value: unknown): string =>
  typeof value === "string"
    ? value
    : Array.isArray(value)
      ? value
          .map((p) => asText(asObject(p).text))
          .filter(Boolean)
          .join("\n")
      : "";
const argumentsObject = (value: unknown) => {
  if (typeof value !== "string") return asObject(value);
  try {
    return asObject(JSON.parse(value));
  } catch {
    return { arguments: value };
  }
};

// History owns message content. Compact tool metadata supplies status and diffs;
// live_text contains only the current response, never a replay of raw events.
export function workerMessages(
  history: unknown[],
  worker: Worker,
): WorkerMessage[] {
  const tools = new Map<string, ToolPart>(Object.values(worker.tools).map((tool) => [
    tool.call_id, {type: "tool", result: null, ...tool},
  ]));
  const seen = new Set<string>();
  const result: WorkerMessage[] = [];
  const pending = new Map<string, ToolPart>();
  for (const value of history) {
    const message = asObject(value);
    const text = contentText(message.content);
    if (message.role === "user") {
      if (text)
        result.push({ role: "Router", parts: [{ type: "text", text }] });
    } else if (message.role === "assistant") {
      const parts: AssistantPart[] = text ? [{ type: "text", text }] : [];
      for (const value of Array.isArray(message.tool_calls)
        ? message.tool_calls
        : []) {
        const call = asObject(value);
        const fn = asObject(call.function);
        const id = asText(call.id);
        const part: ToolPart = {
          type: "tool",
          call_id: id,
          name: asText(fn.name),
          arguments: argumentsObject(fn.arguments),
          state: "running",
          result: null,
          elapsed_ms: null,
          ...tools.get(id),
        };
        seen.add(id);
        pending.set(id, part);
        parts.push(part);
      }
      if (parts.length) result.push({ role: "Worker", parts });
    } else if (message.role === "tool") {
      const part = pending.get(asText(message.tool_call_id));
      if (part) {
        part.result = text;
        if (part.state === "running") part.state = "succeeded";
      }
    }
  }
  if (worker.status === "pending" || worker.status === "running") {
    for (const tool of Object.values(worker.tools)) {
      if (tool.run_id === worker.run_id && !seen.has(tool.call_id)) {
        result.push({role: "Worker", parts: [tools.get(tool.call_id)!]});
      }
    }
    const delta = worker.live_text;
    if (delta)
      result.push({
        role: "Worker",
        parts: [{ type: "text", text: delta }],
        streaming: true,
      });
  }
  return result;
}
