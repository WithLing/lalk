import { FormEvent, memo, useEffect, useRef, useState } from "react";
import type {
  LiveTranscript,
  RuntimeStage,
  RuntimeStatus,
  Turn,
} from "../runtime/contracts";
import {
  alignPartsToPlayback,
  conversationScrollKey,
} from "../runtime/playback-text";
import { ConversationMessage, MessageParts } from "./ConversationMessage";
import { Icon } from "./DesktopUI";
import { StreamingTranscript } from "./StreamingTranscript";

type StageTone =
  "idle" | "listening" | "thinking" | "responding" | "interrupted";

const interruptibleStages = new Set<RuntimeStage>([
  "thinking",
  "tool_running",
  "synthesizing",
  "playing",
]);

export const ConversationTurn = memo(function ConversationTurn({
  turn,
  onOpenWorker,
}: {
  turn: Turn;
  onOpenWorker?: (id: string) => void;
}) {
  const visibleParts =
    turn.state === "completed"
      ? turn.assistant.parts
      : alignPartsToPlayback(turn.assistant.parts, turn.assistant.spoken_text);

  return (
    <section className={`turn-group ${turn.state}`}>
      {(turn.source === "voice" || turn.source === "text") &&
        turn.user_text.trim() && (
          <ConversationMessage role="用户" text={turn.user_text} />
        )}
      <MessageParts
        parts={visibleParts}
        streaming={turn.state === "started"}
        onOpenWorker={onOpenWorker}
      />
      {turn.state === "interrupted" && turn.assistant.parts.length > 0 && (
        <div className="turn-state">
          <i />
          <span>你打断了上一条回复</span>
          <i />
        </div>
      )}
      {turn.error && (
        <article className="message-row error-row" aria-label="错误">
          <div className="message-content">{turn.error.message}</div>
        </article>
      )}
    </section>
  );
});

export function runtimeStagePresentation(
  stage: RuntimeStage,
  runtimeState: RuntimeStatus,
  interrupted: boolean,
): { label: string; hint: string; tone: StageTone } {
  if (interrupted) {
    return {
      label: "已打断回复",
      hint: "已停止本轮语音播放",
      tone: "interrupted",
    };
  }
  if (runtimeState === "starting") {
    return { label: "正在启动", hint: "正在准备语音服务", tone: "thinking" };
  }
  if (runtimeState === "stopping") {
    return { label: "正在停止", hint: "正在结束当前会话", tone: "idle" };
  }
  if (runtimeState !== "running") {
    return { label: "语音未开启", hint: "开始语音后可直接说话", tone: "idle" };
  }
  switch (stage) {
    case "user_speaking":
      return { label: "正在聆听", hint: "检测到你正在说话", tone: "listening" };
    case "listening":
      return { label: "正在聆听", hint: "我在听，直接说话", tone: "listening" };
    case "transcribing":
      return { label: "正在识别", hint: "正在整理你的语音", tone: "thinking" };
    case "thinking":
      return { label: "正在思考", hint: "正在组织回复", tone: "thinking" };
    case "tool_running":
      return { label: "正在处理", hint: "正在执行所需操作", tone: "thinking" };
    case "synthesizing":
      return { label: "正在回复", hint: "正在生成语音", tone: "responding" };
    case "playing":
      return { label: "正在回复", hint: "语音正在播放", tone: "responding" };
    default:
      return { label: "已准备好", hint: "等待你开始说话", tone: "idle" };
  }
}

