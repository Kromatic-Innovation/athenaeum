# SPDX-License-Identifier: Apache-2.0
"""``--wiki-root`` outside the knowledge root is refused at the CLI (athenaeum#3646).

One store owns one wiki. ``run``, ``drain``, ``dedupe persons`` (the curate
commands), ``repair``, ``pii-restore`` and ``surface-divergence`` exit non-zero
before any work when an explicit ``--wiki-root`` is outside the knowledge root.
Each command has an inside case (not refused) and an outside case (refused,
nothing written to either directory).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum._cli_shared import _refuse_external_wiki_root, absolute_knowledge_root
from athenaeum.cli import build_parser, main
from tests.test_batch_mode import _FakeClient, _scripted_responder

_MESSAGE = "One store owns one wiki"
_NO_LOCATION = "is not the wiki/ folder of the store"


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

    err = capsys.readouterr().err
    assert _MESSAGE not in err
    assert _NO_LOCATION not in err


@pytest.mark.parametrize("command", ["run", "drain", "repair", "surface-divergence"])
def test_wiki_root_that_is_a_surface_of_the_store_is_accepted(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _wiki, _outside = _layout(tmp_path)
    surface = root / "shared"
    surface.mkdir()
    (root / "athenaeum.yaml").write_text(
        "storage:\n  history: none\n  adapters:\n    shared:\n"
        "      backing_store: markdown\n      surface_root: shared\n",
        encoding="utf-8",
    )

    main(_argv(command, root, surface))

    assert _NO_LOCATION not in capsys.readouterr().err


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
        ("dedupe-persons", 1, "is not the wiki/ folder of the store"),
        ("surface-divergence", 2, "is not the wiki/ folder of the store"),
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


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


_EVERY_COMMAND = [*_COMMANDS, "repair-bounce-fold", "repair-contact-records", "repair-backfill"]


@pytest.mark.parametrize("folder", ["mywiki", "x/wiki"])
@pytest.mark.parametrize("command", _EVERY_COMMAND)
def test_every_command_refuses_a_folder_that_is_no_location_of_its_store(
    command: str,
    folder: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Neither the store's ``wiki/`` nor a surface root: one message, nothing written."""
    from athenaeum.surface_divergence import EXIT_SURFACE_UNREADABLE

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    root, _wiki, _outside = _layout(tmp_path)
    other = root / folder
    other.mkdir(parents=True)
    modes = {
        "repair-bounce-fold": "--bounce-fold",
        "repair-contact-records": "--contact-records",
        "repair-backfill": "--backfill-sources",
    }
    if command in modes:
        argv = ["repair", modes[command], "--knowledge-root", str(root), "--wiki-root", str(other)]
    else:
        argv = _argv(command, root, other)
    before = _tree(root)

    rc = main(argv)

    err = capsys.readouterr().err
    assert rc == (EXIT_SURFACE_UNREADABLE if command == "surface-divergence" else 1), err
    assert "--wiki-root:" in err
    assert "is not the wiki/ folder of the store" in err
    assert _tree(root) == before


def test_dedupe_persons_does_not_open_a_store_on_a_surface_parent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A surface named ``wiki`` is a location, but not the store's own wiki."""
    root, _wiki, _outside = _layout(tmp_path)
    surface = root / "x" / "wiki"
    surface.mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(
        "storage:\n  history: none\n  adapters:\n    shared:\n"
        "      backing_store: markdown\n      surface_root: x/wiki\n",
        encoding="utf-8",
    )
    before = _tree(root)

    assert main(_argv("dedupe-persons", root, surface)) == 1
    assert "is not a store's wiki/ folder" in capsys.readouterr().err
    assert _tree(root) == before


def _person_store(root: Path) -> Path:
    """A store whose wiki holds two pages of one person."""
    (root / "wiki").mkdir(parents=True)
    (root / "raw" / "auto-memory").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n", encoding="utf-8")
    for uid in ("u-a", "u-b"):
        (root / "wiki" / f"{uid}.md").write_text(
            f"---\nuid: {uid}\nname: Lin Example\ntype: person\n"
            "emails:\n  - lin@example.org\n---\n\nNotes.\n",
            encoding="utf-8",
        )
    return root


