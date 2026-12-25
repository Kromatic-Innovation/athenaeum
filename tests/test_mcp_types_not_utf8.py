# SPDX-License-Identifier: Apache-2.0
"""A ``types.md`` that is not UTF-8 must not take every tool away (athenaeum#4047)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.cli import main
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


_NAMED = "wiki/_schema/types.md is not UTF-8 text"


def _broken(tmp_path: Path) -> Path:
    (tmp_path / "wiki" / "_schema").mkdir(parents=True)
    (tmp_path / "wiki" / "_schema" / "types.md").write_bytes(b"| Type |\n|---|\n| caf\xe9 |\n")
    (tmp_path / "wiki" / "a1-zebra.md").write_text(
        "---\nuid: a1\ntype: person\nname: Zebra\n---\n\nZebra notes.\n"
    )
    (tmp_path / "raw").mkdir()
    return tmp_path


@pytest.mark.parametrize("query", ["zebra", "nothingmatchesthis"])
def test_a_typed_recall_names_the_file_with_and_without_hits(tmp_path: Path, query: str) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    root = _broken(tmp_path)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(root), root)
        server = create_server(store)

        async def call() -> Any:
            tool = await server.get_tool("recall")
            return tool.fn(query=query, type="person")

        found = asyncio.run(call())

    assert _NAMED in found
    assert ("Zebra" in found) is (query == "zebra")


def test_enumerate_entities_names_the_file(tmp_path: Path) -> None:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    root = _broken(tmp_path)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(root), root)
        server = create_server(store)

        async def call() -> Any:
            return (await server.get_tool("enumerate_entities")).fn(entity_type="person")

        found = asyncio.run(call())

    assert _NAMED in found["error"]


@pytest.mark.parametrize(
    ("argv", "code"),
    [(["recall", "zebra", "--type", "person"], 0), (["enumerate", "--type", "person"], 1)],
    ids=["recall", "enumerate"],
)
def test_the_command_line_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str], code: int
) -> None:
    root = _broken(tmp_path / "knowledge")

    found = main([*argv, "--path", str(root), "--cache-dir", str(tmp_path / "cache")])

    printed = capsys.readouterr()
    assert _NAMED in printed.err
    assert found == code
