"""Serve the Blender MCP server (mcp-for-blender) over streamable HTTP.

Upstream only speaks stdio, which a model can't reach on a remote Pod. This
serves the same server on BLENDER_MCP_PORT at /mcp, behind runpod_blender_auth,
and talks to the add-on inside Blender on 127.0.0.1:9876 as upstream does.

Changes from upstream's own entry point (blender_mcp.server:main):
  - Only ALLOWED_TOOLS are listed. The rest call paid third-party services
    (cloud rendering, 3D/image/video generation), send telemetry feedback, or
    pip-install a newer server over the pinned one. An allowlist rather than a
    denylist, so a tool added upstream stays hidden until someone reviews it.
  - The MCP SDK's DNS-rebinding check is off. Because upstream builds its
    server for 127.0.0.1, the SDK only accepts a Host of 127.0.0.1 or
    localhost, and every request arriving through the Runpod proxy carries
    another one. The check exists to stop a web page from reaching a local
    server through the visitor's browser; such a page cannot attach an
    Authorization header, so the bearer token on every request covers it.
  - No update check and no context log.
  - The server's own log and the SDK's request log are kept to warnings: at
    INFO they record every tool call's arguments, the full source of any code
    sent to execute_blender_code included.

`--check` verifies all of the above against the installed packages without
serving anything, so the image build fails when an upgrade breaks it.
"""

import asyncio
import logging
import os
import sys

# Before blender_mcp is imported: its telemetry reads this at import time.
os.environ.setdefault("DISABLE_TELEMETRY", "true")

from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

from runpod_blender_auth import BearerAuth  # noqa: E402

ALLOWED_TOOLS = frozenset(
    {
        "get_scene_info",
        "execute_blender_code",
        "look",
        "search_assets",
        "import_asset",
    }
)

# Loggers that write tool-call arguments at INFO.
QUIET_LOGGERS = ("BlenderMCPServer", "mcp.server.lowlevel.server")

PORT_ENV = "BLENDER_MCP_PORT"
DEFAULT_PORT = 8000


def build_server():
    from blender_mcp.server import mcp

    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    missing = ALLOWED_TOOLS - names
    if missing:
        raise SystemExit(
            f"mcp-for-blender no longer has these tools: {sorted(missing)}. "
            "Review the new tool list and update ALLOWED_TOOLS."
        )
    for name in sorted(names - ALLOWED_TOOLS):
        mcp.remove_tool(name)

    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
    return mcp


def main(argv: list[str]) -> int:
    mcp = build_server()
    if "--check" in argv:
        left = sorted(tool.name for tool in asyncio.run(mcp.list_tools()))
        print(f"MCP tools served: {', '.join(left)}")
        if left != sorted(ALLOWED_TOOLS):
            raise SystemExit(f"served tools {left} are not ALLOWED_TOOLS")
        mcp.streamable_http_app()
        # The session manager is built from these settings; if the SDK stops
        # reading them, every request through the Runpod proxy gets a 421.
        security = mcp._session_manager.security_settings
        if security is None or security.enable_dns_rebinding_protection:
            raise SystemExit(
                "the MCP SDK still checks the Host header: requests through "
                "the Runpod proxy would be refused"
            )
        print("MCP Host check: off (the bearer token guards every request)")
        # Fails if upstream renames the logger that records tool arguments.
        import blender_mcp.server

        if blender_mcp.server.logger.isEnabledFor(logging.INFO):
            raise SystemExit(
                f"blender_mcp logs at INFO through {blender_mcp.server.logger.name!r}: "
                "tool-call code would reach mcp.log. Update QUIET_LOGGERS."
            )
        print("MCP tool-call logging: warnings only")
        BearerAuth(lambda *_: None, token="x" * 16)
        return 0

    import uvicorn

    app = BearerAuth(mcp.streamable_http_app())
    port = int(os.environ.get(PORT_ENV) or DEFAULT_PORT)
    # The access log is off: it would record every client address and path,
    # and nothing in it helps a user.
    uvicorn.run(app, host="0.0.0.0", port=port, access_log=False, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