def _pages_of(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


@pytest.fixture
def default_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A second store sitting where every command's default points."""
    home = tmp_path / "home"
    default = _person_store(home / "knowledge")
    monkeypatch.setenv("HOME", str(home))
    for module in ("config_core", "librarian", "_cli_shared", "_cmd_repair"):
        monkeypatch.setattr(f"athenaeum.{module}.DEFAULT_KNOWLEDGE_ROOT", default)
    return default


def _commit_store(root: Path) -> None:
    """``dedupe persons --apply`` merges only pages that git can give back (athenaeum#4427)."""
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "s"]):
        subprocess.run(["git", *who, *argv], cwd=root, check=True, capture_output=True)


def test_dedupe_persons_knowledge_root_alone_means_its_own_wiki(
    tmp_path: Path, default_store: Path
) -> None:
    """``--knowledge-root X`` finds and merges under ``X`` only (athenaeum#4272)."""
    root = _person_store(tmp_path / "second")
    default_before = _pages_of(default_store)
    pairs = tmp_path / "pairs.yaml"
    before = _pages_of(root)
    base = ["dedupe", "persons", "--knowledge-root", str(root)]

    assert main([*base, "--find", "--out", str(pairs)]) == 0
    assert "u-a" in pairs.read_text() and "u-b" in pairs.read_text()
    _commit_store(root)
    assert main([*base, "--apply", "--from", str(pairs)]) == 0

    assert _pages_of(root) != before
    assert _pages_of(default_store) == default_before


_ROOT_ONLY = {
    "run": ["run", "--dry-run", "--knowledge-root"],
    "drain": ["drain", "--max-usd", "1", "--knowledge-root"],
    "dedupe-persons": ["dedupe", "persons", "--find", "--knowledge-root"],
    "pii-restore": ["pii-restore", "--knowledge-root"],
    "surface-divergence": ["surface-divergence", "--field", "bounced", "--path"],
    "repair": ["repair", "--tag-indent", "--apply", "--knowledge-root"],
    "repair-bounce-fold": ["repair", "--bounce-fold", "--knowledge-root"],
    "repair-contact-records": ["repair", "--contact-records", "--knowledge-root"],
    "repair-fold-targets": ["repair", "--fold-targets", "--knowledge-root"],
    "repair-tombstones": ["repair", "--tombstone-status", "--knowledge-root"],
    "repair-backfill": ["repair", "--backfill-sources", "--apply", "--knowledge-root"],
}


