from datetime import UTC, datetime

import pytest
from lalk_server.proactive import ProactiveRequest, ProactiveState
from lalk_server.protocol import (
    COMMAND_ADAPTER,
    NewConversationCommand,
    RuntimeView,
)

from lalk.observability import (
    AgentRequestEvent,
    AgentTextEvent,
    InputLevelEvent,
    InputSource,
    MetricsEvent,
    PlaybackEvent,
    PlaybackState,
    RealtimeResponseEvent,
    SessionEvent,
    SessionState,
    SpeechEvent,
    SpeechState,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
    TranscriptEvent,
    TurnEvent,
    TurnMetrics,
    TurnState,
    UserInputEvent,
)


def test_runtime_view_projects_live_transcript_until_turn_input() -> None:
    view = RuntimeView("running")
    queue = view.subscribe()
    queue.get_nowait()

    view.on_event(
        TranscriptEvent(
            session_id="session",
            text="你好",
            is_final=False,
            language="zh",
        )
    )

    message = queue.get_nowait()
    assert message["type"] == "transcript.update"
    assert message["data"]["is_final"] is False
    assert view.snapshot()["live_transcript"] == {
        "text": "你好",
        "is_final": False,
        "language": "zh",
    }

    view.on_event(
        UserInputEvent(
            session_id="session",
            turn_id=1,
            source=InputSource.VOICE,
            text="你好",
        )
    )
    assert view.snapshot()["live_transcript"] is None


def test_runtime_view_projects_ordered_text_and_tool_parts() -> None:
    view = RuntimeView("idle")
    view.on_event(SessionEvent(session_id="session", state=SessionState.STARTING))
    view.on_event(SessionEvent(session_id="session", state=SessionState.READY))
    view.on_event(
        UserInputEvent(
            session_id="session",
            turn_id=1,
            source=InputSource.TEXT,
            text="天气如何",
        )
    )
    view.on_event(TurnEvent(session_id="session", turn_id=1, state=TurnState.STARTED))
    view.on_event(AgentTextEvent(session_id="session", turn_id=1, delta="我查一下。"))
    view.on_event(
        ToolCallStartedEvent(
            session_id="session",
            turn_id=1,
            call_id="call-1",
            name="weather",
            arguments={"city": "上海"},
        )
    )
    assert view.stage == "tool_running"
    view.on_event(
        ToolCallFinishedEvent(
            session_id="session",
            turn_id=1,
            call_id="call-1",
            name="weather",
            result="晴",
            succeeded=True,
            elapsed_ms=25.0,
            file_changes=(
                {
                    "path": "sale_agent.md",
                    "added": 1,
                    "deleted": 1,
                    "unified_diff": (
                        "--- sale_agent.md\n"
                        "+++ sale_agent.md\n"
                        "@@ -4 +4 @@\n"
                        "-先介绍价格\n"
                        "+先询问招聘人数"
                    ),
                },
            ),
        )
    )
    view.on_event(AgentTextEvent(session_id="session", turn_id=1, delta="今天晴。"))
    view.on_event(
        PlaybackEvent(
            session_id="session",
            turn_id=1,
            state=PlaybackState.FINISHED,
            spoken_text="我查一下。今天晴。",
        )
    )
    metrics = TurnMetrics(turn_ms=100.0, llm_usage={"total_tokens": 12})
    view.on_event(MetricsEvent(session_id="session", turn_id=1, metrics=metrics))
    view.on_event(TurnEvent(session_id="session", turn_id=1, state=TurnState.COMPLETED))

    turn = view.snapshot()["turns"][0]
    assert turn["session_id"] == "session"
    assert turn["assistant"]["parts"] == [
        {"type": "text", "text": "我查一下。"},
        {
            "type": "tool",
            "call_id": "call-1",
            "name": "weather",
            "arguments": {"city": "上海"},
            "state": "succeeded",
            "result": "晴",
            "elapsed_ms": 25.0,
            "file_changes": [
                {
                    "path": "sale_agent.md",
                    "added": 1,
                    "deleted": 1,
                    "unified_diff": (
                        "--- sale_agent.md\n"
                        "+++ sale_agent.md\n"
                        "@@ -4 +4 @@\n"
                        "-先介绍价格\n"
                        "+先询问招聘人数"
                    ),
                }
            ],
        },
        {"type": "text", "text": "今天晴。"},
    ]
    assert turn["assistant"]["playback_state"] == "finished"
    assert turn["assistant"]["spoken_text"] == "我查一下。今天晴。"
    assert turn["metrics"]["turn_ms"] == 100.0
    assert view.stage == "listening"


