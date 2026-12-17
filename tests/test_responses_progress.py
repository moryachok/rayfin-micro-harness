import asyncio
from types import SimpleNamespace

from copilot.session_events import SessionEventType
from azure.ai.agentserver.responses import ResponseEventStream

from responses_progress import response_events

RESPONSE_ID = "caresp_11259ae6647cbb3f00yN57EDMgK2NFWXn09GYXhCOd25ZM5eGx"


def _event(event_type, **data):
    return SimpleNamespace(type=event_type, data=SimpleNamespace(**data))


async def _turn(events):
    for event in events:
        yield event


def _collect(events):
    async def run():
        stream = ResponseEventStream(response_id=RESPONSE_ID)
        return [e async for e in response_events(stream, _turn(events))]
    return [dict(e) for e in asyncio.run(run())]


def test_steps_stream_as_reasoning_summary_before_the_answer():
    out = _collect([
        _event(SessionEventType.ASSISTANT_MESSAGE, content="I'll build the app."),
        _event(SessionEventType.TOOL_EXECUTION_START, tool_call_id="1", tool_name="bash",
               arguments={"command": "rayfin init", "description": "Scaffold Rayfin project"}),
        _event(SessionEventType.ASSISTANT_MESSAGE, content="Deployed the app."),
    ])
    summaries = [e["text"] for e in out if e["type"] == "response.reasoning_summary_text.done"]
    assert summaries == ["🧠 Working on it…", "💬 I'll build the app. · ▶ Scaffold Rayfin project"]
    done = [e["item"] for e in out if e["type"] == "response.output_item.done"]
    assert [item["type"] for item in done] == ["reasoning", "message"]
    assert done[1]["content"][0]["text"] == "Deployed the app."
    assert out[-1]["type"] == "response.completed"


def test_off_sends_only_the_answer(monkeypatch):
    monkeypatch.setenv("RESPONSES_PROGRESS", "off")
    out = _collect([_event(SessionEventType.ASSISTANT_MESSAGE, content="Hi.")])
    assert [e["item"]["type"] for e in out if e["type"] == "response.output_item.done"] == ["message"]
