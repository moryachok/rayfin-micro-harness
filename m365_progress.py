"""Show the Copilot harness's progress in Microsoft 365 Copilot and Teams.

Copilot SDK session events become Activity protocol streaming updates:
- live "informative updates" (one line under the user's message, replaced as work
  progresses): the agent's narration between tool calls, shell command
  descriptions, files it creates or edits, skills it uses, and failures;
- the final answer, followed by a short list of the steps the agent took, so the
  trace stays visible after the live updates disappear.

The model used here doesn't return reasoning summaries, so the agent's narration and
actions are its visible reasoning.

Settings (environment variables):
  M365_PROGRESS       steps (default): narration, actions, skills, and failures.
                      narration: only the agent's narration and skills.
                      off: no live updates.
  M365_STEP_SUMMARY   true (default) / false: append the steps list to the answer.
  M365_MAX_STEPS      steps shown in that list (default 12; earlier ones are counted).
"""

import asyncio
import logging
import os
import posixpath
import re
from collections.abc import AsyncIterator
from typing import Any

from copilot.session_events import SessionEventType

from event_log import _REDACTIONS

logger = logging.getLogger("agent.m365")

MAX_UPDATE_CHARS = 1000  # Teams limit for one informative update
_STEP_CHARS = 160
_FILE_TOOLS = {
    "view": "📄 Reading", "read_file": "📄 Reading",
    "create": "📝 Creating", "write_file": "📝 Creating",
    "edit": "✏️ Editing", "str_replace": "✏️ Editing", "str_replace_editor": "✏️ Editing",
}
_SEARCH_TOOLS = {"grep": "🔎 Searching", "glob": "🔎 Looking for files", "rg": "🔎 Searching"}
_SILENT_TOOLS = {"skill", "report_intent", "read_bash", "write_bash", "stop_bash", "list_bash"}


def _setting(name: str, default: str) -> str:
    return os.environ.get(name, default).strip().lower()


def _clean(text: Any, limit: int) -> str:
    """Single-line, redacted, truncated text for display."""
    value = " ".join(str(text or "").split())
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _first_sentence(text: str) -> str:
    match = re.match(r"(.+?[.!?])(\s|$)", text)
    return match.group(1) if match else text


def _args(data: Any) -> dict:
    args = getattr(data, "arguments", None)
    return args if isinstance(args, dict) else {}


