"""Log Copilot SDK session events to stderr, which Foundry shows in the playground Log stream.

The in-process Copilot runtime doesn't write its own logs to stdout/stderr, so without
this the log stream shows only HTTP access lines while the agent works.

Settings (environment variables):
  SESSION_EVENT_LOG_LEVEL     INFO (default): user/assistant messages, model calls, usage,
                             tools, skills, sub-agents, errors.
                             DEBUG: also every other non-streaming event.
                             OFF: disable event logging.
  SESSION_EVENT_LOG_MAX_CHARS Truncate logged text to this many characters (default 500).
"""

import json
import logging
import os
import re
import time
from typing import Any

from copilot.session_events import SessionEventType

logger = logging.getLogger("agent.events")

# Token-by-token streaming events would flood the log stream.
_SKIPPED = {
    SessionEventType.ASSISTANT_MESSAGE_DELTA,
    SessionEventType.ASSISTANT_REASONING_DELTA,
    SessionEventType.ASSISTANT_STREAMING_DELTA,
    SessionEventType.ASSISTANT_TOOL_CALL_DELTA,
}
_REDACTIONS = [
    (re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)(bearer\s+)[\w\-.~+/=]{16,}"), r"\1[REDACTED]"),
]


def _configured_level() -> int | None:
    value = os.environ.get("SESSION_EVENT_LOG_LEVEL", "INFO").strip().upper()
    if value in ("OFF", "NONE", "FALSE", "0"):
        return None
    return logging.DEBUG if value == "DEBUG" else logging.INFO


def _max_chars() -> int:
    try:
        return max(50, int(os.environ.get("SESSION_EVENT_LOG_MAX_CHARS", "500")))
    except ValueError:
        return 500


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            value = str(value)
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    value = value.replace("\n", "\\n")
    return value if len(value) <= limit else f"{value[:limit]}… (+{len(value) - limit} chars)"


def _seconds(value: Any) -> str:
    total = getattr(value, "total_seconds", None)
    return f"{total():.1f}s" if total else "?"


class SessionEventLogger:
    """Callable for ``session.on(...)`` that logs one line per relevant session event."""

    def __init__(self, session_id: str | None):
        self._sid = (session_id or "")[:8]
        self._level = _configured_level()
        if self._level is not None and logger.getEffectiveLevel() > self._level:
            logger.setLevel(self._level)
        self._limit = _max_chars()
        self._tool_started: dict[str, tuple[str, float]] = {}

    @property
    def enabled(self) -> bool:
        return self._level is not None

    def __call__(self, event) -> None:
        if self._level is None or event.type in _SKIPPED:
            return
        try:
            self._log(event)
        except Exception:  # never let logging break the agent turn
            logger.debug("Failed to log session event %s", event.type, exc_info=True)

    def _emit(self, level: int, message: str, *args) -> None:
        if level >= self._level:
            logger.log(level, f"[{self._sid}] " + message, *args)

    def _log(self, event) -> None:
        t, d, n = event.type, event.data, self._limit
        get = lambda name: getattr(d, name, None)  # noqa: E731

        if t == SessionEventType.USER_MESSAGE:
            self._emit(logging.INFO, "user.message: %s", _text(get("content"), n))
        elif t == SessionEventType.ASSISTANT_MESSAGE:
            if get("content"):
                self._emit(logging.INFO, "assistant.message: %s", _text(get("content"), n))
        elif t == SessionEventType.MODEL_CALL_START:
            self._emit(logging.INFO, "model.call_start: model=%s", get("model") or "default")
        elif t == SessionEventType.MODEL_CALL_FINISHED:
            self._emit(logging.INFO, "model.call_finished: outcome=%s duration=%s",
                       getattr(get("outcome"), "value", get("outcome")), _seconds(get("dispatch_duration")))
        elif t == SessionEventType.ASSISTANT_USAGE:
            self._emit(logging.INFO, "assistant.usage: model=%s input_tokens=%s output_tokens=%s "
                       "cache_read_tokens=%s duration=%s", get("model"), get("input_tokens"),
                       get("output_tokens"), get("cache_read_tokens"), _seconds(get("duration")))
        elif t == SessionEventType.TOOL_EXECUTION_START:
            call_id, name = get("tool_call_id"), get("tool_name")
            if get("mcp_server_name"):
                name = f"{get('mcp_server_name')}/{get('mcp_tool_name') or name}"
            self._tool_started[call_id] = (name, time.monotonic())
            self._emit(logging.INFO, "tool.start: %s args=%s", name, _text(get("arguments"), n))
        elif t == SessionEventType.TOOL_EXECUTION_COMPLETE:
            name, started = self._tool_started.pop(get("tool_call_id"), ("?", None))
            elapsed = f"{time.monotonic() - started:.1f}s" if started else "?"
            if get("success"):
                result = get("result")
                self._emit(logging.INFO, "tool.complete: %s ok duration=%s result=%s",
                           name, elapsed, _text(getattr(result, "content", None), n))
            else:
                error = get("error")
                self._emit(logging.WARNING, "tool.complete: %s FAILED duration=%s error=%s",
                           name, elapsed, _text(getattr(error, "message", error), n))
        elif t == SessionEventType.SKILL_INVOKED:
            self._emit(logging.INFO, "skill.invoked: %s", get("name"))
        elif t == SessionEventType.SUBAGENT_STARTED:
            self._emit(logging.INFO, "subagent.started: %s", get("agent_name"))
        elif t in (SessionEventType.SUBAGENT_COMPLETED, SessionEventType.SUBAGENT_FAILED):
            if t == SessionEventType.SUBAGENT_COMPLETED:
                self._emit(logging.INFO, "subagent.completed: %s", get("agent_name"))
            else:
                self._emit(logging.WARNING, "subagent.failed: %s error=%s",
                           get("agent_name"), _text(get("error"), n))
        elif t == SessionEventType.SESSION_ERROR:
            self._emit(logging.ERROR, "session.error: type=%s status=%s message=%s", get("error_type"),
                       get("status_code"), _text(get("message"), n))
        elif t == SessionEventType.SESSION_WARNING:
            self._emit(logging.WARNING, "session.warning: %s", _text(get("message"), n))
        elif t == SessionEventType.SESSION_IDLE:
            self._emit(logging.INFO, "session.idle")
        elif t == SessionEventType.TOOL_SHELL_OUTPUT:
            self._emit(logging.DEBUG, "tool.shell_output: %s", _text(get("text"), n))
        else:
            self._emit(logging.DEBUG, "%s", getattr(t, "value", t))
