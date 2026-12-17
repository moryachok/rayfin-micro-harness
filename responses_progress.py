"""Show the Copilot harness's progress to Responses clients, such as the Foundry playground.

The turn is streamed as a Responses API **reasoning item** whose summary grows one
part per step (the agent's narration, shell command descriptions, files, skills,
toolbox calls, and failures), followed by the final answer as a normal message.
Clients that render reasoning summaries show the steps live, while the user waits.
The steps come from the same ProgressTracker used for Microsoft 365 Copilot and Teams.

Settings (environment variables):
  RESPONSES_PROGRESS  reasoning (default): stream steps as a reasoning summary.
                      off: send only the final answer.
"""

import logging
import os
from collections.abc import AsyncIterator

from azure.ai.agentserver.responses import ResponseEventStream

from m365_progress import ProgressTracker

logger = logging.getLogger("agent.responses")


def _enabled() -> bool:
    return os.environ.get("RESPONSES_PROGRESS", "reasoning").strip().lower() != "off"


async def response_events(stream: ResponseEventStream, events: AsyncIterator) -> AsyncIterator:
    """Yield Responses stream events for one Copilot turn."""
    tracker = ProgressTracker()
    show_steps = _enabled() and tracker.mode != "off"
    reasoning = None

    yield stream.emit_created()
    yield stream.emit_in_progress()
    if show_steps:  # show activity right away; the first model call can take a while
        reasoning = stream.add_output_item_reasoning_item()
        yield reasoning.emit_added()
        for item in reasoning.summary_part("🧠 Working on it…"):
            yield item
    try:
        async for event in events:
            update = tracker.handle(event)
            if update and show_steps:
                if reasoning is None:
                    reasoning = stream.add_output_item_reasoning_item()
                    yield reasoning.emit_added()
                for item in reasoning.summary_part(update):
                    yield item
    except Exception as exc:
        logger.error("Copilot turn failed: %s", exc, exc_info=True)
        tracker.error = tracker.error or type(exc).__name__
    tracker.finish()

    if reasoning is not None:
        yield reasoning.emit_done()
    answer = tracker.final_text or (
        "Sorry, I hit a problem finishing that." if tracker.error else "(no response)")
    for item in stream.output_item_message(answer):
        yield item
    yield stream.emit_completed()
