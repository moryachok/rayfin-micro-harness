from types import SimpleNamespace

from copilot.session_events import SessionEventType

from m365_progress import ProgressTracker


def _event(event_type, **data):
    return SimpleNamespace(type=event_type, data=SimpleNamespace(**data))


def _run(tracker, events):
    updates = [tracker.handle(e) for e in events]
    tracker.finish()
    return [u for u in updates if u]


def test_narration_before_tools_is_progress_and_last_message_is_answer(monkeypatch):
    monkeypatch.setenv("M365_STEP_SUMMARY", "false")
    tracker = ProgressTracker()
    updates = _run(tracker, [
        _event(SessionEventType.ASSISTANT_MESSAGE, content="I'll scaffold the app. Then deploy it."),
        _event(SessionEventType.TOOL_EXECUTION_START, tool_call_id="1", tool_name="bash",
               arguments={"command": "rayfin init app", "description": "Scaffold Rayfin project"}),
        _event(SessionEventType.TOOL_EXECUTION_COMPLETE, tool_call_id="1", success=False),
        _event(SessionEventType.ASSISTANT_MESSAGE, content="Deployed **Robot dashboard**."),
    ])
    assert updates == ["💬 I'll scaffold the app. Then deploy it. · ▶ Scaffold Rayfin project",
                       "⚠️ bash failed — adjusting"]
    assert tracker.steps == ["💬 I'll scaffold the app.", "▶ Scaffold Rayfin project",
                             "⚠️ bash failed — adjusting"]
    assert tracker.answer() == "Deployed **Robot dashboard**."


def test_narration_mode_shows_only_narration_and_skills(monkeypatch):
    monkeypatch.setenv("M365_PROGRESS", "narration")
    tracker = ProgressTracker()
    updates = _run(tracker, [
        _event(SessionEventType.ASSISTANT_MESSAGE, content="Checking the workspace."),
        _event(SessionEventType.TOOL_EXECUTION_START, tool_call_id="1", tool_name="bash",
               arguments={"command": "ls"}),
        _event(SessionEventType.TOOL_EXECUTION_START, tool_call_id="2", tool_name="bash",
               arguments={"command": "pwd"}),
        _event(SessionEventType.SKILL_INVOKED, name="rayfin-token"),
    ])
    assert updates == ["💬 Checking the workspace.", "📘 Using the rayfin-token skill"]


def test_toolbox_tool_shows_server_label_and_question():
    tracker = ProgressTracker()
    update = tracker.handle(_event(
        SessionEventType.TOOL_EXECUTION_START, tool_call_id="1", tool_name="toolbox-workiq___ask",
        mcp_server_name="toolbox", mcp_tool_name="workiq___ask",
        arguments={"question": "What are my meetings today?"}))
    assert update == "🔧 workiq: ask: What are my meetings today?"


def test_steps_summary_is_capped_and_secrets_are_redacted(monkeypatch):
    monkeypatch.setenv("M365_MAX_STEPS", "2")
    tracker = ProgressTracker()
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJhdWQiOiJodHRwczovL2FwaSJ9.c2lnbmF0dXJlc2lnbmF0dXJl"
    _run(tracker, [
        _event(SessionEventType.TOOL_EXECUTION_START, tool_call_id=str(i), tool_name="bash",
               arguments={"command": f"step {i} RAYFIN_TOKEN={jwt}"})
        for i in range(1, 4)
    ] + [_event(SessionEventType.ASSISTANT_MESSAGE, content="All done.")])
    answer = tracker.answer()
    assert jwt not in answer
    assert answer.startswith("All done.\n\n---\n**Steps** (3, showing the last 2)")
    assert "2. ▶ step 2 RAYFIN_TOKEN=[REDACTED_JWT]" in answer
    assert "3. ▶ step 3" in answer and "1. ▶" not in answer
