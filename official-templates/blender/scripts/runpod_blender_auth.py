"""Require BLENDER_MCP_TOKEN on every request to the Blender MCP endpoint.

The MCP server has no authentication of its own, and one of its tools runs any
Python inside Blender as root, so every request needs
`Authorization: Bearer <BLENDER_MCP_TOKEN>`. There is no way to run it open:
without a token of at least MIN_TOKEN_LENGTH characters this refuses to load,
and start.sh does not start the server.

/health is answered here, without the token and without reaching the server:
200 once the add-on inside Blender accepts connections on BLENDER_HOST and
BLENDER_PORT (the ones the MCP server uses), 503 while Blender is starting or
restarting, so a probe does not take the wrapper alone for a working endpoint.

Standard library only, so the unit tests load it without the MCP SDK.
"""

import asyncio
import hashlib
import hmac
import json
import os

TOKEN_ENV = "BLENDER_MCP_TOKEN"
# A short token on an endpoint that runs code as root can be guessed.
MIN_TOKEN_LENGTH = 16
HEALTH_PATH = "/health"
# Same variables and defaults as blender_mcp.server.
ADDON_HOST_ENV, DEFAULT_ADDON_HOST = "BLENDER_HOST", "localhost"
ADDON_PORT_ENV, DEFAULT_ADDON_PORT = "BLENDER_PORT", 9876
ADDON_CONNECT_TIMEOUT = 2.0

_UNAUTHORIZED = json.dumps({"error": "Unauthorized"}).encode()
_HEALTHY = json.dumps({"status": "ok"}).encode()
_STARTING = json.dumps({"status": "starting", "detail": "Blender is not answering yet"}).encode()


def _addon_address() -> tuple[str, int]:
    host = os.environ.get(ADDON_HOST_ENV) or DEFAULT_ADDON_HOST
    port = int(os.environ.get(ADDON_PORT_ENV) or DEFAULT_ADDON_PORT)
    return host, port


async def _accepts_connections(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), ADDON_CONNECT_TIMEOUT
        )
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


async def _send_json(send, status: int, body: bytes, extra_headers=()) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                *extra_headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BearerAuth:
    def __init__(self, app, token: str | None = None, addon_address=None):
        self.app = app
        self.addon_address = addon_address or _addon_address()
        token = (os.environ.get(TOKEN_ENV, "") if token is None else token).strip()
        if len(token) < MIN_TOKEN_LENGTH:
            raise RuntimeError(
                f"{TOKEN_ENV} is not set or shorter than {MIN_TOKEN_LENGTH} "
                "characters: refusing to serve the Blender MCP endpoint."
            )
        self._token_digest = _digest(token)

    def _authorized(self, scope) -> bool:
        for name, value in scope.get("headers") or ():
            if name.lower() != b"authorization":
                continue
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() != "bearer":
                return False
            # Digests have a fixed length, so the comparison time says nothing
            # about the token's length either.
            return hmac.compare_digest(_digest(token.strip()), self._token_digest)
        return False

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        root_path = scope.get("root_path", "")
        path = scope["path"]
        if root_path and path.startswith(root_path):
            path = path[len(root_path):]

        if kind == "http" and path == HEALTH_PATH:
            if await _accepts_connections(*self.addon_address):
                return await _send_json(send, 200, _HEALTHY)
            return await _send_json(send, 503, _STARTING)

        if self._authorized(scope):
            return await self.app(scope, receive, send)

        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        await _send_json(send, 401, _UNAUTHORIZED, [(b"www-authenticate", b"Bearer")])
