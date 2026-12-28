# SPDX-License-Identifier: Apache-2.0
"""A nested command never resets an option its parent command read (athenaeum#4046).

``argparse`` writes a sub-parser's defaults over what the parent already parsed, so
``entity --path X rename`` acted on the default knowledge root.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from pathlib import Path

from athenaeum import cli
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT

RENAME = ["rename", "--uid", "aaaa0001", "--name", "New"]


def test_path_before_the_nested_command_is_kept() -> None:
    args = cli.build_parser().parse_args(["entity", "--path", "/x/root", *RENAME])
    assert args.path == Path("/x/root")


def test_path_after_the_nested_command_is_read() -> None:
    args = cli.build_parser().parse_args(["entity", *RENAME, "--path", "/x/root"])
    assert args.path == Path("/x/root")


def test_without_path_the_default_root_is_used() -> None:
    args = cli.build_parser().parse_args(["entity", *RENAME])
    assert args.path == DEFAULT_KNOWLEDGE_ROOT


def _children(parser: argparse.ArgumentParser) -> Iterator[tuple[str, argparse.ArgumentParser]]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            yield from action.choices.items()


def _walk(
    parser: argparse.ArgumentParser, name: str, inherited: set[str]
) -> Iterator[tuple[str, list[str]]]:
    """``(command, options it would reset)`` for every command in the tree."""
    options = [a for a in parser._actions if not isinstance(a, argparse._SubParsersAction)]
    reset = [
        a.dest
        for a in options
        if a.dest in inherited and not a.required and a.default is not argparse.SUPPRESS
    ]
    yield name, reset
    below = inherited | {a.dest for a in options if a.dest != "help"}
    for child_name, child in _children(parser):
        yield from _walk(child, f"{name} {child_name}", below)


def test_no_nested_command_resets_a_parents_option() -> None:
    seen = dict(_walk(cli.build_parser(), "athenaeum", set()))
    assert {"athenaeum entity rename", "athenaeum push-metrics liveness"} <= set(seen)
    assert {name: reset for name, reset in seen.items() if reset} == {}