def test_subscriber_receives_snapshot_then_ordered_events() -> None:
    view = RuntimeView("idle")
    queue = view.subscribe()

    first = queue.get_nowait()
    view.on_event(SessionEvent(session_id="session", state=SessionState.STARTING))
    second = queue.get_nowait()

    assert first["type"] == "snapshot"
    assert first["data"]["session_id"] is None
    assert second["type"] == "session.state"
    assert second["seq"] == 1
    assert second["stage"] == "starting"


def test_runtime_view_projects_microphone_input_level() -> None:
    view = RuntimeView("running")
    queue = view.subscribe()
    queue.get_nowait()

    view.on_event(
        InputLevelEvent(
            session_id="session",
            level=0.25,
            level_db=-12.0,
            noise_floor_db=-32.0,
            threshold_db=-25.0,
            gate_mode="normal",
            gate_passed=True,
        )
    )

    message = queue.get_nowait()
    assert message["type"] == "audio.input_level"
    assert message["data"]["level"] == 0.25
    assert message["data"]["threshold_db"] == -25.0
    assert view.snapshot()["input_level"] == 0.25
    assert view.snapshot()["input_gate"] == {
        "level_db": -12.0,
        "noise_floor_db": -32.0,
        "threshold_db": -25.0,
        "mode": "normal",
        "passed": True,
    }


def test_agent_request_event_exposes_count_without_model_messages() -> None:
    view = RuntimeView("idle")
    queue = view.subscribe()
    queue.get_nowait()

    view.on_event(
        AgentRequestEvent(
            session_id="session",
            turn_id=1,
            messages=(
                {"role": "system", "content": "private instructions"},
                {"role": "user", "content": "hello"},
            ),
        )
    )

    message = queue.get_nowait()
    assert message["type"] == "agent.request"
    assert message["data"] == {
        "session_id": "session",
        "turn_id": 1,
        "message_count": 2,
    }


def test_restored_turns_survive_a_new_session() -> None:
    restored = {
        "session_id": "previous-session",
        "turn_id": 1,
        "source": "text",
        "user_text": "previous",
        "state": "completed",
        "assistant": {
            "parts": [{"type": "text", "text": "answer"}],
            "playback_state": "finished",
            "spoken_text": "answer",
        },
        "metrics": None,
        "error": None,
    }
    view = RuntimeView("idle", turns=[restored])

    view.on_event(
        SessionEvent(session_id="current-session", state=SessionState.STARTING)
    )
    view.on_event(
        UserInputEvent(
            session_id="current-session",
            turn_id=1,
            source=InputSource.TEXT,
            text="current",
        )
    )

    turns = view.snapshot()["turns"]
    assert [turn["session_id"] for turn in turns] == [
        "previous-session",
        "current-session",
    ]
    assert view.persisted_turns() == [restored]


def test_session_stop_discards_an_uncommitted_turn() -> None:
    view = RuntimeView("idle")
    view.on_event(SessionEvent(session_id="session", state=SessionState.STARTING))
    view.on_event(
        UserInputEvent(
            session_id="session",
            turn_id=1,
            source=InputSource.TEXT,
            text="unfinished",
        )
    )
    view.on_event(TurnEvent(session_id="session", turn_id=1, state=TurnState.STARTED))

    assert len(view.snapshot()["turns"]) == 1

    view.on_event(SessionEvent(session_id="session", state=SessionState.STOPPED))

    assert view.snapshot()["turns"] == []


def test_new_conversation_command_and_projection() -> None:
    command = COMMAND_ADAPTER.validate_python(
        {"id": "new-1", "type": "conversation.new"}
    )
    view = RuntimeView(
        "idle",
        turns=[
            {
                "session_id": "session",
                "turn_id": 1,
                "state": "completed",
            }
        ],
    )

    assert isinstance(command, NewConversationCommand)

    view.new_conversation()

    assert view.snapshot()["turns"] == []


