# SPDX-License-Identifier: Apache-2.0
"""An unknown ``Mcp-Session-Id`` on ``athenaeum serve --transport http`` is a 404.

The MCP streamable HTTP transport says a server that no longer holds a session answers
requests that carry its id with ``404 Not Found``, and that the client then starts a new
session with a fresh ``initialize``. A restart of ``athenaeum serve`` drops every session
(they live in process memory), so this status is what a connected client sees afterwards.
The remote guide tells clients to re-initialize on it; this test pins the status the
guide relies on, against the real ASGI app, with a positive control (a live session id is
accepted) so a 404 cannot come from a malformed request.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from athenaeum._cmd_serve import http_host_origin_kwargs
from athenaeum.mcp_server import create_server
from athenaeum.storage import facade_for

MCP_PATH = "/mcp"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}
LIST_BODY = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


def _exercise(tmp_path: Path) -> dict[str, Any]:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    (knowledge / "raw").mkdir()
    server = create_server(
        facade_for(knowledge),
        cache_dir=tmp_path / "cache",
    )
    app = server.http_app(path=MCP_PATH, **http_host_origin_kwargs(authenticated=False))

    async def _run() -> dict[str, Any]:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
                base_url="http://127.0.0.1:8765",
            ) as client:
                init = await client.post(MCP_PATH, json=INIT_BODY, headers=HEADERS)
                session_id = init.headers["mcp-session-id"]
                live = await client.post(
                    MCP_PATH, json=LIST_BODY, headers={**HEADERS, "Mcp-Session-Id": session_id}
                )
                unknown = await client.post(
                    MCP_PATH, json=LIST_BODY, headers={**HEADERS, "Mcp-Session-Id": "bogus-id"}
                )
                return {"init": init, "live": live, "unknown": unknown}

    return asyncio.run(_run())


def test_unknown_session_id_is_404_with_a_session_not_found_error(tmp_path: Path) -> None:
    result = _exercise(tmp_path)
    # Positive control: the same request under a live session id is accepted.
    assert result["init"].status_code == 200
    assert result["live"].status_code == 200
    unknown = result["unknown"]
    assert unknown.status_code == 404
    error = json.loads(unknown.text)["error"]
    assert error["code"] == -32600
    assert error["message"] == "Session not found"


def test_an_idle_session_is_closed_by_default(tmp_path: Path) -> None:
    """athenaeum#4405: a session nobody uses is reclaimed, so callers cannot pile them up.

    ``fastmcp`` 4.0.x passed the SDK "no idle timeout", which turned this off
    (GHSA-84m7-p3x7-pcfv). The default (30 minutes) is read off the real app, then
    shortened so the test can watch a session go.
    """
    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    (tmp_path / "knowledge" / "raw").mkdir()
    server = create_server(facade_for(tmp_path / "knowledge"), cache_dir=tmp_path / "cache")
    app = server.http_app(path=MCP_PATH, **http_host_origin_kwargs(authenticated=False))

    async def _run() -> int:
        async with app.router.lifespan_context(app):
            manager = next(
                route.endpoint.session_manager
                for route in app.routes
                if getattr(route, "path", None) == MCP_PATH
            )
            assert manager.session_idle_timeout, "idle sessions are never closed"
            manager.session_idle_timeout = 0.2
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
                base_url="http://127.0.0.1:8765",
            ) as client:
                init = await client.post(MCP_PATH, json=INIT_BODY, headers=HEADERS)
                session_id = init.headers["mcp-session-id"]
                async with asyncio.timeout(10):
                    while session_id in manager._server_instances:
                        await asyncio.sleep(0.05)
                late = await client.post(
                    MCP_PATH, json=LIST_BODY, headers={**HEADERS, "Mcp-Session-Id": session_id}
                )
                return late.status_code

    assert asyncio.run(_run()) == 404
