# Copyright (c) Microsoft. All rights reserved.

"""rayfin-hosted-agent: Microsoft Copilot SDK (Copilot harness) hosted on Microsoft Foundry.

The container ships the Rayfin CLI (`rayfin`), the Fabric CLI (`fab`), and
fabric-cicd, so the agent can build Rayfin apps and deploy Fabric items from its shell.

Supports two auth modes selected automatically by environment variables:
  - FOUNDRY_PROJECT_ENDPOINT + AZURE_AI_MODEL_DEPLOYMENT_NAME set
        → uses a BYOK Foundry model via Managed Identity (default when hosted)
  - GITHUB_TOKEN set → uses the GitHub Copilot model
"""

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import sys
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import get_request_context
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from azure.ai.agentserver.responses import (
    CreateResponse,
    ResponseContext,
    ResponseEventStream,
    ResponsesAgentServerHost,
)
from copilot import CopilotClient, NamedProviderConfig, PermissionHandler
from copilot.session_events import SessionEventType

from event_log import SessionEventLogger
from m365_progress import stream_turn
from responses_progress import response_events
from toolbox_proxy import ToolboxProxy

load_dotenv(override=False)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# DefaultAzureCredential logs every token acquisition at INFO, which buries agent activity.
logging.getLogger("azure.identity").setLevel(logging.WARNING)


class HarnessHost(ActivityAgentServerHost, InvocationAgentServerHost, ResponsesAgentServerHost):
    """Serves activity (Microsoft 365 Copilot, Teams), invocations (playground, CLI), and responses."""


app = HarnessHost()


@dataclass
class _ChatSession:
    session_id: str
    session: Any
    lock: asyncio.Lock


_client: CopilotClient | None = None
_client_lock = asyncio.Lock()
_sessions: dict[str, _ChatSession] = {}
_sessions_lock = asyncio.Lock()
_DEFAULT_SESSION_ID = os.environ.get("FOUNDRY_AGENT_SESSION_ID") or str(uuid.uuid4())
_skills_dir = str(pathlib.Path(__file__).parent / "skills")
_BYOK_PROVIDER_NAME = "foundry"
_WELCOME = (
    "Hi! I build Rayfin apps and deploy them to Microsoft Fabric. Describe the app you "
    "want, for example: \"Build a static customer support dashboard and deploy it to Fabric.\" "
    "I'll show my progress while I work.")
# The bundled runtime's default preamble introduces itself as the "GitHub Copilot CLI";
# replace only that section and keep the rest of the harness prompt intact.
_SYSTEM_MESSAGE = {
    "mode": "customize",
    "sections": {
        "preamble": {
            "action": "replace",
            "content": (
                "You are rayfin-hosted-agent, an AI agent hosted on Microsoft Foundry "
                "and built on the Microsoft Copilot harness (Microsoft Copilot SDK). "
                "You help users build Rayfin apps and manage Microsoft Fabric. Your shell "
                "has the Rayfin CLI (`rayfin`), the Fabric CLI (`fab`), the fabric-cicd "
                "Python library (`import fabric_cicd`), the Azure CLI (`az`), Node.js, "
                "Python, and git. Reason "
                "step by step and use your tools to run shell commands, read and write "
                "files, fetch web content, and apply skills."
                + (
                    f" The default Fabric workspace ID for deployments is "
                    f"{os.environ['FABRIC_WORKSPACE_ID']} (also in $FABRIC_WORKSPACE_ID)."
                    if os.environ.get("FABRIC_WORKSPACE_ID") else ""
                )
                + (
                    " Tools whose names start with `workiq___` use Work IQ to read the "
                    "user's Microsoft 365 work data (mail, meetings, files, chats, people) "
                    "as the signed-in user. Use them when a request depends on the user's "
                    "work context, for example to gather requirements or real data for an app."
                    if os.environ.get("TOOLBOX_NAME") or os.environ.get("TOOLBOX_ENDPOINT") else ""
                )
            ),
        },
    },
}


