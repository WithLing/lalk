import { useState } from "react";
import type { RuntimeState } from "../runtime/reducer";
import { Icon } from "./DesktopUI";
import { EventsPanel } from "./EventsPanel";
import { MetricsPanel } from "./MetricsPanel";
import { AdaptiveGateCard } from "./voice/AdaptiveGateCard";

export function DebugPanel({
  state,
  onClose,
}: {
  state: RuntimeState;
  onClose: () => void;
}) {
  const [tab, setTab] = useState("events");
  return (
    <aside className="desktop-sidebar debug-sidebar" aria-label="调试器">
      <header className="side-heading">
        <Icon name="debug" />
        <strong>调试器</strong>
        <button className="ui-icon" aria-label="关闭侧栏" onClick={onClose}>
          <Icon name="close" />
        </button>
      </header>
      <nav className="debug-tabs" aria-label="调试内容">
        {[
          ["events", "事件"],
          ["metrics", "性能指标"],
          ["gate", "实时检测"],
        ].map(([key, label]) => (
          <button
            key={key}
            aria-pressed={tab === key}
            onClick={() => setTab(key)}
          >
            {label}
          </button>
        ))}
      </nav>
      {tab === "events" ? (
        <EventsPanel
          logs={state.logs}
          collapsed={false}
          onToggleCollapsed={() => undefined}
        />
      ) : (
        <div className="debug-content">
          {tab === "metrics" ? (
            <MetricsPanel turns={state.turns} />
          ) : state.inputGate ? (
            <AdaptiveGateCard
              gate={state.inputGate}
              speechDetected={state.stage === "user_speaking"}
            />
          ) : (
            <div className="side-empty">
              暂无实时检测数据。开始语音后显示输入电平与检测门槛。
            </div>
          )}
        </div>
      )}
    </aside>
  );
}
