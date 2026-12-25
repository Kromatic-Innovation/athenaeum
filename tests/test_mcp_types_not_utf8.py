# SPDX-License-Identifier: Apache-2.0
"""A ``types.md`` that is not UTF-8 must not take every tool away (athenaeum#4047)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import RequestContext


def test_the_server_starts_and_entity_schema_names_the_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    (tmp_path / "wiki" / "_schema").mkdir(parents=True)
    (tmp_path / "wiki" / "_schema" / "types.md").write_bytes(b"| Type |\n|---|\n| caf\xe9 |\n")
    (tmp_path / "raw").mkdir()
    caplog.set_level(logging.WARNING)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
        server = create_server(store)

        async def call() -> Any:
            return (await server.get_tool("entity_schema")).fn()

        found = asyncio.run(call())

    assert "types.md is not UTF-8" in found.get("error", ""), found
    assert "classes" not in found
    assert "types.md is not UTF-8" in caplog.text
