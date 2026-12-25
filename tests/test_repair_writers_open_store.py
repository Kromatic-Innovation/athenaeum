# SPDX-License-Identifier: Apache-2.0
"""The ``athenaeum repair`` writers run under an open store (athenaeum#3852, parent athenaeum#3646).

Each test drives one ``repair`` mode through ``athenaeum.cli.main`` on a fresh knowledge
root, with no store opened by the test, and asserts that none of the write sites the
unbound-view inventory lists for that mode took the unbound branch of ``DirView._access``.
Every test has a negative control: with the handler's store opener replaced by a no-op the
same run must show those write sites on the unbound branch, so the assertion can fail.

``repair --backfill-sources`` is the exception: with a store open a transcript read from a
``--projects-root`` inside the knowledge root is refused, so the handler opens no store for
that layout (known residue for athenaeum#3646's refusal step). Its in-root test pins the
counts an unbound run reports.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import _cmd_repair
from athenaeum.cli import main
from tests.test_backfill_sources import _meta as _backfill_meta
from tests.test_backfill_sources import _user_record, _write_memory, _write_transcript
from tests.test_contact_record_fold import ABSORBED, CANON, OTHER, _page, _record
from tests.test_fold_target_repair import _write_page, _write_tombstone
from tests.test_repair import (
    LEGACY_EXTENDED,
    TAG_INDENT_BROKEN,
    VALUE_QUOTING_BROKEN,
)
from tests.test_tombstone_status_pairs_3541 import UID_A, _clobbered, _folded, _pair
from tests.unbound_writes import record_unbound_writes, refusal_off


def _forget_open_stores() -> None:
    """Drop the process-wide record of stores opened so far (as ``tests/conftest.py`` does)."""
    from athenaeum.storage import facade

    with facade._RETAINED_LOCK:
        facade._OPEN_FACADES.clear()
        facade._RETAINED.clear()


@pytest.fixture(autouse=True)
def _fresh_stores() -> None:
    _forget_open_stores()


def _kb(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "kb"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    return root, wiki


def _tag_indent(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    _, wiki = _kb(tmp_path)
    (wiki / "bob.md").write_text(TAG_INDENT_BROKEN, encoding="utf-8")
    return (
        [
            "repair",
            "--tag-indent",
            "--apply",
            "--knowledge-root",
            str(wiki.parent),
            "--wiki-root",
            str(wiki),
        ],
        ("repair.py",),
        0,
    )


def _value_quoting(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    _, wiki = _kb(tmp_path)
    (wiki / "carol.md").write_text(VALUE_QUOTING_BROKEN, encoding="utf-8")
    return (
        [
            "repair",
            "--value-quoting",
            "--apply",
            "--knowledge-root",
            str(wiki.parent),
            "--wiki-root",
            str(wiki),
        ],
        ("repair.py",),
        0,
    )


def _legacy_slugs(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    _, wiki = _kb(tmp_path)
    (wiki / "gail.md").write_text(LEGACY_EXTENDED, encoding="utf-8")
    argv = [
        "repair",
        "--legacy-source-slugs",
        "--apply",
        "--knowledge-root",
        str(wiki.parent),
        "--wiki-root",
        str(wiki),
    ]
    return argv, ("repair.py",), 0


def _tombstone_status(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    _, wiki = _kb(tmp_path)
    _pair(wiki, UID_A, "debris", prefixed="tomb", bare="tomb")
    _clobbered(wiki / "ffff6666-z.md", "ffff6666", "Z")
    argv = [
        "repair",
        "--tombstone-status",
        "--apply",
        "--knowledge-root",
        str(wiki.parent),
        "--wiki-root",
        str(wiki),
    ]
    return argv, ("tombstone_repair.py",), 0


def _tombstone_pairs(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    _, wiki = _kb(tmp_path)
    _pair(wiki, UID_A, "debris", prefixed="tomb", bare="tomb")
    _folded(wiki / "eeee5555-ptr.md", "eeee5555", "Ptr", into="debris")
    argv = [
        "repair",
        "--tombstone-pairs",
        "--apply",
        "--knowledge-root",
        str(wiki.parent),
        "--wiki-root",
        str(wiki),
    ]
    return argv, ("tombstone_repair.py",), 0


def _fold_targets(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    _, wiki = _kb(tmp_path)
    _write_page(wiki / "1a2b3c4d-release-checklist.md", name="Release Checklist", uid="1a2b3c4d")
    _write_tombstone(
        wiki / "old-checklist.md", name="Old Checklist", folded_into="release-checklist"
    )
    # The merge ledger names the bare slug: the repair rewrites it too.
    ledger = wiki / "_merge_provenance.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "merge_id": "m1",
                "write_kind": "fold-into-existing",
                "canonical_slug": "release-checklist",
                "source_paths": [str(wiki / "old-checklist.md")],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    argv = [
        "repair",
        "--fold-targets",
        "--apply",
        "--knowledge-root",
        str(wiki.parent),
        "--wiki-root",
        str(wiki),
    ]
    return argv, ("fold_target_repair.py",), 0


def _bounce_fold(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    from tests.test_repair import _write_bounce_fold_store

    root, _ = _kb(tmp_path)
    contacts = _write_bounce_fold_store(root)
    argv = [
        "repair", "--bounce-fold", "--apply", "--knowledge-root", str(root),
        "--contacts-root", str(contacts),
    ]  # fmt: skip
    return argv, ("pii.py",), 0


def _contact_records(tmp_path: Path) -> tuple[list[str], tuple[str, ...], int]:
    root, wiki = _kb(tmp_path)
    contacts = root / "contacts"
    _page(wiki, f"{CANON}-casey-lee.md", CANON, "Casey Lee")
    # A divergent duplicate (fold_duplicate_record), an identical one is retired by pii.
    _record(contacts, f"{CANON}-casey-lee.md", CANON, emails=["c@example.org"])
    _record(
        contacts, "casey-lee.md", CANON, emails=["c@example.org"], former_emails=["old@example.org"]
    )
    # An absorbed uid folded into the canonical record, and an orphan fact entry to prune.
    _page(
        wiki,
        "casey-lee-2.md",
        ABSORBED,
        "Casey Lee 2",
        extra=["status: folded", "folded_into: casey-lee", "embedded: false"],
    )
    _record(contacts, f"{ABSORBED}.md", ABSORBED, emails=["c2@example.org"])
    # A live record carrying a classification entry for an address it does not hold:
    # ``apply_contact_record_repair`` prunes it itself.
    _page(wiki, f"{OTHER}-dana-roe.md", OTHER, "Dana Roe")
    _record(
        contacts,
        f"{OTHER}-dana-roe.md",
        OTHER,
        emails=["y@example.org"],
        extra=[
            "contact_classification:",
            "- identifier: x@example.org",
            "  usage_class: observed",
            "  source: script:example",
        ],
    )
    argv = [
        "repair", "--contact-records", "--apply", "--knowledge-root", str(root),
        "--contacts-root", str(contacts),
    ]  # fmt: skip
    return (
        argv,
        (
            "contact_record_fold.py",
            "contact_record_repair.py",
            "pii.py",
        ),
        0,
    )


_SCENARIOS: dict[str, Callable[[Path], tuple[list[str], tuple[str, ...], int]]] = {
    "tag-indent": _tag_indent,
    "value-quoting": _value_quoting,
    "legacy-source-slugs": _legacy_slugs,
    "tombstone-status": _tombstone_status,
    "tombstone-pairs": _tombstone_pairs,
    "fold-targets": _fold_targets,
    "bounce-fold": _bounce_fold,
    "contact-records": _contact_records,
}


@pytest.mark.parametrize("mode", sorted(_SCENARIOS))
def test_repair_mode_writes_through_a_bound_view(mode: str, tmp_path: Path) -> None:
    argv, modules, want_rc = _SCENARIOS[mode](tmp_path)
    with record_unbound_writes() as writes:
        rc = main(argv)
    assert rc == want_rc
    assert not writes.from_modules(*modules), writes.describe()


def _hide_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every view resolve no owning store, as a write through no open store would."""
    from athenaeum.storage import wiki_dir

    original = wiki_dir.DirView._access

    def _ownerless(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return dataclasses.replace(original(self, *args, **kwargs), facade=None)

    monkeypatch.setattr(wiki_dir.DirView, "_access", _ownerless)


@pytest.fixture
def no_store_stays_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative control: the run keeps its store, and the views resolve no owner."""
    _hide_owners(monkeypatch)


@pytest.mark.parametrize("mode", sorted(set(_SCENARIOS) - {"contact-records"}))
def test_negative_control_unopened_store_is_seen_unbound(
    mode: str, tmp_path: Path, no_store_stays_open: None
) -> None:
    """With no store left open the same run IS seen writing unbound."""
    argv, modules, want_rc = _SCENARIOS[mode](tmp_path)
    with refusal_off(), record_unbound_writes() as writes:
        rc = main(argv)
    assert rc == want_rc
    assert writes.from_modules(*modules), "the recorder saw no write: the test cannot fail"


def test_contact_records_negative_control_is_seen_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the views made to resolve no owner, the run reaches each contact-record row unbound."""
    argv, _, _ = _contact_records(tmp_path)
    _hide_owners(monkeypatch)
    with refusal_off(), record_unbound_writes() as writes:
        assert main(argv) == 0
    sites = {w.site for w in writes.writes}
    assert ("contact_record_fold.py", "fold_duplicate_record") in sites, sites
    assert ("contact_record_repair.py", "apply_contact_record_repair") in sites, sites
    assert any(site and site[0] == "pii.py" for site in sites), sites


def test_bounce_fold_negative_control_reaches_the_page_text_row(
    tmp_path: Path, no_store_stays_open: None
) -> None:
    with refusal_off(), record_unbound_writes() as writes:
        assert main(_bounce_fold(tmp_path)[0]) == 0
    assert ("pii.py", "_write_page_text") in {w.site for w in writes.writes}


def test_fold_targets_negative_control_reaches_both_rows(
    tmp_path: Path, no_store_stays_open: None
) -> None:
    with refusal_off(), record_unbound_writes() as writes:
        assert main(_fold_targets(tmp_path)[0]) == 0
    sites = {w.site for w in writes.writes}
    assert ("fold_target_repair.py", "_repair_one") in sites, sites
    assert ("fold_target_repair.py", "_rewrite_ledger_canonical_slugs") in sites, sites


@pytest.mark.parametrize("mode", sorted(_SCENARIOS))
def test_apply_opens_the_store_and_a_dry_run_does_not(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handler opens the store itself, once, before the first write of an ``--apply``.

    A dry run opens it too: every command reads through its store (athenaeum#4109).
    ``bounce-fold``'s dry run opens its store through ``storage.facade_for``, which this
    spy does not see."""
    argv, _, _ = _SCENARIOS[mode](tmp_path)
    opened: list[Path] = []
    real = _cmd_repair.facade_for

    def spy(root: Path, cfg: Any = None) -> Any:
        opened.append(root)
        return real(root, cfg)

    # athenaeum#3919: the lock takes the store the handler opened, so the spy returns it.
    monkeypatch.setattr(_cmd_repair, "facade_for", spy)
    main([a for a in argv if a != "--apply"])
    dry_opens = len(opened)
    assert dry_opens == (0 if mode == "bounce-fold" else 1)
    main(argv)
    assert len(opened) == dry_opens + 1


# ---------------------------------------------------------------------------
# repair --backfill-sources


def _backfill_fixture(base: Path, projects: Path) -> tuple[Path, Path]:
    knowledge = base / "knowledge"
    am = knowledge / "raw" / "auto-memory"
    _write_transcript(projects, "scopeX", "c200", [_user_record("apply claim here")])
    path = _write_memory(
        am, "scopeX", "user_apply.md", name="apply claim here", session_id="c200", turn=1
    )
    return knowledge, path


def _backfill_argv(knowledge: Path, projects: Path) -> list[str]:
    return [
        "repair", "--backfill-sources", "--apply", "--knowledge-root", str(knowledge),
        "--projects-root", str(projects),
    ]  # fmt: skip


def test_backfill_sources_outside_projects_root_is_bound(tmp_path: Path) -> None:
    knowledge, path = _backfill_fixture(tmp_path, tmp_path / "projects")
    with record_unbound_writes() as writes:
        rc = main(_backfill_argv(knowledge, tmp_path / "projects"))
    assert rc == 0
    assert _backfill_meta(path)["source"] == "user:c200#turn1"
    assert not writes.from_modules("repair.py"), writes.describe()


def test_backfill_sources_outside_negative_control(
    tmp_path: Path, no_store_stays_open: None
) -> None:
    knowledge, _ = _backfill_fixture(tmp_path, tmp_path / "projects")
    with refusal_off(), record_unbound_writes() as writes:
        assert main(_backfill_argv(knowledge, tmp_path / "projects")) == 0
    assert writes.from_modules("repair.py")


@pytest.mark.parametrize("via_link", [False, True])
def test_backfill_apply_refuses_a_projects_root_inside_the_knowledge_root(
    via_link: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """athenaeum#3919: the apply writes under the root's open store, which cannot read
    a transcript inside its own folder, so the command says so and changes nothing. A
    symlink from outside into the root is resolved, so it counts as inside."""
    projects = tmp_path / "knowledge" / "projects"
    knowledge, path = _backfill_fixture(tmp_path, projects)
    before = path.read_bytes()
    given = projects
    if via_link:
        given = tmp_path / "link-to-projects"
        given.symlink_to(projects, target_is_directory=True)
    assert main(_backfill_argv(knowledge, given)) == 1
    assert "is inside the knowledge root" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_negative_control_reaches_the_named_repair_and_tombstone_rows(
    tmp_path: Path, no_store_stays_open: None
) -> None:
    """Unbound, the runs reach the named ``repair.py`` / ``tombstone_repair.py`` functions."""
    with refusal_off(), record_unbound_writes() as writes:
        assert main(_tag_indent(tmp_path / "a")[0]) == 0
        assert main(_tombstone_status(tmp_path / "b")[0]) == 0
        assert main(_tombstone_pairs(tmp_path / "c")[0]) == 0
        knowledge, _ = _backfill_fixture(tmp_path / "d", tmp_path / "d" / "projects")
        assert main(_backfill_argv(knowledge, tmp_path / "d" / "projects")) == 0
    sites = {w.site for w in writes.writes}
    ops = {(w.site, w.op) for w in writes.writes}
    assert ("repair.py", "_atomic_write") in sites, sites
    assert ("repair.py", "process") in sites, sites
    assert ("tombstone_repair.py", "repair_tombstone_status") in sites, sites
    assert (("tombstone_repair.py", "_apply_removal"), "delete") in ops, ops
    assert (("tombstone_repair.py", "_apply_removal"), "put") in ops, ops


# ---------------------------------------------------------------------------
# athenaeum#3919: with no --wiki-root, --apply hands the pass the store only when the
# store's default wiki is the (symlink-resolved) default wiki the command names.

_PASSES = {
    "tag-indent": ("athenaeum.repair", "repair_tag_indent"),
    "fold-targets": ("athenaeum.fold_target_repair", "repair_dangling_fold_targets"),
    "tombstone-status": ("athenaeum.tombstone_repair", "repair_tombstone_status"),
}


def _spy_pass(monkeypatch: pytest.MonkeyPatch, mode: str) -> list[Any]:
    import importlib

    module_name, name = _PASSES[mode]
    module = importlib.import_module(module_name)
    real = getattr(module, name)
    seen: list[Any] = []

    def spy(where: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(where)
        return real(where, *args, **kwargs)

    monkeypatch.setattr(module, name, spy)
    return seen


def _without_roots(argv: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg in ("--knowledge-root", "--wiki-root"):
            skip = True
            continue
        out.append(arg)
    return out


@pytest.mark.parametrize("mode", sorted(_PASSES))
def test_default_wiki_apply_hands_the_pass_the_store(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --wiki-root: ``~/knowledge/wiki`` is the store's default wiki, so the pass gets it."""
    from athenaeum.storage import StorageFacade

    argv, _, want_rc = _SCENARIOS[mode](tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    (home / "knowledge").symlink_to(tmp_path / "kb")
    monkeypatch.setenv("HOME", str(home))
    seen = _spy_pass(monkeypatch, mode)
    assert main(_without_roots(argv)) == want_rc
    assert len(seen) == 1 and isinstance(seen[0], StorageFacade), seen


@pytest.mark.parametrize("mode", sorted(_PASSES))
def test_default_wiki_symlinked_elsewhere_repairs_the_symlink_target(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``~/knowledge/wiki -> data/pages``: the pages are repaired, a sibling ``data/wiki`` is not.

    The store opened at the resolved parent names ``data/wiki``, so the pass gets a detached
    store over the folder.
    """
    argv, _, want_rc = _SCENARIOS[mode](tmp_path / "data")
    pages = tmp_path / "data" / "pages"
    (tmp_path / "data" / "kb" / "wiki").rename(pages)
    sibling = tmp_path / "data" / "wiki"
    sibling.mkdir()
    (sibling / "z.md").write_text(TAG_INDENT_BROKEN, encoding="utf-8")
    home = tmp_path / "home"
    (home / "knowledge").mkdir(parents=True)
    (home / "knowledge" / "wiki").symlink_to(pages)
    monkeypatch.setenv("HOME", str(home))
    before = {p.name: p.read_bytes() for p in pages.iterdir()}
    seen = _spy_pass(monkeypatch, mode)
    assert main(_without_roots(argv)) == want_rc
    assert len(seen) == 1 and seen[0].directory("wiki").resolve() == pages.resolve(), seen
    assert {p.name: p.read_bytes() for p in pages.iterdir()} != before
    assert (sibling / "z.md").read_text(encoding="utf-8") == TAG_INDENT_BROKEN
