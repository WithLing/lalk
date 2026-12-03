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
  return (
    <section className="voice-stage-panel" aria-label="语音对话">
      <div className="voice-art">
        <canvas ref={canvas} aria-label="彩色方格声音动画" />
        <button
          className="call-button"
          aria-label={active ? "结束语音" : "开始语音"}
          title={active ? "结束语音" : "开始语音"}
          disabled={pending || runtimeState === "stopping"}
          onClick={onToggleSession}
        >
          <Icon name={active ? "stop" : "mic"} />
        </button>
      </div>
      <div className="voice-stage-status" role="status">
        <i
          className={`status-dot ${runtimeState === "running" ? "connected" : ""}`}
        />
        {status.label}
      </div>
      <div className="voice-stage-controls">
        <Icon name="mic" />
        <span>{status.hint}</span>
      </div>
    </section>
  );
}
