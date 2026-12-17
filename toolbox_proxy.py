"""Local MCP proxy between the Copilot runtime and the Foundry toolbox.

The Copilot SDK only takes static headers for HTTP MCP servers, but the toolbox
needs two per-request values:
- a fresh Microsoft Entra token for https://ai.azure.com (the agent's identity), and
- the inbound request's ``x-agent-foundry-call-id``, which the toolbox uses to
  resolve the end user. User-identity tools such as Work IQ run as that user;
  without a call ID they'd run as the agent, which Work IQ rejects.

Each Copilot session gets its own proxy URL on 127.0.0.1, and the proxy adds the
call ID of that session's current turn to every request it forwards.
"""

import asyncio
import json
import logging
import secrets

import aiohttp
from aiohttp import web

from azure.identity import DefaultAzureCredential

logger = logging.getLogger("agent.toolbox")

_SCOPE = "https://ai.azure.com/.default"
_FEATURES = "Toolboxes=V1Preview"
_FORWARD_REQUEST_HEADERS = ("content-type", "accept", "mcp-session-id", "mcp-protocol-version",
                            "last-event-id")
_FORWARD_RESPONSE_HEADERS = ("content-type", "mcp-session-id", "mcp-protocol-version",
                             "cache-control")


def _describe(body: bytes) -> str:
    """MCP method (and tool name) of a JSON-RPC request, for logging."""
    try:
        message = json.loads(body)
    except ValueError:
        return "?"
    messages = message if isinstance(message, list) else [message]
    parts = []
    for item in messages:
        if isinstance(item, dict):
            name = (item.get("params") or {}).get("name") if isinstance(item.get("params"), dict) else None
            parts.append(f"{item.get('method', 'response')}{f' {name}' if name else ''}")
    return ", ".join(parts) or "?"


class ToolboxProxy:
    def __init__(self, upstream: str):
        self.upstream = upstream
        self._credential = DefaultAzureCredential()
        self._secret = secrets.token_urlsafe(16)
        self._call_ids: dict[str, str | None] = {}
        self._runner: web.AppRunner | None = None
        self._client: aiohttp.ClientSession | None = None
        self._port = 0

    async def start(self) -> None:
        app = web.Application(client_max_size=32 * 1024 * 1024)
        app.router.add_route("*", f"/{self._secret}/mcp/{{session_id}}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self._port = site._server.sockets[0].getsockname()[1]
        self._client = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30))
        logger.info("Toolbox proxy listening on 127.0.0.1:%d for %s", self._port, self.upstream)

    def url_for(self, session_id: str) -> str:
        return f"http://127.0.0.1:{self._port}/{self._secret}/mcp/{session_id}"

    def set_call_id(self, session_id: str, call_id: str | None) -> None:
        """Use this call ID for the session's toolbox requests until the next turn."""
        self._call_ids[session_id] = call_id

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        session_id = request.match_info["session_id"]
        body = await request.read()
        headers = {k: v for k, v in request.headers.items() if k.lower() in _FORWARD_REQUEST_HEADERS}
        token = await asyncio.to_thread(self._credential.get_token, _SCOPE)
        headers["Authorization"] = f"Bearer {token.token}"
        headers["Foundry-Features"] = _FEATURES
        call_id = self._call_ids.get(session_id)
        if call_id:
            headers["x-agent-foundry-call-id"] = call_id
        what = _describe(body) if body else request.method

        assert self._client is not None
        try:
            upstream = await self._client.request(request.method, self.upstream, data=body or None,
                                                  headers=headers)
        except aiohttp.ClientError as exc:
            logger.warning("Toolbox %s failed: %s", what, type(exc).__name__)
            return web.Response(status=502, text="Toolbox unreachable")

        async with upstream:
            ok = upstream.status < 400 or what == "server/discover"  # optional method the toolbox lacks
            (logger.info if ok else logger.warning)(
                "Toolbox %s -> %d (user call id: %s)", what, upstream.status, "yes" if call_id else "no")
            response = web.StreamResponse(status=upstream.status)
            for name in _FORWARD_RESPONSE_HEADERS:
                if name in upstream.headers:
                    response.headers[name] = upstream.headers[name]
            await response.prepare(request)
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
            return response