class ProgressTracker:
    """Turns session events into live updates and a step history for one turn."""

    def __init__(self) -> None:
        mode = _setting("M365_PROGRESS", "steps")
        self.mode = mode if mode in ("steps", "narration", "off") else "steps"
        self.include_summary = _setting("M365_STEP_SUMMARY", "true") not in ("false", "0", "no", "off")
        try:
            self.max_steps = max(1, int(os.environ.get("M365_MAX_STEPS", "12")))
        except ValueError:
            self.max_steps = 12
        self.steps: list[str] = []
        self.final_text = ""
        self.error: str | None = None
        self._pending_message = ""
        self._tool_names: dict[str, str] = {}

    def _step(self, text: str) -> None:
        text = _clean(text, _STEP_CHARS)
        if text and (not self.steps or self.steps[-1] != text):
            self.steps.append(text)

    def _flush_narration(self) -> str | None:
        """The last assistant message was followed by a tool call, so it was narration."""
        message, self._pending_message = self._pending_message, ""
        if not message:
            return None
        self._step(f"💬 {_first_sentence(_clean(message, MAX_UPDATE_CHARS))}")
        return f"💬 {_clean(message, MAX_UPDATE_CHARS - 2)}"

    def handle(self, event) -> str | None:
        """Record one event; return the live update text to show, if any."""
        t, d = event.type, event.data
        if t == SessionEventType.ASSISTANT_MESSAGE:
            if content := (getattr(d, "content", "") or "").strip():
                self._pending_message = content
            return None
        if t == SessionEventType.TOOL_EXECUTION_START:
            narration = self._flush_narration()
            name = getattr(d, "tool_name", "") or ""
            self._tool_names[getattr(d, "tool_call_id", "")] = name
            action = self._describe_tool(name, _args(d), d)
            if action:
                self._step(action)
            if self.mode == "narration":
                return narration
            if narration and action:
                return f"{narration} · {action}"
            return action or narration
        if t == SessionEventType.SKILL_INVOKED:
            update = f"📘 Using the {getattr(d, 'name', 'requested')} skill"
            self._step(update)
            return update
        if t == SessionEventType.SUBAGENT_STARTED:
            name = getattr(d, "agent_display_name", None) or getattr(d, "agent_name", "sub-agent")
            update = f"🤖 Delegating to {name}"
            self._step(update)
            return update if self.mode == "steps" else None
        if t == SessionEventType.TOOL_EXECUTION_COMPLETE and not getattr(d, "success", True):
            name = self._tool_names.get(getattr(d, "tool_call_id", ""), "A step")
            update = f"⚠️ {name} failed — adjusting"
            self._step(update)
            return update if self.mode == "steps" else None
        if t == SessionEventType.SESSION_ERROR:
            self.error = _clean(getattr(d, "message", "error"), 300)
            return None
        if t == SessionEventType.SESSION_IDLE:
            self.finish()
        return None

    def finish(self) -> None:
        """The last assistant message with no tool call after it is the answer."""
        if self._pending_message:
            self.final_text, self._pending_message = self._pending_message, ""

    @staticmethod
    def _describe_tool(name: str, args: dict, data: Any) -> str | None:
        if name in _SILENT_TOOLS:
            return None
        if name in ("bash", "powershell", "shell"):
            return f"▶ {_clean(args.get('description') or args.get('command'), 200)}"
        if name in _FILE_TOOLS and args.get("path"):
            return f"{_FILE_TOOLS[name]} {posixpath.basename(str(args['path']).rstrip('/'))}"
        if name in _SEARCH_TOOLS:
            return f"{_SEARCH_TOOLS[name]} for {_clean(args.get('pattern'), 80)}"
        if name in ("web_fetch", "fetch"):
            return f"🌐 Fetching {_clean(args.get('url'), 200)}"
        if server := getattr(data, "mcp_server_name", None):
            tool = getattr(data, "mcp_tool_name", None) or name
            if "___" in tool:  # toolbox tools are named <server_label>___<tool>
                server, tool = tool.split("___", 1)
            detail = args.get("question") or args.get("query")
            label = f"🔧 {server}: {tool.replace('_', ' ')}"
            return f"{label}: {_clean(detail, 200)}" if detail else label
        return f"🔧 {name.replace('_', ' ')}"

    def answer(self) -> str:
        """Final answer, optionally followed by the steps list."""
        text = self.final_text or ("Sorry, I hit a problem finishing that." if self.error else "Done.")
        if not (self.include_summary and self.steps):
            return text
        shown = self.steps[-self.max_steps:]
        earlier = len(self.steps) - len(shown)
        lines = [f"{i}. {step}" for i, step in enumerate(shown, start=earlier + 1)]
        header = f"**Steps** ({len(self.steps)}"
        header += f", showing the last {len(shown)})" if earlier else ")"
        return f"{text}\n\n---\n{header}\n\n" + "\n".join(lines)


async def stream_turn(stream, events: AsyncIterator, tracker: ProgressTracker | None = None) -> ProgressTracker:
    """Drive one Copilot turn and render it on an Activity ``StreamingResponse``.

    Live updates are coalesced so only the latest one is sent (each replaces the
    previous one in the client anyway), and the SDK's timeout notice always names
    the current step. The SDK handles channel limits: 10 minutes in Teams, and a
    switch to non-streaming with a "still working" notice in Microsoft 365 Copilot.
    """
    tracker = tracker or ProgressTracker()
    latest: dict[str, str | None] = {"text": None}
    changed = asyncio.Event()
    done = False

    def show(text: str) -> None:
        latest["text"] = _clean(text, MAX_UPDATE_CHARS)
        stream.streaming_taking_too_long_message = _clean(
            f"Still working: {latest['text']}", MAX_UPDATE_CHARS - 60
        ) + "\n\nI'll post the result here when it's done."
        changed.set()

    async def pump() -> None:
        sent = None
        while not done:
            await changed.wait()
            changed.clear()
            text = latest["text"]
            if text and text != sent:
                try:
                    stream.queue_informative_update(text)
                    sent = text
                    await stream.wait_for_queue()
                except Exception:  # streaming can stop mid-turn; keep the turn running
                    logger.debug("Informative update not sent", exc_info=True)

    pump_task = asyncio.create_task(pump()) if tracker.mode != "off" else None
    show("🧠 Working on it…")
    try:
        async for event in events:
            update = tracker.handle(event)
            if update and pump_task:
                show(update)
    except Exception as exc:
        logger.error("Copilot turn failed: %s", exc, exc_info=True)
        tracker.error = tracker.error or type(exc).__name__
    finally:
        done = True
        changed.set()
        if pump_task:
            await asyncio.wait({pump_task}, timeout=5)
            pump_task.cancel()
    tracker.finish()
    if tracker.error and not tracker.final_text:
        logger.warning("Turn ended with error: %s", tracker.error)
    stream.queue_text_chunk(tracker.answer())
    await stream.end_stream()
    return tracker
