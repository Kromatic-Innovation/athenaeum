# SPDX-License-Identifier: Apache-2.0
"""What the tool prints carries no tracker references and no history
(athenaeum#3393).

A package user reads ``athenaeum <command> --help``, and an agent reads the
MCP tool list and the server instructions. Neither can resolve a tracker
reference, and a sentence about a former command name or a removed spelling
describes a past the reader never saw. This test walks every help string of
the real ``athenaeum.cli.build_parser()`` tree, and every tool description,
input-schema parameter description and the instructions text the MCP server
serves under both the local and the remote profile, and fails on any match
of :data:`FORBIDDEN`.

Code comments and docstrings that are not served keep their tracker
references; this test reads only what a user or agent is shown.
"""

from __future__ import annotations

import argparse
import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest


def _root_store(raw: Path, wiki: Path) -> Any:
    """The store of the knowledge root holding *raw* (``<root>/raw``) and *wiki*
    (``<root>/wiki``), as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki" and raw == wiki.parent / "raw", (raw, wiki)
    return facade_for(wiki.parent)


#: A tracker reference (``athenaeum#965``, ``hestia#12``, or a bare number after a hash sign) or
#: one of the history words the issue names.
FORBIDDEN = re.compile(
    r"\b[A-Za-z][\w.-]*#\d+|(?<![\w&/])#\d+\b|\bformer(?:ly)?\b|\bremoved\b",
    re.IGNORECASE,
)


#: Served copy also names no repository-relative document path (``docs/...``,
#: ``examples/...``): a package user has no checkout to resolve it against, so
#: the text names the document by URL instead. Allowlist: ``docs/measurements/``
#: is the real default output path of the measure commands, not a pointer to a
#: document; a bare ``*.md`` file name is not matched either, because the CLI
#: names runtime files (``_pending_questions.md``) that way.
REPO_PATH = re.compile(r"(?<![\w/])(?:docs/(?!measurements/)|examples/)[\w./-]+")

#: Served copy carries no internal acceptance-criteria label (``AC4``).
AC_LABEL = re.compile(r"\bAC\d+\b")

#: History written without the words in :data:`FORBIDDEN`. Deliberately narrow,
#: so that current behaviour stays sayable: "an answer naming a fingerprint the
#: item no longer has is refused" and "legacy one-shot quarantine entries"
#: describe what the command does now and are not matched, whereas "aliases ...
#: are no longer carried", "used to carry", "were renamed" and "legacy ...
#: aliases" tell the reader about a past they never saw.
HISTORY_PHRASE = re.compile(
    r"\bno longer (?:carried|accepted|supported|exists?|emitted|returned|available|takes?)\b"
    r"|\bused to (?:carry|be|have|accept|return|take|mean|emit)\b"
    r"|\bwere renamed\b|\bwas renamed\b|\bhas been renamed\b"
    r"|\blegacy\b[^.]{0,40}\balias(?:es)?\b"
    r"|\bpreviously (?:named|called|known|accepted|returned)\b",
    re.IGNORECASE,
)

SERVED_RULES = (FORBIDDEN, REPO_PATH, AC_LABEL, HISTORY_PHRASE)


def _cli_strings() -> Iterator[tuple[str, str]]:
    """``(where, text)`` for every help, description and epilog in the CLI."""
    from athenaeum.cli import build_parser

    def walk(parser: argparse.ArgumentParser, path: str) -> Iterator[tuple[str, str]]:
        for kind in ("description", "epilog"):
            text = getattr(parser, kind)
            if text:
                yield f"{path} ({kind})", text
        for action in parser._actions:
            if action.help and action.help is not argparse.SUPPRESS:
                yield f"{path} {'/'.join(action.option_strings) or action.dest}", str(action.help)
            if isinstance(action, argparse._SubParsersAction):
                for choice in action._choices_actions:
                    if choice.help:
                        yield f"{path} {choice.dest} (help)", choice.help
                for name, sub in action.choices.items():
                    yield from walk(sub, f"{path} {name}")

    yield from walk(build_parser(), "athenaeum")


def _descriptions(node: Any, where: str) -> Iterator[tuple[str, str]]:
    """Every ``description`` string anywhere inside a JSON schema."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "description" and isinstance(value, str):
                yield where, value
            else:
                yield from _descriptions(value, f"{where}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _descriptions(value, f"{where}[{index}]")


def _mcp_strings(tmp_path: Path, profile: str) -> Iterator[tuple[str, str]]:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server
    from athenaeum.remote_policy import build_remote_policy
    from athenaeum.request_context import RequestContext, acting_as

    root = tmp_path / profile
    (root / "raw").mkdir(parents=True)
    (root / "wiki").mkdir()
    kwargs: dict[str, Any] = {}
    if profile == "remote":
        kwargs["remote_policy"] = build_remote_policy(profile="remote")
    with acting_as(RequestContext.system("cli")):
        server = create_server(
            _root_store(root / "raw", root / "wiki"),
            cache_dir=root / "cache",
            **kwargs,
        )
        tools = asyncio.run(server.list_tools())
    assert tools, "no tools served"
    yield f"{profile} instructions", server.instructions or ""
    for tool in tools:
        yield f"{profile} {tool.name} (description)", tool.description or ""
        yield from _descriptions(tool.parameters or {}, f"{profile} {tool.name}.inputSchema")


def _offending(strings: Iterator[tuple[str, str]]) -> list[str]:
    # Docstrings wrap lines mid-phrase; collapse whitespace before matching.
    return [
        f"{where}: {rule.findall(flat)}"
        for where, text in strings
        for flat in [" ".join(text.split())]
        for rule in SERVED_RULES
        if rule.search(flat)
    ]


def test_cli_help_has_no_tracker_reference_or_history() -> None:
    strings = list(_cli_strings())
    assert len(strings) > 500, f"walk found only {len(strings)} help strings -- walk broken?"
    assert _offending(iter(strings)) == []


@pytest.mark.parametrize("profile", ["local", "remote"])
def test_served_mcp_copy_has_no_tracker_reference_or_history(
    tmp_path: Path, profile: str
) -> None:
    strings = list(_mcp_strings(tmp_path, profile))
    assert any(where.endswith("(description)") for where, _ in strings)
    assert any(".inputSchema" in where for where, _ in strings), "no parameter descriptions seen"
    assert _offending(iter(strings)) == []


@pytest.mark.parametrize(
    "text",
    [
        "See issue athenaeum#965.",
        "per hestia#12",
        "fixed in " + chr(35) + "3393",
        "the former `people` command",
        "formerly called read_person",
        "Removed in 0.20.",
    ],
)
def test_pattern_catches_tracker_references_and_history(text: str) -> None:
    assert FORBIDDEN.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "a past client",
        "deleted from git",
        "an HTML entity &" + chr(35) + "8212; stays",
        "https://example.org/page#section-2",
        "removes nothing",
    ],
)
def test_pattern_leaves_ordinary_text_alone(text: str) -> None:
    assert not FORBIDDEN.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "see docs/design/recall-architecture.md",
        "examples/claude-code/settings-snippet.json",
    ],
)
def test_repo_path_pattern_catches_relative_paths(text: str) -> None:
    assert REPO_PATH.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "https://example.org/docs/design/page",
        "a docs folder",
        "wiki/people/x.yaml",
        "default: docs/measurements/memory-model-measurements.md",
    ],
)
def test_repo_path_pattern_leaves_urls_alone(text: str) -> None:
    assert not REPO_PATH.search(text)


@pytest.mark.parametrize("text", ["(AC4)", "AC4-relocated", "per AC12."])
def test_ac_label_pattern_catches_labels(text: str) -> None:
    assert AC_LABEL.search(text)


@pytest.mark.parametrize("text", ["ACID", "AC power", "an ACL"])
def test_ac_label_pattern_leaves_words_alone(text: str) -> None:
    assert not AC_LABEL.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "aliases are no longer carried",
        "the legacy `block` alias",
        "this dict used to carry",
        "were renamed in 0.3",
        "aliases this dict used to\ncarry",
    ],
)
def test_history_phrase_pattern_catches_history(text: str) -> None:
    assert HISTORY_PHRASE.search(" ".join(text.split()))


@pytest.mark.parametrize("text", [
        "a useful tool",
        "renames a file",
        "an answer naming a fingerprint the item no longer has is refused",
        "releases legacy one-shot quarantine entries",
        "used to resolve the manifest",
    ])
def test_history_phrase_pattern_leaves_ordinary_text_alone(text: str) -> None:
    assert not HISTORY_PHRASE.search(text)
