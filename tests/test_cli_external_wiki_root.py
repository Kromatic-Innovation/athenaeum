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

from athenaeum import storage
from athenaeum._cli_shared import _refuse_external_wiki_root
from athenaeum.cli import main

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
    for module in ("config", "librarian", "_cli_shared", "_cmd_repair"):
        monkeypatch.setattr(f"athenaeum.{module}.DEFAULT_KNOWLEDGE_ROOT", default)
    return default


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
