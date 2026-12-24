# SPDX-License-Identifier: Apache-2.0
"""``--wiki-root`` outside the knowledge root is refused at the CLI (athenaeum#3646).

One store owns one wiki. ``run``, ``drain``, ``dedupe persons`` (the curate
commands), ``repair``, ``pii-restore`` and ``surface-divergence`` exit non-zero
before any work when an explicit ``--wiki-root`` is outside the knowledge root.
Each command has an inside case (not refused) and an outside case (refused,
nothing written to either directory).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from athenaeum._cli_shared import _refuse_external_wiki_root
from athenaeum.cli import main

_MESSAGE = "One store owns one wiki"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path.with_name(tmp_path.name + "-cache")))


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A knowledge root with its own wiki, plus a wiki that lives outside it."""
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    outside = tmp_path / "elsewhere" / "wiki"
    outside.mkdir(parents=True)
    return root, root / "wiki", outside


def _snapshot(*dirs: Path) -> list[tuple[str, ...]]:
    return [tuple(sorted(os.listdir(d))) for d in dirs]


def _argv(command: str, root: Path, wiki: Path) -> list[str]:
    if command == "run":
        return ["run", "--dry-run", "--knowledge-root", str(root), "--wiki-root", str(wiki)]
    if command == "drain":
        return ["drain", "--max-usd", "1", "--knowledge-root", str(root), "--wiki-root", str(wiki)]
    if command == "dedupe-persons":
        return [
            "dedupe",
            "persons",
            "--find",
            "--knowledge-root",
            str(root),
            "--wiki-root",
            str(wiki),
        ]
    if command == "repair":
        return ["repair", "--tag-indent", "--knowledge-root", str(root), "--wiki-root", str(wiki)]
    if command == "pii-restore":
        return ["pii-restore", "--knowledge-root", str(root), "--wiki-root", str(wiki)]
    assert command == "surface-divergence"
    return [
        "surface-divergence",
        "--field",
        "bounced",
        "--path",
        str(root),
        "--wiki-root",
        str(wiki),
    ]


_COMMANDS = ["run", "drain", "dedupe-persons", "repair", "pii-restore", "surface-divergence"]


@pytest.mark.parametrize("command", _COMMANDS)
def test_wiki_root_outside_knowledge_root_is_refused(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, wiki, outside = _layout(tmp_path)
    before = _snapshot(root, wiki, outside, tmp_path)

    rc = main(_argv(command, root, outside))

    err = capsys.readouterr().err
    assert rc == 1
    assert _MESSAGE in err
    assert str(outside.resolve()) in err
    assert str(root.resolve()) in err
    assert _snapshot(root, wiki, outside, tmp_path) == before


@pytest.mark.parametrize("command", _COMMANDS)
def test_wiki_root_inside_knowledge_root_is_not_refused(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, wiki, _outside = _layout(tmp_path)

    main(_argv(command, root, wiki))

    assert _MESSAGE not in capsys.readouterr().err


def test_symlink_out_of_the_store_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _wiki, outside = _layout(tmp_path)
    link = root / "linked-wiki"
    link.symlink_to(outside, target_is_directory=True)

    assert main(_argv("repair", root, link)) == 1
    assert _MESSAGE in capsys.readouterr().err


def test_tilde_is_expanded_on_both_sides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    assert _refuse_external_wiki_root("run", Path("~/knowledge/wiki"), Path("~/knowledge")) is None


def test_no_explicit_wiki_root_is_never_refused() -> None:
    assert _refuse_external_wiki_root("run", None, Path("/nowhere")) is None
    assert _refuse_external_wiki_root("repair", None, None, requires_store=True) is None


def test_symlink_loop_wiki_root_gets_a_clean_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _wiki, _outside = _layout(tmp_path)
    loop = root / "loop"
    loop.symlink_to(loop)

    assert main(_argv("repair", root, loop)) == 1
    assert _MESSAGE in capsys.readouterr().err


@pytest.mark.parametrize("command", ["repair", "dedupe-persons"])
def test_wiki_root_alone_is_refused_for_repair_and_dedupe(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One store owns one wiki: without --knowledge-root these would treat
    ``<wiki-root>/..`` as the store and mark it, so they refuse before any work."""
    _root, _wiki, outside = _layout(tmp_path)
    argv = (
        ["repair", "--tag-indent", "--wiki-root", str(outside)]
        if command == "repair"
        else ["dedupe", "persons", "--find", "--wiki-root", str(outside)]
    )

    assert main(argv) == 1
    assert "--wiki-root needs --knowledge-root" in capsys.readouterr().err
    assert not (outside.parent / "athenaeum.yaml").exists()


@pytest.mark.parametrize(
    "command,want_rc,message",
    [
        ("drain", 1, "is not the wiki/ folder of the store"),
        ("dedupe-persons", 1, "is not a store's wiki/ folder"),
        ("surface-divergence", 2, "wiki surface is not a wiki root"),
    ],
)
def test_wiki_root_inside_the_root_but_no_location_of_its_store_is_refused(
    command: str,
    want_rc: int,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``<root>/mywiki`` passes the inside check, but it is neither the store's ``wiki/``
    nor a surface root, and no store is made over a bare folder any more (athenaeum#3919):
    the command refuses it before any work, naming the folder."""
    from athenaeum.surface_divergence import EXIT_SURFACE_UNREADABLE

    if command == "surface-divergence":
        want_rc = EXIT_SURFACE_UNREADABLE
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")  # drain's first guard
    root, wiki, _outside = _layout(tmp_path)
    mywiki = root / "mywiki"
    mywiki.mkdir()
    before = _snapshot(wiki, mywiki)

    rc = main(_argv(command, root, mywiki))

    err = capsys.readouterr().err
    assert rc == want_rc, err
    assert message in err
    assert "mywiki" in err
    assert _MESSAGE not in err
    assert _snapshot(wiki, mywiki) == before