def test_proactive_offer_and_hidden_input_are_projected_safely() -> None:
    view = RuntimeView("running")
    queue = view.subscribe()
    queue.get_nowait()
    request = ProactiveRequest(
        id="request-1",
        title="产品会议",
        instruction="private agent instruction",
        available_at=datetime.now(UTC),
        state=ProactiveState.OFFERED,
    )

    view.set_proactive_offer(request)
    offer_message = queue.get_nowait()
    view.on_event(
        UserInputEvent(
            session_id="session",
            turn_id=1,
            source=InputSource.PROACTIVE,
            text="private agent instruction",
        )
    )
    input_message = queue.get_nowait()

    assert offer_message["data"]["offer"] == {
        "id": "request-1",
        "title": "产品会议",
        "available_at": request.available_at.isoformat(),
        "state": "offered",
    }
    assert "instruction" not in offer_message["data"]["offer"]
    assert input_message["data"]["text"] == ""
    assert view.snapshot()["turns"][0]["source"] == "proactive"
    assert view.snapshot()["turns"][0]["user_text"] == ""


def test_followup_internal_input_is_hidden() -> None:
    view = RuntimeView("running")
    queue = view.subscribe()
    queue.get_nowait()

    view.on_event(
        UserInputEvent(
            session_id="session",
            turn_id=1,
            source=InputSource.FOLLOWUP,
            text="private follow-up instruction",
        )
    )
    message = queue.get_nowait()

    assert message["data"]["text"] == ""
    assert view.snapshot()["turns"][0]["source"] == "followup"
    assert view.snapshot()["turns"][0]["user_text"] == ""


def test_opening_internal_input_is_hidden() -> None:
    view = RuntimeView("running")
    queue = view.subscribe()
    queue.get_nowait()

    view.on_event(
        UserInputEvent(
            session_id="session",
            turn_id=1,
            source=InputSource.OPENING,
            text="private opening instruction",
        )
    )
    message = queue.get_nowait()

    assert message["data"]["text"] == ""
    assert view.snapshot()["turns"][0]["source"] == "opening"
    assert view.snapshot()["turns"][0]["user_text"] == ""


@pytest.mark.parametrize(
    "transcript_at", ["before_response", "during_playback", "after_playback"]
)
def test_realtime_voice_returns_to_listening_after_final_transcript(transcript_at):
    view = RuntimeView("running")
    view.realtime_mode = True
    view.on_event(SpeechEvent(session_id="s", state=SpeechState.STARTED))
    view.on_event(SpeechEvent(session_id="s", state=SpeechState.STOPPED))
    assert view.stage == "transcribing"
    transcript = TranscriptEvent(session_id="s", text="三加四", is_final=True)
    if transcript_at == "before_response":
        view.on_event(transcript)
    view.on_event(
        RealtimeResponseEvent(session_id="s", response_id="r", kind="started")
    )
    view.on_event(PlaybackEvent(session_id="s", turn_id=1, state=PlaybackState.STARTED))
    if transcript_at == "during_playback":
        view.on_event(transcript)
        assert view.stage == "playing"
    view.on_event(
        RealtimeResponseEvent(
            session_id="s", response_id="r", kind="done", status="completed"
        )
    )
    view.on_event(
        PlaybackEvent(session_id="s", turn_id=1, state=PlaybackState.FINISHED)
    )
    if transcript_at == "after_playback":
        view.on_event(transcript)
    assert view.stage == "listening"
    assert view.snapshot()["stage"] == "listening"
    assert view.turns[0]["user_text"] == "三加四"


def test_worker_projection_keeps_current_text_and_one_record_per_tool():
    view = RuntimeView("running")
    view.worker_event(
        {
            "type": "worker.state",
            "child": {"task_id": "t", "tools": {}, "live_text": ""},
        }
    )
    for delta in ("hello", " world"):
        view.worker_event(
            {"type": "worker.text", "task_id": "t", "run_id": "r", "delta": delta}
        )
    assert view.snapshot()["workers"][0]["live_text"] == "hello world"
    for state in ("running", "succeeded"):
        view.worker_event(
            {
                "type": "worker.tool",
                "task_id": "t",
                "run_id": "r",
                "tool": {"call_id": "c", "state": state},
            }
        )
    worker = view.snapshot()["workers"][0]
    assert worker["tools"] == {"c": {"call_id": "c", "state": "succeeded"}}
    assert "trace" not in worker
    view.worker_event(
        {
            "type": "worker.text",
            "task_id": "t",
            "run_id": "r",
            "delta": "",
            "reset": True,
        }
    )
    assert view.snapshot()["workers"][0]["live_text"] == ""


