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


def _root_store(raw: Path, wiki: Path) -> Any:
    """The store of the knowledge root holding *raw* (``<root>/raw``) and *wiki*
    (``<root>/wiki``), as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki" and raw == wiki.parent / "raw", (raw, wiki)
    return facade_for(wiki.parent)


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
        _root_store(knowledge / "raw", knowledge / "wiki"),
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