export function ConversationPanel({
  turns,
  liveTranscript,
  runtimeState,
  stage,
  interruptionSignal,
  pendingCommand,
  onSubmit,
  onInterrupt,
  onOpenWorker,
}: {
  turns: Turn[];
  liveTranscript: LiveTranscript | null;
  runtimeState: RuntimeStatus;
  stage: RuntimeStage;
  inputLevel: number;
  interruptionSignal: string | null;
  pendingCommand: string | null;
  onSubmit: (text: string) => Promise<void>;
  onInterrupt: () => Promise<unknown>;
  onOpenWorker?: (id: string) => void;
}) {
  const [text, setText] = useState("");
  const [interruptionVisible, setInterruptionVisible] = useState(false);
  const previousInterruptionRef = useRef(interruptionSignal);
  const interruptionTimerRef = useRef<number | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const scrollFrameRef = useRef<number | null>(null);
  const stickToBottomRef = useRef(true);
  const running = runtimeState === "running";
  const canInterrupt = running && interruptibleStages.has(stage);
  const scrollKey = `${conversationScrollKey(turns)}:${liveTranscript?.text ?? ""}`;
  const stagePresentation = runtimeStagePresentation(
    stage,
    runtimeState,
    interruptionVisible,
  );
  useEffect(() => {
    if (!stickToBottomRef.current) return;
    if (scrollFrameRef.current !== null)
      window.cancelAnimationFrame(scrollFrameRef.current);
    scrollFrameRef.current = window.requestAnimationFrame(() => {
      scrollFrameRef.current = null;
      const element = scrollRef.current;
      if (element) element.scrollTop = element.scrollHeight;
    });
    return () => {
      if (scrollFrameRef.current !== null) {
        window.cancelAnimationFrame(scrollFrameRef.current);
        scrollFrameRef.current = null;
      }
    };
  }, [scrollKey]);

  useEffect(() => {
    if (!interruptionSignal) {
      previousInterruptionRef.current = null;
      setInterruptionVisible(false);
      if (interruptionTimerRef.current !== null) {
        window.clearTimeout(interruptionTimerRef.current);
        interruptionTimerRef.current = null;
      }
      return;
    }
    if (interruptionSignal === previousInterruptionRef.current) return;
    previousInterruptionRef.current = interruptionSignal;
    setInterruptionVisible(true);
    if (interruptionTimerRef.current !== null) {
      window.clearTimeout(interruptionTimerRef.current);
    }
    interruptionTimerRef.current = window.setTimeout(() => {
      interruptionTimerRef.current = null;
      setInterruptionVisible(false);
    }, 2_200);
  }, [interruptionSignal]);

  useEffect(
    () => () => {
      if (interruptionTimerRef.current !== null) {
        window.clearTimeout(interruptionTimerRef.current);
      }
    },
    [],
  );

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const value = text.trim();
    if (!value || !running || pendingCommand !== null) return;
    stickToBottomRef.current = true;
    void onSubmit(value).then(
      () => {
        setText("");
      },
      () => undefined,
    );
  };

  return (
    <section className="conversation-panel">
      <div
        className="conversation-scroll"
        ref={scrollRef}
        onScroll={(event) => {
          const element = event.currentTarget;
          stickToBottomRef.current =
            element.scrollHeight - element.scrollTop - element.clientHeight <
            72;
        }}
      >
        {turns.length === 0 && !liveTranscript?.text ? (
          <div className="conversation-empty">
            <Icon name="chat" />
            <span>
              {running
                ? "直接说话，或在下方输入消息。"
                : "开始语音，开启新对话"}
            </span>
          </div>
        ) : (
          <div className="message-list">
            {turns.map((turn) => (
              <ConversationTurn
                turn={turn}
                onOpenWorker={onOpenWorker}
                key={`${turn.session_id}-${turn.turn_id}`}
              />
            ))}
            {liveTranscript?.text && (
              <article
                className="message-row user-row live-transcript-row"
                aria-label="实时语音识别"
              >
                <div className="message-content">
                  <StreamingTranscript
                    text={liveTranscript.text}
                    isFinal={liveTranscript.is_final}
                  />
                </div>
              </article>
            )}
          </div>
        )}
      </div>

      <div className="chat-compose-area">
        <div className="chat-compose-status" role="status">
          <span>{stagePresentation.label}</span>
          {canInterrupt && (
            <button
              type="button"
              className="ui-button"
              disabled={pendingCommand !== null}
              onClick={() => void onInterrupt().catch(() => undefined)}
            >
              <Icon name="stop" />
              打断回复
            </button>
          )}
        </div>
        <form className="chat-composer" onSubmit={submit}>
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            aria-label="消息"
            placeholder={running ? "发送消息" : "开始语音后可发送消息"}
            disabled={!running}
            onKeyDown={(e) => {
              if (
                e.key === "Enter" &&
                !e.shiftKey &&
                !e.nativeEvent.isComposing
              ) {
                e.preventDefault();
                submit(e);
              }
            }}
          />
          <button
            className="send-button"
            type="submit"
            disabled={!running || !text.trim() || pendingCommand !== null}
            aria-label="发送消息"
          >
            <Icon name="send" />
          </button>
        </form>
      </div>
    </section>
  );
}
