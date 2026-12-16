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
import json
import logging
import os
import pathlib
import sys
import uuid
from urllib.parse import urlparse

from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from azure.ai.agentserver.responses import (
    CreateResponse,
    ResponseContext,
    ResponsesAgentServerHost,
    TextResponse,
)
from copilot import CopilotClient, NamedProviderConfig, PermissionHandler
from copilot.session_events import SessionEventType

from event_log import SessionEventLogger

load_dotenv(override=False)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# DefaultAzureCredential logs every token acquisition at INFO, which buries agent activity.
logging.getLogger("azure.identity").setLevel(logging.WARNING)


class HarnessHost(InvocationAgentServerHost, ResponsesAgentServerHost):
    """Serves both protocols: invocations (playground, CLI) and responses (Teams)."""


app = HarnessHost()

_client: CopilotClient | None = None
_session = None
_session_id: str | None = None
_skills_dir = str(pathlib.Path(__file__).parent / "skills")
_BYOK_PROVIDER_NAME = "foundry"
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


def _workspace_root() -> str:
    """Session workspace: the persistent $HOME when hosted, a local folder otherwise."""
    if os.environ.get("FOUNDRY_HOSTING_ENVIRONMENT"):
        root = pathlib.Path.home()
    else:
        root = pathlib.Path(__file__).parent / ".workspace"
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


async def _ensure_session():
    """Resume a persisted session or create a new one (lazy, runs once)."""
    global _client, _session, _session_id
    if _session is not None:
        return

    _session_id = os.environ.get("FOUNDRY_AGENT_SESSION_ID")
    if not _session_id:
        _session_id = str(uuid.uuid4())
        logger.warning("FOUNDRY_AGENT_SESSION_ID not set, using: %s", _session_id)

    github_token = os.environ.get("GITHUB_TOKEN")
    provider, model = _byok_provider()

    if provider:
        _client = CopilotClient(mode="coding-agent")
    elif github_token:
        _client = CopilotClient(mode="coding-agent", github={"token": github_token})
    else:
        raise RuntimeError(
            "Set FOUNDRY_PROJECT_ENDPOINT + AZURE_AI_MODEL_DEPLOYMENT_NAME "
            "(BYOK Foundry model) or GITHUB_TOKEN (Copilot model)")
    await _client.start()

    common = dict(
        permissions={"on_request": PermissionHandler.approve_all},
        events={"streaming": True},
        skills={"directories": [_skills_dir]},
        system_message=_SYSTEM_MESSAGE,
        working_directory=_workspace_root(),
        model=model,
    )
    if provider:
        # Route all inference to the Foundry provider instead of the Copilot API.
        common["github"] = {"capi": {"enabled": False}}
        common["inference"] = {
            "providers": [provider],
            "default_provider": _BYOK_PROVIDER_NAME,
        }

    try:
        _session = await _client.resume_session(_session_id, **common)
        logger.info("Resumed session: %s", _session_id)
    except Exception:
        _session = await _client.create_session(session_id=_session_id, **common)
        logger.info("Created session: %s", _session_id)

    event_logger = SessionEventLogger(_session_id)
    if event_logger.enabled:
        _session.on(event_logger)


_turn_lock = asyncio.Lock()


async def _copilot_turn(input_text: str):
    """Send one message to the Copilot session and yield its events until idle.

    Turns are serialized so concurrent requests (any protocol) don't interleave
    events on the shared session.
    """
    async with _turn_lock:
        await _ensure_session()
        queue: asyncio.Queue = asyncio.Queue()

        def on_event(event):
            if event.type == SessionEventType.SESSION_IDLE:
                queue.put_nowait(None)
            elif event.type == SessionEventType.SESSION_ERROR:
                queue.put_nowait(RuntimeError(getattr(event.data, "message", "error")))
            else:
                queue.put_nowait(event)

        unsubscribe = _session.on(on_event)
        try:
            await _session.send(input_text)
            while True:
                item = await queue.get()
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            unsubscribe()


async def _stream_response(invocation_id: str, input_text: str):
    """Invocations protocol: forward raw Copilot SDK session events as SSE."""
    try:
        async for event in _copilot_turn(input_text):
            yield f"data: {json.dumps(event.to_dict())}\n\n".encode()
    except Exception as exc:
        yield f"data: {json.dumps({'type': 'error', 'message': str(exc)})}\n\n".encode()
    yield f"event: done\ndata: {json.dumps({'invocation_id': invocation_id, 'session_id': _session_id})}\n\n".encode()


async def _response_text(input_text: str):
    """Responses protocol: stream the assistant's messages as text."""
    first = True
    async for event in _copilot_turn(input_text):
        if event.type == SessionEventType.ASSISTANT_MESSAGE:
            content = getattr(event.data, "content", None)
            if content:
                yield content if first else f"\n\n{content}"
                first = False
    if first:
        yield "(no response)"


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
        _stream_response(request.state.invocation_id, input_text),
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
    return TextResponse(context, request, text=_response_text(input_text))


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
