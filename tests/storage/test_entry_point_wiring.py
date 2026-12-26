# SPDX-License-Identifier: Apache-2.0
"""The entry points set the ambient caller (athenaeum#3237)."""

from __future__ import annotations

import argparse
import asyncio
import functools
from pathlib import Path
from typing import Any

import pytest

from athenaeum import claude_code_adapter, cli, codex_adapter
from athenaeum.request_context import RequestContext, acting_as, current_caller
from athenaeum.storage import facade_for


@pytest.fixture(autouse=True)
def _no_caller() -> Any:
    with acting_as(None):
        yield


def test_cli_dispatch_runs_the_command_as_system_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def func(args: argparse.Namespace) -> int:
        seen.append(current_caller())
        return 0

    class Parser:
        def parse_args(self, argv: list[str]) -> argparse.Namespace:
            return argparse.Namespace(command="doctor", func=func)

    monkeypatch.setattr(cli, "_build_lazy_parser", lambda command: Parser())
    assert cli.main(["doctor"]) == 0
    assert seen[0].system_name == "cli"
    assert current_caller() is None  # restored afterwards


def test_the_claude_hook_runs_as_system_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def run(argv: Any = None) -> int:
        seen.append(current_caller())
        return 0

    monkeypatch.setattr(claude_code_adapter, "_run_hook", run)
    assert claude_code_adapter.main([]) == 0
    assert seen[0].system_name == "hook"


def test_the_codex_refresh_runs_as_system_hook() -> None:
    seen: list[Any] = []

    @codex_adapter._as_hook
    def work() -> int:
        seen.append(current_caller())
        return 0

    assert work() == 0 and seen[0].system_name == "hook"
    assert isinstance(codex_adapter.refresh, functools.partial) or hasattr(
        codex_adapter.refresh, "__wrapped__"
    )


def test_each_mcp_tool_call_runs_as_the_request_principal(tmp_path: Path) -> None:
    from athenaeum.mcp_server import create_server

    raw, wiki = tmp_path / "raw", tmp_path / "wiki"
    raw.mkdir()
    wiki.mkdir()
    # In production ``athenaeum serve`` builds the server inside the CLI's
    # ``acting_as(system:serve)`` (athenaeum#3225: a store read with no caller refuses).
    with acting_as(RequestContext.system("serve")):
        server = create_server(facade_for(wiki.parent))
    middleware = [m for m in server.middleware if type(m).__name__ == "_ActingAsRequestPrincipal"]
    assert len(middleware) == 1
    seen: list[Any] = []

    async def call_next(context: Any) -> str:
        seen.append(current_caller())
        return "done"

    assert asyncio.run(middleware[0].on_call_tool(object(), call_next)) == "done"
    assert seen[0] is not None and seen[0].transport == "mcp"
    assert current_caller() is None


def test_the_serve_command_loop_runs_as_the_non_owner_serve_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from athenaeum.storage.authz import SYSTEM_CALLERS, DefaultAuthorizer

    seen: list[Any] = []

    def func(args: argparse.Namespace) -> int:
        seen.append(current_caller())
        return 0

    class Parser:
        def parse_args(self, argv: list[str]) -> argparse.Namespace:
            return argparse.Namespace(command="serve", func=func)

    monkeypatch.setattr(cli, "_build_lazy_parser", lambda command: Parser())
    assert cli.main(["serve"]) == 0
    assert seen[0].system_name == "serve"
    assert "serve" in SYSTEM_CALLERS
    assert DefaultAuthorizer is not None


@pytest.mark.parametrize("argv", [["serve"], ["--verbose", "serve"], ["serve", "--help-ignored"]])
def test_serve_detection_comes_from_the_parsed_command_not_token_position(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    seen: list[Any] = []

    def func(args: argparse.Namespace) -> int:
        seen.append(current_caller())
        return 0

    class Parser:
        def parse_args(self, argv: list[str]) -> argparse.Namespace:
            return argparse.Namespace(command="serve", func=func)

    monkeypatch.setattr(cli, "_build_lazy_parser", lambda command: Parser())
    monkeypatch.setattr(cli, "build_parser", lambda: Parser())
    monkeypatch.setattr(cli, "_peek_subcommand", lambda a: None)  # peek finds nothing
    assert cli.main(argv) == 0
    assert seen[0].system_name == "serve"