def _byok_provider() -> tuple[NamedProviderConfig | None, str | None]:
    """Return (provider, model) for BYOK mode, or (None, None) for Copilot mode.

    Targets the Foundry account's OpenAI v1 route (https://<resource>.services.ai.azure.com),
    derived from FOUNDRY_PROJECT_ENDPOINT. The project-level route rejects the
    prompt_cache_breakpoint fields the Copilot runtime sends for gpt-6.x models.
    """
    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "")
    model = os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME", "")
    if not endpoint or not model:
        return None, None
    parsed = urlparse(endpoint)
    account_endpoint = f"{parsed.scheme}://{parsed.netloc}"

    from azure.identity import DefaultAzureCredential
    credential = DefaultAzureCredential()

    # Resolve the token per model request so long-lived sessions survive token expiry.
    async def _get_token(_args) -> str:
        token = await asyncio.to_thread(
            credential.get_token, "https://ai.azure.com/.default")
        return token.token

    provider = NamedProviderConfig(
        name=_BYOK_PROVIDER_NAME,
        type="azure",
        base_url=account_endpoint,
        wire_api="responses",
        bearer_token_provider=_get_token,
    )
    return provider, model


def _workspace_root(subdir: str = "") -> str:
    """Session workspace: the persistent $HOME when hosted, a local folder otherwise."""
    if os.environ.get("FOUNDRY_HOSTING_ENVIRONMENT"):
        root = pathlib.Path.home()
    else:
        root = pathlib.Path(__file__).parent / ".workspace"
    if subdir:
        root = root / subdir
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def _conversation_session_id(conversation_id: str) -> str:
    """Stable Copilot session ID for a Microsoft 365 Copilot or Teams conversation."""
    return "chat-" + hashlib.sha256(conversation_id.encode()).hexdigest()[:32]


async def _get_client() -> CopilotClient:
    global _client
    async with _client_lock:
        if _client is None:
            if _byok_provider()[0]:
                client = CopilotClient(mode="coding-agent")
            elif token := os.environ.get("GITHUB_TOKEN"):
                client = CopilotClient(mode="coding-agent", github={"token": token})
            else:
                raise RuntimeError(
                    "Set FOUNDRY_PROJECT_ENDPOINT + AZURE_AI_MODEL_DEPLOYMENT_NAME "
                    "(BYOK Foundry model) or GITHUB_TOKEN (Copilot model)")
            await client.start()
            _client = client
        return _client


def _toolbox_endpoint() -> str:
    """Toolbox MCP endpoint from TOOLBOX_ENDPOINT, or the default version of TOOLBOX_NAME."""
    if endpoint := os.environ.get("TOOLBOX_ENDPOINT", "").strip():
        return endpoint if "api-version=" in endpoint else endpoint + (
            "&" if "?" in endpoint else "?") + "api-version=v1"
    name = os.environ.get("TOOLBOX_NAME", "").strip()
    project = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "").strip().rstrip("/")
    return f"{project}/toolboxes/{name}/mcp?api-version=v1" if name and project else ""


_toolbox_proxy: ToolboxProxy | None = None
_toolbox_proxy_lock = asyncio.Lock()


async def _get_toolbox_proxy() -> ToolboxProxy | None:
    global _toolbox_proxy
    endpoint = _toolbox_endpoint()
    if not endpoint:
        return None
    async with _toolbox_proxy_lock:
        if _toolbox_proxy is None:
            proxy = ToolboxProxy(endpoint)
            await proxy.start()
            _toolbox_proxy = proxy
        return _toolbox_proxy


def _toolbox_tools() -> list[str]:
    """Toolbox tools the agent may call (TOOLBOX_TOOLS, comma-separated; default all)."""
    tools = [t.strip() for t in os.environ.get("TOOLBOX_TOOLS", "*").split(",") if t.strip()]
    return tools or ["*"]