def test_late_realtime_transcript_moves_preview_into_one_user_message():
    view = RuntimeView("running")
    view.realtime_mode = True
    view.on_event(SpeechEvent(session_id="s", state=SpeechState.STOPPED))
    view.on_event(
        RealtimeResponseEvent(session_id="s", response_id="r", kind="started")
    )
    queue = view.subscribe()
    queue.get_nowait()
    view.on_event(TranscriptEvent(session_id="s", text="你好", is_final=True))
    preview = queue.get_nowait()
    committed = queue.get_nowait()
    assert preview["type"] == "transcript.update"
    assert committed["type"] == "realtime.update"
    assert [t["user_text"] for t in committed["data"]["turns"]] == ["你好"]
    assert view.snapshot()["live_transcript"] is None


def test_realtime_stream_sends_deltas_and_preserves_text_tool_order():
    view = RuntimeView("running")
    view.realtime_mode = True
    queue = view.subscribe()
    queue.get_nowait()
    view.on_event(
        RealtimeResponseEvent(session_id="s", response_id="r", kind="started")
    )
    assert queue.get_nowait()["type"] == "realtime.update"
    for _ in range(100):
        view.on_event(
            RealtimeResponseEvent(
                session_id="s", response_id="r", kind="text", text="字"
            )
        )
        update = queue.get_nowait()
        assert update["type"] == "assistant.text.delta"
        assert update["data"] == {"session_id": "s", "turn_id": 1, "delta": "字"}
    view.on_event(
        ToolCallStartedEvent(
            session_id="s", turn_id=1, call_id="c", name="read_file", arguments={}
        )
    )
    assert queue.get_nowait()["type"] == "tool.started"
    view.on_event(
        RealtimeResponseEvent(session_id="s", response_id="r", kind="text", text="继续")
    )
    assert queue.get_nowait()["type"] == "assistant.text.delta"
    parts = view.snapshot()["turns"][0]["assistant"]["parts"]
    assert [part["type"] for part in parts] == ["text", "tool", "text"]
    assert parts[0]["text"] == "字" * 100 and parts[2]["text"] == "继续"
    view.on_event(
        RealtimeResponseEvent(
            session_id="s", response_id="r", kind="done", status="completed"
        )
    )
    final = queue.get_nowait()
    assert final["type"] == "realtime.update"
    assert final["data"]["turns"][0]["assistant"]["parts"] == parts


def test_background_turn_does_not_display_an_internal_user_message():
    view = RuntimeView("running")
    view.on_event(
        UserInputEvent(
            session_id="s",
            turn_id=1,
            source=InputSource.BACKGROUND,
            text="internal report trigger",
        )
    )
    turn = view.snapshot()["turns"][0]
    assert turn["source"] == "background"
    assert turn["user_text"] == ""


@pytest.mark.parametrize("realtime", [False, True])
def test_worker_reports_survive_interruption_and_reconnect(realtime):
    from lalk.realtime import BackgroundMessage

    view = RuntimeView("running")
    view.realtime_mode = realtime
    view.on_event(UserInputEvent(
        session_id="session", turn_id=1, source=InputSource.TEXT, text="检查 README"
    ))
    view.on_event(TurnEvent(session_id="session", turn_id=1, state=TurnState.STARTED))
    queue = view.subscribe()
    queue.get_nowait()
    message = BackgroundMessage("child", "run", "completed", "检查结果", True)
    assert view.add_worker_report(message, "检查 README")
    event = queue.get_nowait()
    assert event["type"] == "worker.report"
    assert event["data"]["turn"]["assistant"]["parts"][0]["content"] == "检查结果"
    assert view._active_turn_id == 1
    assert not view.add_worker_report(message, "检查 README")
    view.on_event(
        TurnEvent(session_id="session", turn_id=1, state=TurnState.INTERRUPTED)
    )
    restored = RuntimeView("idle", turns=view.persisted_turns())
    assert not restored.add_worker_report(message, "检查 README")
    assert restored.snapshot()["turns"][-1] == event["data"]["turn"]
    restored.new_conversation()
    assert restored.snapshot()["turns"] == []


def test_worker_reports_show_questions_and_failures_but_not_progress():
    from lalk.realtime import BackgroundMessage

    view = RuntimeView("idle")
    assert not view.add_worker_report(
        BackgroundMessage("child", "run", "message", "读取中"), "检查 README"
    )
    assert view.add_worker_report(
        BackgroundMessage("child", "run", "message", "需要检查哪个版本？", True),
        "检查 README",
    )
    assert view.add_worker_report(
        BackgroundMessage("child", "run", "failed", "无法读取文件", True), "检查 README"
    )
    assert len(view.persisted_turns()) == 2
