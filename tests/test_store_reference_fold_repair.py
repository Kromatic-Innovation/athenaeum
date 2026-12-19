# SPDX-License-Identifier: Apache-2.0
"""The fold and repair family takes a store (athenaeum#3907, plan athenaeum#3275).

A converted function takes ``store`` where it took a root path, still accepts the old
keyword (``wiki_root=`` / ``knowledge_root=``) and a bare path, and refuses a store and the
keyword together, or neither. A bare path resolves the same way with a store open at the
root and with none open.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import provenance
from athenaeum.contact_record_fold import (
    fold_contact_records_after_merge,
    resolve_contacts_root,
    settle_removed_uid_records_after_removal,
)
from athenaeum.contact_record_repair import plan_contact_record_repair
from athenaeum.fold_graph_lint import scan_fold_graph
from athenaeum.fold_target_repair import repair_dangling_fold_targets
from athenaeum.models import render_frontmatter, stamp_tombstone
from athenaeum.name_collisions import resolve_name_collisions, scan_name_collisions
from athenaeum.name_structure import (
    fold_target_resolves,
    propose_qualified_name_merges,
    scan_qualified_name_splits,
)
from athenaeum.repair import (
    find_board_retellings,
    migrate_legacy_source_slugs,
    repair_tag_indent,
    repair_trailing_prose,
    repair_value_quoting,
)
from athenaeum.uid_collision_lint import scan_uid_collisions
from athenaeum.unfold import find_fold_record, unfold_page, unsupersede_page


def _wiki(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "ada.md").write_text("---\nname: Ada\ntype: person\nuid: aaaa1111\n---\nBody.\n")
    (wiki / "ada-dup.md").write_text("---\nname: Ada\ntype: person\nuid: aaaa1111\n---\nBody.\n")
    (wiki / "ada-lovelace.md").write_text(
        "---\nname: Ada (Lovelace)\ntype: person\nuid: bbbb2222\n---\nBody.\n"
    )
    (wiki / "src.md").write_text(
        render_frontmatter(stamp_tombstone({"name": "Src"}, "gone")) + "stub\n"
    )
    return wiki


def _same(left: Any, right: Any) -> bool:
    return repr(left) == repr(right)


WIKI_READERS: list[tuple[str, Any]] = [
    ("scan_name_collisions", scan_name_collisions),
    ("scan_qualified_name_splits", scan_qualified_name_splits),
    (
        "resolve_name_collisions",
        lambda *a, **k: resolve_name_collisions(*a, auto_merge=False, dry_run=True, **k),
    ),
    (
        "propose_qualified_name_merges",
        lambda *a, **k: propose_qualified_name_merges(*a, dry_run=True, **k),
    ),
]


@pytest.mark.parametrize("name,func", WIKI_READERS, ids=[n for n, _ in WIKI_READERS])
def test_wiki_family_takes_a_store_a_path_or_the_old_keyword(
    name: str, func: Any, store: Any, tmp_path: Path
) -> None:
    wiki = _wiki(tmp_path)
    by_store = func(store)
    assert _same(by_store, func(wiki))
    assert _same(by_store, func(wiki_root=wiki))


@pytest.mark.parametrize("name,func", WIKI_READERS, ids=[n for n, _ in WIKI_READERS])
def test_wiki_family_refuses_a_store_with_the_keyword_and_neither(
    name: str, func: Any, store: Any, tmp_path: Path
) -> None:
    wiki = _wiki(tmp_path)
    with pytest.raises(TypeError, match="not both"):
        func(store, wiki_root=wiki)
    with pytest.raises(TypeError, match="a store is required"):
        func()


REPAIR_PASSES: list[Any] = [
    repair_tag_indent,
    repair_value_quoting,
    repair_trailing_prose,
    migrate_legacy_source_slugs,
    find_board_retellings,
    repair_dangling_fold_targets,
]


@pytest.mark.parametrize("func", REPAIR_PASSES, ids=[f.__name__ for f in REPAIR_PASSES])
def test_repair_family_takes_a_store_and_no_path_or_keyword(
    func: Any, store: Any, tmp_path: Path
) -> None:
    """The repair passes take the store alone (athenaeum#3919): a dry run over it reads the
    wiki, and neither the old keyword nor a bare path is accepted."""
    wiki = _wiki(tmp_path)
    func(store)
    with pytest.raises(TypeError):
        func(store, wiki_root=wiki)
    with pytest.raises(TypeError):
        func()


def test_a_bare_wiki_path_resolves_the_same_with_no_store_open(
    store: Any, tmp_path: Path
) -> None:
    wiki = _wiki(tmp_path)
    collisions = scan_name_collisions(wiki)
    assert [c.name for c in collisions] == ["Ada"]
    assert scan_fold_graph(store).pages_scanned == 4


def test_a_wiki_under_a_nonstandard_directory_of_an_open_store_still_reads(
    store: Any, tmp_path: Path
) -> None:
    """Store open at ``tmp_path``; the wiki sits at ``tmp_path/knowledge/wiki``."""
    (tmp_path / "knowledge").mkdir()
    wiki = _wiki(tmp_path / "knowledge")
    assert [c.name for c in scan_name_collisions(wiki)] == ["Ada"]


def test_fold_target_resolves_takes_a_store_or_the_old_keyword(store: Any, tmp_path: Path) -> None:
    wiki = _wiki(tmp_path)
    bare = wiki / "ada.md"
    assert fold_target_resolves(store, bare) is True
    assert fold_target_resolves(wiki_root=wiki, bare_path=bare) is True
    with pytest.raises(TypeError):
        fold_target_resolves(store)
    with pytest.raises(TypeError, match="a store is required"):
        fold_target_resolves(bare_path=bare)
    with pytest.raises(TypeError, match="not both"):
        fold_target_resolves(store, bare, wiki_root=wiki)


def test_uid_collisions_take_a_store(store: Any, tmp_path: Path) -> None:
    _wiki(tmp_path)
    by_store = scan_uid_collisions(store)
    assert [c.uid for c in by_store.collisions] == ["aaaa1111"]


def test_resolve_contacts_root_takes_a_store_or_the_old_keyword(store: Any, tmp_path: Path) -> None:
    assert resolve_contacts_root(store, None) is None
    assert resolve_contacts_root(knowledge_root=tmp_path, config=None) is None
    with pytest.raises(TypeError, match="not both"):
        resolve_contacts_root(store, None, knowledge_root=tmp_path)


def test_plan_contact_record_repair_takes_a_store_or_the_old_keyword(
    store: Any, tmp_path: Path
) -> None:
    _wiki(tmp_path)
    contacts = tmp_path / "contacts"
    contacts.mkdir()
    by_store = plan_contact_record_repair(store, contacts)
    assert plan_contact_record_repair(None, contacts, knowledge_root=tmp_path) == by_store
    assert plan_contact_record_repair(tmp_path, contacts) == by_store


def test_the_never_raising_wrappers_degrade_on_a_seam_refusal(tmp_path: Path) -> None:
    """With neither a store nor the keyword the wrappers log and return their error summary."""
    folded = fold_contact_records_after_merge(None, [("a", "b")])
    assert folded.errors and not folded.records_folded
    settled = settle_removed_uid_records_after_removal(
        None, "aaaa1111", successor_uid=None, reason="x"
    )
    assert settled.errors and not settled.records_retired


def test_find_fold_record_and_unfold_take_a_store_or_the_old_keyword(
    store: Any, tmp_path: Path
) -> None:
    wiki = _wiki(tmp_path)
    ledger = provenance.default_merge_provenance_path(wiki)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "v": 1,
        "ts": "2026-01-01T00:00:00Z",
        "merge_id": "m1",
        "write_kind": "fold-into-existing",
        "canonical_slug": "gone",
        "source_paths": ["src.md"],
        "auto_applied": False,
    }
    ledger.write_text(json.dumps(record) + "\n", encoding="utf-8")
    tomb = wiki / "src.md"
    assert find_fold_record(store, tomb, "gone") == record
    assert find_fold_record(wiki_root=wiki, tombstone_path=tomb, canonical_slug="gone") == record
    with pytest.raises(TypeError, match="not both"):
        find_fold_record(store, tomb, "gone", wiki_root=wiki)
    with pytest.raises(TypeError):
        find_fold_record(store)
    with pytest.raises(TypeError, match="a store is required"):
        unfold_page(tomb)
    with pytest.raises(TypeError, match="a store is required"):
        unsupersede_page(tomb)
    with pytest.raises(TypeError, match="not both"):
        unfold_page(tomb, store=store, wiki_root=wiki)
