"""athenaeum#3919: ``repair --wiki-root <surface> --apply`` leaves the default wiki alone.

Each mode's defects are seeded twice, in ``wiki/`` and in a declared second surface, so a
pass that drops ``location=`` rewrites ``wiki/`` and fails here.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from athenaeum.cli import main
from tests.test_repair import TAG_INDENT_BROKEN
from tests.test_repair_writers_open_store import _SCENARIOS, _kb

_ROOT_FLAGS = ("--wiki-root", "--knowledge-root", "--path")

_PAGE = "---\nuid: aa11\ntype: person\nname: Ada\n---\n"


def _one_page(text: str, *flags: str):  # type: ignore[no-untyped-def]
    def seed(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
        root, wiki = _kb(tmp_path)
        (wiki / "page.md").write_text(text, encoding="utf-8")
        return ["repair", *flags, "--apply", "--path", str(root)], (), 0

    return seed


_MODES = dict(_SCENARIOS) | {
    "all": _one_page(TAG_INDENT_BROKEN, "--all"),
    "stacked-frontmatter": _one_page(
        "---\naliases:\n- x\n---\n---\nuid: a\nname: P\n---", "--stacked-frontmatter"
    ),
    "trailing-prose": _one_page(
        _PAGE + "\nA claim.[^1]\n\n[^1]: a source\n\nMore prose after the notes.\n",
        "--trailing-prose",
    ),
    "board-retellings": _one_page(
        _PAGE + "\nA claim.[^1]\n\n[^1]: board summary record\n",
        "--board-retellings",
        "--flag-recompile",
        "--min-board-sources",
        "1",
        "--board-marker",
        "board summary",
    ),
}

#: These write outside the repaired folder (the contacts surface), so only the default
#: wiki is checked for them.
_WRITES_ELSEWHERE = {"bounce-fold", "contact-records"}


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        # the run's own lock and ledgers are not pages
        if p.is_file() and p.suffix == ".md"
    }


@pytest.mark.parametrize("mode", sorted(_MODES))
def test_repair_on_a_surface_leaves_the_default_wiki_byte_identical(
    mode: str, tmp_path: Path
) -> None:
    argv, _modules, _rc = _MODES[mode](tmp_path)
    (wiki,) = [p for p in tmp_path.rglob("wiki") if p.is_dir() and p.parent.name != "raw"]
    root = wiki.parent
    # a mode that works elsewhere (bounce-fold) still has a wiki page to leave alone
    (wiki / "sentinel.md").write_text(TAG_INDENT_BROKEN, encoding="utf-8")
    surface = root / "shared"
    shutil.copytree(wiki, surface)
    config = root / "athenaeum.yaml"
    old = config.read_text(encoding="utf-8") if config.exists() else ""
    assert "storage:" not in old, old
    config.write_text(
        old + "storage:\n  adapters:\n    shared:\n      backing_store: markdown\n"
        "      surface_root: shared\n",
        encoding="utf-8",
    )
    args: list[str] = []
    skip = False
    for item in argv:
        if skip or item in _ROOT_FLAGS:
            skip = item in _ROOT_FLAGS
            continue
        args.append(item)
    args += ["--knowledge-root", str(root), "--wiki-root", str(surface)]
    before, before_surface = _snapshot(wiki), _snapshot(surface)
    assert before, "nothing seeded"

    assert main(args) in (0, 1, 2)

    assert _snapshot(wiki) == before
    if mode not in _WRITES_ELSEWHERE:
        assert _snapshot(surface) != before_surface, "the surface was not repaired"


#: With no ``wiki/`` at all, a helper that falls back to the default finds nothing.
_CHANGES_A_PAGE = sorted(set(_MODES) - _WRITES_ELSEWHERE)


@pytest.mark.parametrize("mode", _CHANGES_A_PAGE)
def test_repair_on_a_surface_needs_no_default_wiki(mode: str, tmp_path: Path) -> None:
    argv, _modules, _rc = _MODES[mode](tmp_path)
    (wiki,) = [p for p in tmp_path.rglob("wiki") if p.is_dir() and p.parent.name != "raw"]
    root = wiki.parent
    surface = root / "shared"
    wiki.rename(surface)
    before = _snapshot(surface)
    with (root / "athenaeum.yaml").open("a", encoding="utf-8") as config:
        config.write(
            "storage:\n  adapters:\n    shared:\n      backing_store: markdown\n"
            "      surface_root: shared\n"
        )
    args = [
        a for i, a in enumerate(argv) if a not in _ROOT_FLAGS and argv[i - 1] not in _ROOT_FLAGS
    ]

    main([*args, "--knowledge-root", str(root), "--wiki-root", str(surface)])

    assert _snapshot(surface) != before, "the surface was not repaired"
    assert not wiki.exists()


def _ledger(folder: Path) -> bytes:
    return (folder / "_merge_provenance.jsonl").read_bytes()


def _surface_copy(tmp_path: Path, wiki: Path) -> tuple[Path, Path]:
    root = wiki.parent
    surface = root / "shared"
    shutil.copytree(wiki, surface)
    with (root / "athenaeum.yaml").open("a", encoding="utf-8") as config:
        config.write(
            "storage:\n  adapters:\n    shared:\n      backing_store: markdown\n"
            "      surface_root: shared\n"
        )
    return root, surface


@pytest.mark.parametrize(
    "mode, old_slug", [("tombstone-pairs", "debris"), ("fold-targets", "release-checklist")]
)
def test_repair_on_a_surface_rewrites_only_that_surfaces_merge_ledger(
    mode: str, old_slug: str, tmp_path: Path
) -> None:
    argv, _modules, _rc = _MODES[mode](tmp_path)
    (wiki,) = [p for p in tmp_path.rglob("wiki") if p.is_dir() and p.parent.name != "raw"]
    record = {"merge_id": "m1", "write_kind": "fold-into-existing", "canonical_slug": old_slug}
    (wiki / "_merge_provenance.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    root, surface = _surface_copy(tmp_path, wiki)
    before, before_ledger = _snapshot(wiki), _ledger(wiki)
    args = [
        a for i, a in enumerate(argv) if a not in _ROOT_FLAGS and argv[i - 1] not in _ROOT_FLAGS
    ]

    main([*args, "--knowledge-root", str(root), "--wiki-root", str(surface)])

    assert _snapshot(wiki) == before
    assert _ledger(wiki) == before_ledger
    (row,) = [json.loads(line) for line in _ledger(surface).splitlines()]
    assert row["canonical_slug"] != old_slug, row
    assert (surface / f"{row['canonical_slug']}.md").is_file(), row


def test_fold_target_on_a_surface_ignores_a_same_named_default_page(tmp_path: Path) -> None:
    argv, _modules, _rc = _MODES["fold-targets"](tmp_path)
    (wiki,) = [p for p in tmp_path.rglob("wiki") if p.is_dir() and p.parent.name != "raw"]
    root, surface = _surface_copy(tmp_path, wiki)
    # in wiki/ only: the surface's pointer to this name still dangles
    (wiki / "release-checklist.md").write_text(_PAGE, encoding="utf-8")
    before = _snapshot(wiki)
    args = [
        a for i, a in enumerate(argv) if a not in _ROOT_FLAGS and argv[i - 1] not in _ROOT_FLAGS
    ]

    main([*args, "--knowledge-root", str(root), "--wiki-root", str(surface)])

    assert _snapshot(wiki) == before
    assert ": release-checklist\n" not in (surface / "old-checklist.md").read_text(encoding="utf-8")