@pytest.mark.parametrize("command", list(_ROOT_ONLY))
def test_knowledge_root_alone_opens_no_other_store(
    command: str, tmp_path: Path, default_store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every command that takes both options opens only the store it was given."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    root = _person_store(tmp_path / "second")
    default_before = _pages_of(default_store)
    opened: list[Path] = []
    original = storage.StorageFacade.__init__

    def _record(self: storage.StorageFacade, *args: object, **kwargs: object) -> None:
        original(self, *args, **kwargs)  # type: ignore[arg-type]
        opened.append(Path(kwargs["knowledge_root"]).resolve())  # type: ignore[arg-type]

    monkeypatch.setattr(storage.StorageFacade, "__init__", _record)

    main([*_ROOT_ONLY[command], str(root)])

    assert opened and set(opened) == {root.resolve()}
    assert _pages_of(default_store) == default_before


def _leaf_commands(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> list[tuple]:
    """``(command words, parser)`` of every command that takes a knowledge root."""
    found: list[tuple] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                found += _leaf_commands(sub, (*path, name))
    if {"--path", "--knowledge-root"} & set(parser._option_string_actions):
        found.append((path, parser))
    return found


def test_every_knowledge_root_option_is_made_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative, ``~`` and a trailing slash, for every command that has the option
    (athenaeum#4277)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    spellings = {
        "k": tmp_path / "k",
        "k/": tmp_path / "k",
        "~/k": tmp_path / "home" / "k",
        str(tmp_path / "k") + "/": tmp_path / "k",
    }
    commands = _leaf_commands(build_parser())
    assert len(commands) > 100
    for words, parser in commands:
        options = parser._option_string_actions
        action = options.get("--knowledge-root") or options["--path"]
        for given, expected in spellings.items():
            args = argparse.Namespace(**{action.dest: action.type(given)})
            absolute_knowledge_root(args)
            assert getattr(args, action.dest) == expected, (words, given)


_RELATIVE = ["run", "drain", "dedupe-persons", "pii-restore", "surface-divergence", "repair"]


@pytest.mark.parametrize("spelling", ["second", "second/", "~/second"])
@pytest.mark.parametrize("command", _RELATIVE)
def test_a_relative_knowledge_root_gives_the_absolute_result(
    command: str,
    spelling: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    root = _person_store(tmp_path / "second")
    absolute = main([*_ROOT_ONLY[command], str(root)])
    capsys.readouterr()

    assert main([*_ROOT_ONLY[command], spelling]) == absolute


@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--batch"]], ids=["live", "dry", "batch"])
def test_run_writes_the_same_keys_for_a_relative_root(
    mode: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    monkeypatch.setattr(
        "athenaeum.entity_resolution.embed_texts", lambda texts: [[1.0, 0.0] for _ in texts]
    )
    monkeypatch.setattr("anthropic.Anthropic", lambda *a, **k: _FakeClient(_scripted_responder))
    written: list[list[str]] = []
    for spelled in ("relative", "absolute"):
        base = tmp_path / spelled
        root = _person_store(base / "kb")
        note = root / "raw" / "sessions" / "20261201T000000Z-aaaa0001.md"
        note.parent.mkdir()
        note.write_text("Standalone fact about WidgetA gadget.\n", encoding="utf-8")
        monkeypatch.chdir(base)
        given = "kb" if spelled == "relative" else str(root)
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(base / "cache"))

        assert main(["run", *mode, "--knowledge-root", given]) == 0

        written.append(
            sorted(
                re.sub(r"[0-9a-f]{16}-", "", str(p.relative_to(root)))
                for p in root.rglob("*")
                if p.is_file()
            )
        )
    assert written[0] == written[1]


@pytest.mark.parametrize("command", ["repair", "run"])
@pytest.mark.parametrize("target", ["inside", "outside"])
def test_a_linked_wiki_folder_is_named_as_a_link(
    target: str, command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, wiki, outside = _layout(tmp_path)
    other = root / "other" if target == "inside" else outside
    other.mkdir(exist_ok=True)
    wiki.rmdir()
    wiki.symlink_to(other, target_is_directory=True)

    assert main(_argv(command, root, wiki)) == 1

    err = capsys.readouterr().err
    assert f"is a link to {other.resolve()}" in err
    assert "Pass <knowledge-root>/wiki" not in err


def test_dedupe_persons_names_a_default_wiki_that_is_a_link(
    tmp_path: Path, default_store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wiki = default_store / "wiki"
    wiki.rename(default_store / "pages")
    wiki.symlink_to(default_store / "pages", target_is_directory=True)

    assert main(["dedupe", "persons", "--find"]) == 1

    assert f"is a link to {(default_store / 'pages').resolve()}" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["run", "drain"])
def test_a_surface_that_cannot_be_compiled_into_is_refused_before_any_write(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    root, _wiki, _outside = _layout(tmp_path)
    surface = root / "kb" / "shared"
    surface.mkdir(parents=True)
    (root / "raw" / "sessions").mkdir()
    (root / "raw" / "sessions" / "20261201T000000Z-aaaa0001.md").write_text("A note.\n")
    (root / "athenaeum.yaml").write_text(
        "storage:\n  history: none\n  adapters:\n    shared:\n"
        "      backing_store: markdown\n      surface_root: kb/shared\n",
        encoding="utf-8",
    )
    before = _pages_of(root)
    argv = [a for a in _argv(command, root, surface) if a != "--dry-run"]

    assert main(argv) == 1

    assert "is not directly under the knowledge root" in capsys.readouterr().err
    assert _pages_of(root) == before


@pytest.mark.parametrize("command", ["run", "drain"])
def test_a_linked_default_wiki_is_refused_before_anything_is_written(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    root, wiki, _outside = _layout(tmp_path)
    wiki.rmdir()
    (root / "other").mkdir()
    wiki.symlink_to(root / "other", target_is_directory=True)
    before = _pages_of(root)
    argv = _argv(command, root, wiki)
    argv = [a for a in argv[: argv.index("--wiki-root")] if a != "--dry-run"]

    assert main(argv) == 1

    assert f"is a link to {(root / 'other').resolve()}" in capsys.readouterr().err
    assert _pages_of(root) == before
