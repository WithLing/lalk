import { useEffect, useState } from "react";
import { ConfigurationPage } from "./components/ConfigurationPage";
import { ConversationPanel } from "./components/ConversationPanel";
import { VoicePage } from "./components/VoicePage";
import { WorkersPanel } from "./components/WorkersPanel";
import { DebugPanel } from "./components/DebugPanel";
import { Icon, Overlay } from "./components/DesktopUI";
import { isSessionActive } from "./runtime/status";
import { useConfiguration } from "./runtime/use-configuration";
import { useRuntime } from "./runtime/use-runtime";

export default function App() {
  const runtime = useRuntime();
  const { state } = runtime;
  const configuration = useConfiguration(state.connection);
  const [view, setView] = useState(
    window.location.hash.includes("settings") ? "settings" : "chat",
  );
  const [side, setSide] = useState<"workers" | "debug" | null>(null);
  const [selectedWorker, setSelectedWorker] = useState<string | null>(null);
  const [confirmNew, setConfirmNew] = useState(false);
  const active = isSessionActive(state.runtimeState);
  const pending =
    runtime.pendingCommand !== null || state.connection !== "ready";
  const config = configuration.response?.config;
  const configBusy =
    active ||
    state.workers.some((w) => w.status === "pending" || w.status === "running");
  const latestTurn = state.turns.filter((turn) => turn.assistant.parts[0]?.type !== "worker_report").at(-1);
  const interruption =
    latestTurn?.state === "interrupted"
      ? `${latestTurn.session_id}:${latestTurn.turn_id}`
      : null;
  useEffect(() => {
    document.documentElement.classList.remove("dark");
    document.title = "语音助手";
  }, []);
  useEffect(() => {
    if (configuration.response?.config === null) setView("settings");
  }, [configuration.response]);
  useEffect(() => {
    window.history.replaceState(null, "", `#/${view}`);
  }, [view]);
  const connect = () => {
    if (configuration.response === null) return;
    if (!config) {
      setView("settings");
      return;
    }
    void (active ? runtime.stop() : runtime.start()).catch(() => undefined);
  };
  const openWorker = (id: string) => {
    setSelectedWorker(id);
    setSide("workers");
  };
  const error =
    state.clientError ??
    state.error?.message ??
    configuration.response?.error ??
    configuration.requestError;
  const errorToast = error && (
    <aside className="desktop-error" role="alert">
      <span>{error}</span>
      <button
        className="ui-icon"
        aria-label="关闭警告"
        onClick={() => {
          runtime.clearError();
          configuration.clearResponseError();
        }}
      >
        <Icon name="close" />
      </button>
    </aside>
  );
  return (
    <>
      <div
        className="window-drag-region"
        data-tauri-drag-region
        aria-hidden="true"
      />
      {view === "settings" ? (
        <ConfigurationPage
          config={config ?? null}
          active={configBusy}
          loadError={configuration.response?.error ?? null}
          loading={configuration.loading}
          requestError={configuration.requestError}
          onBack={() => setView("chat")}
          onRetry={configuration.retry}
          onSave={configuration.save}
        />
      ) : (
        <main className="desktop-shell">
          <header className="desktop-topbar">
            <div className="toolbar-actions">
              <button
                className="ui-button"
                disabled={
                  pending || (!state.turns.length && !state.workers.length)
                }
                onClick={() => setConfirmNew(true)}
              >
                <Icon name="plus" />
                <span>新对话</span>
              </button>
              <span className="toolbar-divider" />
              <button
                className="ui-button"
                aria-pressed={side === "debug"}
                onClick={() => setSide(side === "debug" ? null : "debug")}
              >
                <Icon name="debug" />
                <span>调试器</span>
              </button>
            </div>
            <div className="toolbar-center">
              <i
                className={`status-dot ${state.connection === "ready" ? "connected" : ""}`}
              />
              <span>
                {config?.mode === "realtime" ? "Realtime" : "Pipeline"}
              </span>
              <small>
                {
                  {
                    connecting: "连接中",
                    syncing: "同步中",
                    disconnected: "连接断开",
                    ready: "",
                  }[state.connection]
                }
              </small>
            </div>
            <div className="toolbar-actions">
              <button
                className="ui-button compact-session"
                disabled={pending || configuration.response === null}
                aria-label={active ? "结束语音" : "开始语音"}
                onClick={connect}
              >
                <Icon name={active ? "stop" : "mic"} />
              </button>
              <button
                className="ui-button"
                aria-pressed={side === "workers"}
                onClick={() => {
                  setSelectedWorker(null);
                  setSide(side === "workers" ? null : "workers");
                }}
              >
                <Icon name="tasks" />
                <span>Sub Agent</span>
                <span className="ui-tag">{state.workers.length}</span>
              </button>
              <button className="ui-button" onClick={() => setView("settings")}>
                <Icon name="settings" />
                <span>设置</span>
              </button>
            </div>
          </header>
          <div className={`desktop-main ${side ? "side-open" : ""}`}>
            <VoicePage
              stage={state.stage}
              runtimeState={state.runtimeState}
              inputLevel={state.inputLevel}
              pending={pending || configuration.response === null}
              onToggleSession={connect}
            />
            <ConversationPanel
              turns={state.turns}
              liveTranscript={state.liveTranscript}
              runtimeState={state.runtimeState}
              stage={state.stage}
              inputLevel={state.inputLevel}
              interruptionSignal={interruption}
              pendingCommand={
                pending ? (runtime.pendingCommand ?? "connecting") : null
              }
              onSubmit={async (text) => {
                await runtime.submitText(text);
              }}
              onInterrupt={runtime.interrupt}
              onOpenWorker={openWorker}
            />
            {side === "workers" && (
              <WorkersPanel
                workers={state.workers}
                selected={selectedWorker}
                onSelect={setSelectedWorker}
                onClose={() => setSide(null)}
              />
            )}
            {side === "debug" && (
              <DebugPanel state={state} onClose={() => setSide(null)} />
            )}
          </div>
          {errorToast}
          {confirmNew && (
            <Overlay title="开始新对话？" onClose={() => setConfirmNew(false)}>
              <p className="dialog-copy">
                当前聊天和 Sub Agent 对话记录将被清除，后台任务会停止。已生成的文件保留。
              </p>
              <footer className="dialog-actions">
                <button
                  className="ui-button ui-outline"
                  onClick={() => setConfirmNew(false)}
                >
                  取消
                </button>
                <button
                  className="ui-button ui-primary"
                  disabled={pending}
                  onClick={() =>
                    void runtime.newConversation().then(
                      () => {
                        setConfirmNew(false);
                        setSelectedWorker(null);
                        setSide(null);
                      },
                      () => undefined,
                    )
                  }
                >
                  开始新对话
                </button>
              </footer>
              {error && (
                <p className="settings-error" role="alert">
                  {error}
                </p>
              )}
            </Overlay>
          )}
        </main>
      )}
    </>
  );
}
