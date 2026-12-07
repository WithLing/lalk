import type { RuntimeStage, RuntimeStatus } from "../runtime/contracts";
import { isSessionActive } from "../runtime/status";
import { runtimeStagePresentation } from "./ConversationPanel";
import { useVoiceAnimation } from "./voice/useVoiceAnimation";
import { Icon } from "./DesktopUI";

export function VoicePage({
  stage,
  runtimeState,
  inputLevel,
  pending,
  onToggleSession,
}: {
  stage: RuntimeStage;
  runtimeState: RuntimeStatus;
  inputLevel: number;
  pending: boolean;
  onToggleSession: () => void;
}) {
  const canvas = useVoiceAnimation(stage, runtimeState, inputLevel);
  const active = isSessionActive(runtimeState);
  const status = runtimeStagePresentation(stage, runtimeState, false);
  const busy = pending || runtimeState === "starting" || runtimeState === "stopping";
  const actionLabel = runtimeState === "starting"
    ? "正在连接…"
    : runtimeState === "stopping"
      ? "正在结束…"
      : pending
        ? active ? "正在结束…" : "正在连接…"
        : active ? "结束对话" : "开始对话";
  return (
    <section className="voice-stage-panel" aria-label="语音对话">
      <div className="voice-art">
        <canvas ref={canvas} aria-label="彩色方格声音动画" />
      </div>
      <div className="voice-stage-status" role="status">
        <i
          className={`status-dot ${runtimeState === "running" ? "connected" : ""}`}
        />
        {status.label}
      </div>
      <button
        type="button"
        className="call-button"
        aria-label={actionLabel}
        aria-busy={busy}
        disabled={busy}
        onClick={onToggleSession}
      >
        {busy ? (
          <i className="model-spinner" aria-hidden="true" />
        ) : (
          <Icon name={active ? "stop" : "mic"} />
        )}
        <span>{actionLabel}</span>
      </button>
    </section>
  );
}
