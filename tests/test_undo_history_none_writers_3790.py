# SPDX-License-Identifier: Apache-2.0
"""History-less stores keep an undo copy for every writer that replaces or deletes pages
(athenaeum#3790).

Each test runs a REAL writer against a store with no git repository anywhere above it and
asserts the pre-image is restorable byte for byte.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum.dedupe import find_duplicate_persons, merge_duplicate_persons
from athenaeum.librarian import (
    ProcessingResult,
    _apply_tier3_results,
    _write_page_text,
    tier0_do_not_email_mark,
)
from athenaeum.models import RawFile
from athenaeum.pending_merges import parse_pending_merges, resolve_merge, write_pending_merge
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import load_entity_index, resolve_store_arg
from athenaeum.storage.facade import StorageFacade, open_store
from athenaeum.storage.undo import read_undo, restore_undo
from tests.storage.facade_support import _store_locations  # noqa: F401

CONFIG: dict[str, Any] = {"storage": {"history": "none"}}


@pytest.fixture(autouse=True)
def _owner() -> Iterator[None]:
    with acting_as(Caller.system("cli")):
        yield


def _cache() -> Path:
    return Path(os.environ["ATHENAEUM_CACHE_DIR"])


def _open(tmp_path: Path) -> tuple[StorageFacade, Path]:
    root = tmp_path / "knowledge"
    store = open_store(CONFIG, root, create=True, cache_dir=_cache())
    wiki = root / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    assert not any((p / ".git").exists() for p in (root, *root.parents))
    return store, wiki


def _entries_for(path: Path) -> list[tuple[str, dict[str, Any], bytes]]:
    found = []
    for entry in sorted((_cache() / "undo").glob("*.undo")):
        head, _, body = entry.read_bytes().partition(b"\n")
        header = json.loads(head)
        if header.get("path") == str(path):
            found.append((entry.stem, header, body))
    return found


def _assert_restorable(store: StorageFacade, path: Path, old: bytes) -> None:
    """Some undo entry for *path* holds *old*; restoring it puts *old* back exactly."""
    matching = [uid for uid, _h, body in _entries_for(path) if body == old]
    assert matching, f"no undo entry for {path} holds the pre-image"
    assert read_undo(matching[0], cache_dir=_cache()) == old
    if path.exists():
        path.write_bytes(b"clobbered\n")
    restore_undo(store, matching[0], cache_dir=_cache())
    assert path.read_bytes() == old


def _page(wiki: Path, name: str, text: str) -> tuple[Path, bytes]:
    path = wiki / name
    data = text.encode("utf-8")
    path.write_bytes(data)
    return path, data


def _raw(tmp_path: Path, text: str, content_reader: Any) -> RawFile:
    raw_dir = tmp_path / "knowledge" / "raw" / "src"
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / "note.md"
    path.write_text(text, encoding="utf-8")
    return RawFile(path=path, source="src", timestamp="", uuid8="", reader=content_reader)


PERSON = (
    "---\nuid: dddd4444\ntype: person\nname: fixture-optout@example.com\n"
    "memory_class: entity\naccess: personal\ncreated: '2026-08-20'\n"
    "updated: '2026-08-20'\n---\n\n# Fixture\n\nBody.\n"
)


def test_tier0_update_files_restorable_undo(tmp_path: Path) -> None:
    store, wiki = _open(tmp_path)
    page, old = _page(wiki, "dddd4444-fixture-optout-example.md", PERSON)
    raw = _raw(
        tmp_path,
        "---\nobserved_at: 2026-08-25\nsource: agent-observed:test:x\n---\n\n"
        "Do not email fixture-optout@example.com. Reported by an operator.\n",
        store.content_reader(),
    )
    out = tier0_do_not_email_mark(
        raw, load_entity_index(wiki, reader=store.content_reader()), store
    )
    assert out is not None and out[1] is True
    assert page.read_bytes() != old  # the writer really replaced the page
    _assert_restorable(store, page, old)


def test_tier3_merge_update_files_restorable_undo(tmp_path: Path) -> None:
    store, wiki = _open(tmp_path)
    page, old = _page(
        wiki,
        "a1b2c3d4-acme-corp.md",
        "---\nuid: a1b2c3d4\ntype: company\nname: Acme Corp\n---\n\nbody\n",
    )
    index = load_entity_index(wiki, reader=store.content_reader())
    raw = _raw(tmp_path, "Acme Corp note.", store.content_reader())
    _apply_tier3_results(
        ProcessingResult(raw_file=raw),
        new_entities=[],
        pending_updates=[
            (page, "---\nuid: a1b2c3d4\ntype: company\nname: Acme Corp\n---\n\nnew body\n")
        ],
        updated_uids=["a1b2c3d4"],
        escalations=[],
        store=wiki,
        index=index,
        config=None,
    )
    assert b"new body" in page.read_bytes()
    _assert_restorable(store, page, old)


def test_write_page_text_files_restorable_undo(tmp_path: Path) -> None:
    # The function both tier-0 and tier-3 page updates go through.
    store, wiki = _open(tmp_path)
    page, old = _page(wiki, "p.md", "---\nname: P\n---\nold\n")
    _write_page_text(page, "---\nname: P\n---\nnew\n")
    assert page.read_bytes() != old
    _assert_restorable(store, page, old)


def _person(wiki: Path, uid: str, name: str, apollo: str) -> tuple[Path, bytes]:
    return _page(
        wiki,
        f"{uid}-{name.lower().replace(' ', '-')}.md",
        f"---\nuid: {uid}\ntype: person\nname: {name}\napollo_id: {apollo}\n---\n\n"
        f"Body for {name}.\n",
    )


def test_dedupe_files_canonical_and_absorbed_undo(tmp_path: Path) -> None:
    store, wiki = _open(tmp_path)
    p1, old1 = _person(wiki, "aaaa1111", "Jane Doe", "ap1")
    p2, old2 = _person(wiki, "bbbb2222", "Jane Doe", "ap1")
    pairs = find_duplicate_persons(resolve_store_arg(wiki, "wiki_root").store)
    assert len(pairs) == 1
    report = merge_duplicate_persons(
        pairs, apply=True, store=resolve_store_arg(wiki, "wiki_root").store
    )
    assert report.merged == 1
    survivors = [p for p in (p1, p2) if p.exists()]
    gone = [p for p in (p1, p2) if not p.exists()]
    assert len(survivors) == 1 and len(gone) == 1
    olds = {p1: old1, p2: old2}
    _assert_restorable(store, survivors[0], olds[survivors[0]])  # overwritten canonical
    _assert_restorable(store, gone[0], olds[gone[0]])  # deleted absorbed page


def test_resolve_merge_fold_without_git_files_undo(tmp_path: Path) -> None:
    store, wiki = _open(tmp_path)
    target, old_target = _page(
        wiki, "canonical.md", "---\nname: Canonical\ntype: concept\n---\nOLD BODY\n"
    )
    src, old_src = _page(wiki, "old-a.md", "---\nname: Old A\ntype: concept\n---\na body\n")
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Canonical",
        sources=[str(src)],
        rationale="r",
        draft_merged_body="MERGED BODY\n",
        confidence=0.9,
        write_kind="fold-into-existing",
    )
    pm_id = parse_pending_merges(merges)[0].id
    result = resolve_merge(
        merges, pm_id, "approve", store=resolve_store_arg(wiki, "wiki_root").store
    )
    assert result.get("error_code") != "no_git_repo"
    assert result["ok"] is True, result
    assert b"MERGED BODY" in target.read_bytes()
    assert target.read_bytes() != old_target
    _assert_restorable(store, target, old_target)
    # The source was tombstoned (or removed); its original body is restorable too.
    assert src.read_bytes() != old_src if src.exists() else True
    _assert_restorable(store, src, old_src)