def _current_call_id() -> str | None:
    """The inbound request's x-agent-foundry-call-id; the toolbox resolves the user from it."""
    try:
        return get_request_context().call_id
    except Exception:
        return None


async def _get_session(session_id: str, working_dir: str, call_id: str | None = None) -> _ChatSession:
    """Resume a persisted Copilot session or create a new one, once per session ID."""
    if chat := _sessions.get(session_id):
        return chat
    async with _sessions_lock:
        if chat := _sessions.get(session_id):
            return chat
        client = await _get_client()
        provider, model = _byok_provider()
        common = dict(
            permissions={"on_request": PermissionHandler.approve_all},
            events={"streaming": True},
            skills={"directories": [_skills_dir]},
            system_message=_SYSTEM_MESSAGE,
            working_directory=working_dir,
            model=model,
        )
        if proxy := await _get_toolbox_proxy():
            # The session lists the toolbox's tools on start, so set the call ID first.
            proxy.set_call_id(session_id, call_id)
            common["mcp"] = {"servers": {"toolbox": {
                "type": "http", "url": proxy.url_for(session_id), "tools": _toolbox_tools(),
            }}}
        if provider:
            # Route all inference to the Foundry provider instead of the Copilot API.
            common["github"] = {"capi": {"enabled": False}}
            common["inference"] = {
                "providers": [provider],
                "default_provider": _BYOK_PROVIDER_NAME,
            }
        try:
            session = await client.resume_session(session_id, **common)
            logger.info("Resumed session: %s", session_id)
        except Exception:
            session = await client.create_session(session_id=session_id, **common)
            logger.info("Created session: %s", session_id)

        event_logger = SessionEventLogger(session_id)
        if event_logger.enabled:
            session.on(event_logger)
        chat = _sessions[session_id] = _ChatSession(session_id, session, asyncio.Lock())
        return chat


async def _default_session(call_id: str | None = None) -> _ChatSession:
    """The container's session, used by the invocations and responses protocols."""
    if not os.environ.get("FOUNDRY_AGENT_SESSION_ID") and _DEFAULT_SESSION_ID not in _sessions:
        logger.warning("FOUNDRY_AGENT_SESSION_ID not set, using: %s", _DEFAULT_SESSION_ID)
    return await _get_session(_DEFAULT_SESSION_ID, _workspace_root(), call_id)


async def _copilot_turn(chat: _ChatSession, input_text: str, call_id: str | None = None):
    """Send one message to a Copilot session and yield its events until idle.

    Turns on a session are serialized so concurrent requests don't interleave
    events on it. ``call_id`` is the turn's inbound request call ID; toolbox calls
    made during the turn carry it so user-identity tools run as the caller.
    """
    async with chat.lock:
        if _toolbox_proxy is not None:
            _toolbox_proxy.set_call_id(chat.session_id, call_id)
        queue: asyncio.Queue = asyncio.Queue()

        def on_event(event):
            if event.type == SessionEventType.SESSION_IDLE:
                queue.put_nowait(None)
            elif event.type == SessionEventType.SESSION_ERROR:
                queue.put_nowait(RuntimeError(getattr(event.data, "message", "error")))
            else:
                queue.put_nowait(event)

        unsubscribe = chat.session.on(on_event)
        try:
            await chat.session.send(input_text)
            while True:
                item = await queue.get()
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            unsubscribe()


async def _stream_response(invocation_id: str, input_text: str, call_id: str | None):
    """Invocations protocol: forward raw Copilot SDK session events as SSE."""
    try:
        chat = await _default_session(call_id)
        async for event in _copilot_turn(chat, input_text, call_id):
            yield f"data: {json.dumps(event.to_dict())}\n\n".encode()
    except Exception as exc:
        yield f"data: {json.dumps({'type': 'error', 'message': str(exc)})}\n\n".encode()
    yield f"event: done\ndata: {json.dumps({'invocation_id': invocation_id, 'session_id': _DEFAULT_SESSION_ID})}\n\n".encode()


