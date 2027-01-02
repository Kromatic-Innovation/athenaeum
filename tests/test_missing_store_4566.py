# SPDX-License-Identifier: Apache-2.0
"""No command gives an all-clear for a folder that is no store (athenaeum#4566)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from athenaeum._cli_shared import NO_STORE_NEEDED, REFUSES_ITSELF
from athenaeum.cli import build_parser, main
from tests.environ_support import child_environ


def _value(action: argparse.Action) -> list[str]:
    if action.nargs == 0:
        return []
    if action.choices:
        return [str(next(iter(action.choices)))]
    try:
        (action.type or str)("2026-01-01")  # type: ignore[operator]
    except (ValueError, argparse.ArgumentTypeError):
        return ["1"]
    return ["2026-01-01"]


def _leaves(parser: argparse.ArgumentParser, name: str = "") -> Iterator[tuple[str, list[str]]]:
    """Each command that takes ``--path``, with a value for everything it requires."""
    groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    takes_path = any("--path" in a.option_strings for a in parser._actions)
    if takes_path and not (groups and groups[0].required):
        words: list[str] = []
        either = [g._group_actions[0] for g in parser._mutually_exclusive_groups if g.required]
        for action in [*(a for a in parser._actions if a.required), *either]:
            if action not in groups:
                words += [*action.option_strings[:1], *_value(action)]
        yield name, words
    for group in groups:
        for word, child in group.choices.items():
            yield from _leaves(child, f"{name} {word}".strip())


_COMMANDS = dict(_leaves(build_parser()))


def _in(names: frozenset[str]) -> list[str]:
    """The commands *names* has, by themselves or by a group they are in."""
    groups = {name: {name.rsplit(" ", n)[0] for n in range(3)} for name in _COMMANDS}
    return [name for name, mine in groups.items() if mine & names]


@pytest.mark.parametrize("name", sorted({*_COMMANDS} - {*_in(NO_STORE_NEEDED | REFUSES_ITSELF)}))
@pytest.mark.parametrize("there", [False, True], ids=["missing", "empty"])
def test_a_command_refuses_a_folder_that_is_no_store(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, there: bool
) -> None:
    root = tmp_path / "nope"
    if there:
        root.mkdir()

    assert main([*name.split(), *_COMMANDS[name], "--path", str(root)]) == 1

    said = capsys.readouterr()
    assert said.out == ""
    assert str(root) in said.err
    assert list(tmp_path.rglob("*")) == ([root] if there else [])


@pytest.mark.parametrize("name", _in(REFUSES_ITSELF))
def test_a_command_that_refuses_by_itself_does_not_say_that_all_is_well(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    argv = [*name.split(), *_COMMANDS[name], "--path", str(tmp_path / "nope")]
    done = subprocess.run(
        [sys.executable, "-m", "athenaeum", *argv, *_MORE.get(name, [])],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode in (1, 2)
    assert "usage:" not in done.stderr
    assert "Traceback" not in done.stderr


#: What a command asks for only once it has begun.
_MORE = {"claims": ["--find"]}


def test_the_exceptions_exist() -> None:
    known = {part for name in _COMMANDS for part in (name.rsplit(" ", n)[0] for n in range(3))}
    assert sorted((NO_STORE_NEEDED | REFUSES_ITSELF) - known) == ["pii-restore", "repair"]


@pytest.mark.parametrize("has", ["wiki", "raw", "athenaeum.yaml"])
def test_a_store_that_has_only_a_part_of_it_is_still_read(tmp_path: Path, has: str) -> None:
    if has == "athenaeum.yaml":
        (tmp_path / has).write_text("{}\n")
    else:
        (tmp_path / has).mkdir()
    assert main(["privacy", "holds", "--path", str(tmp_path)]) == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["audit"],
        ["drain", "--yes", "--max-usd", "5"],
        ["decisions", "recompare"],
        ["description", "backfill"],
        ["dedupe", "persons", "--find"],
        ["dedupe", "wiki-pages"],
        ["privacy", "settle", "--all"],
        ["privacy", "scrub", "--all", "--apply"],
    ],
    ids=lambda argv: " ".join(argv[:2]),
)
def test_a_command_that_is_switched_off_says_so_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    assert main([*argv, "--path", str(tmp_path / "nope")]) == 0
    said = json.loads(capsys.readouterr().out)
    assert (said["noop"], said["reason"]) == (True, "disabled")


@pytest.mark.parametrize("argv", [["privacy", "holds"], ["privacy", "scrub", "--all"]])
def test_a_command_the_switch_does_not_stop_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    assert main([*argv, "--path", str(tmp_path / "nope")]) == 1


@pytest.mark.parametrize("name", ["corrections-trust-dryrun", "decisions count"])
def test_a_missing_default_store_is_refused_too(
    tmp_path: Path, name: str
) -> None:
    run = subprocess.run(
        [sys.executable, "-m", "athenaeum", *name.split()],
        env=child_environ({
            **os.environ,
            "HOME": str(tmp_path),
            "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"),
        }),
        capture_output=True,
        text=True,
    )
    assert (run.returncode, run.stdout) == (1, "")
    assert f"Knowledge directory not found: {tmp_path / 'knowledge'}" in run.stderr


def test_a_folder_in_or_around_a_store_is_not_to_be_made_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "mine"
    (store / "wiki" / "people").mkdir(parents=True)
    (store / "raw").mkdir()
    for given in (store / "wiki", store / "wiki" / "people", store / "nope"):
        assert main(["decisions", "count", "--path", str(given)]) == 1
        said = capsys.readouterr().err
        assert f"It is in the store {store}: give that with --path." in said
        assert "init" not in said

    assert main(["decisions", "count", "--path", str(tmp_path)]) == 1
    said = capsys.readouterr().err
    assert "Give the folder of your store with --path." in said
    assert "init" not in said

    assert main(["decisions", "count", "--path", str(tmp_path / "new")]) == 1
    assert f"athenaeum init --path {tmp_path / 'new'}" in capsys.readouterr().err