async def _response_stream(request: CreateResponse, context: ResponseContext, input_text: str,
                           call_id: str | None):
    """Responses protocol: stream progress as a reasoning summary, then the answer."""
    async def turn():
        chat = await _default_session(call_id)
        async for event in _copilot_turn(chat, input_text, call_id):
            yield event

    stream = ResponseEventStream(response_id=context.response_id, request=request)
    async for event in response_events(stream, turn()):
        yield event


def _extract_input(body: bytes) -> str:
    """Accept {"input": "..."}, a JSON string, or a plain-text prompt."""
    text = body.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(data, dict):
        value = data.get("input")
        return value.strip() if isinstance(value, str) else ""
    if isinstance(data, str):
        return data.strip()
    return text


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    input_text = _extract_input(await request.body())
    if not input_text:
        return JSONResponse(
            status_code=400,
            content={
                "error": "invalid_request",
                "message": (
                    'Send a plain-text prompt or a JSON object with a non-empty "input" string, '
                    'e.g. {"input": "What can you help me with?"}'
                ),
            },
        )
    return StreamingResponse(
        _stream_response(request.state.invocation_id, input_text, _current_call_id()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.response_handler
async def handle_response(
    request: CreateResponse,
    context: ResponseContext,
    _cancellation_signal: asyncio.Event,
):
    # The Copilot session keeps its own history, so only the new input is sent.
    input_text = (await context.get_input_text() or "").strip() or "Hello!"
    return _response_stream(request, context, input_text, _current_call_id())


# ── Activity protocol (Microsoft 365 Copilot, Teams) ──────────────────────────
# Each conversation gets its own Copilot session and working folder. Progress is
# streamed as informative updates; see m365_progress.py.


@app.agent_app.activity("message")
async def on_activity_message(context, _state):
    activity = context.activity
    try:
        text = (activity.remove_recipient_mention() or "").strip()
    except Exception:
        text = (activity.text or "").strip()
    if not text:
        return

    conversation_id = getattr(activity.conversation, "id", None) or "unknown"
    session_id = _conversation_session_id(conversation_id)
    call_id = _current_call_id()
    chat = await _get_session(session_id, _workspace_root(f"chats/{session_id[5:21]}"), call_id)
    if chat.lock.locked():
        await context.send_activity(
            "I'm still working on your previous request. I'll reply here when it's done.")
        return

    logger.info("Activity turn started: session=%s channel=%s", session_id, activity.channel_id)
    tracker = await stream_turn(context.streaming_response, _copilot_turn(chat, text, call_id))
    logger.info("Activity turn finished: session=%s steps=%d error=%s",
                session_id, len(tracker.steps), tracker.error)


@app.agent_app.activity("conversationUpdate")
async def on_activity_conversation_update(context, _state):
    for member in context.activity.members_added or []:
        if member.id != context.activity.recipient.id:
            await context.send_activity(_WELCOME)


@app.agent_app.error
async def on_activity_error(context, error):
    logger.error("Activity turn failed: %s", error, exc_info=error)
    try:
        await context.send_activity("Sorry, something went wrong. Please try again.")
    except Exception:
        logger.debug("Could not send the error message", exc_info=True)


if __name__ == "__main__":
    has_token = bool(os.environ.get("GITHUB_TOKEN"))
    has_byok = bool(
        os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
        and os.environ.get("AZURE_AI_MODEL_DEPLOYMENT_NAME")
    )
    if not has_token and not has_byok:
        sys.exit(
            "Error: Set FOUNDRY_PROJECT_ENDPOINT + AZURE_AI_MODEL_DEPLOYMENT_NAME "
            "(BYOK Foundry model) or GITHUB_TOKEN (Copilot model)")
    app.run()
