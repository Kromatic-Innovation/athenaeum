# SPDX-License-Identifier: Apache-2.0
"""What the storage package answers about a location kept in memory (athenaeum#3221)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import acting_as
from athenaeum.storage import (
    ScanStore,
    StoreKey,
    close_facade,
    dir_view,
    load_config,
    local,
    open_facade,
    open_history_store,
    open_store,
    resolve_indexed_surfaces,
)
from athenaeum.storage.filestore import UnknownSurfaceError
from tests.storage_wave.support import memory_config
from tests.storage_wave.support import test_caller as caller

NOTES = {
    "backend": "memory",
    "surface_root": "notes",
    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": False},
}
MIXED: dict[str, Any] = {"storage": {"history": "none", "adapters": {"notes": NOTES}}}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Any]:
    with acting_as(caller()):
        opened = open_facade(memory_config(), tmp_path / "held", create=True)
        yield opened
        close_facade(opened)


@pytest.fixture
def mixed(tmp_path: Path) -> Iterator[Any]:
    root = tmp_path / "mixed"
    (root / "wiki").mkdir(parents=True)
    with acting_as(caller()):
        opened = open_facade(MIXED, root, create=True)
        yield opened
        close_facade(opened)


def test_probe_sees_files_and_folders_in_memory(store: Any, tmp_path: Path) -> None:
    store.pages.put("a.md", b"one")
    wiki = store.directory("wiki")
    page = local.probe(wiki / "a.md")
    assert page.is_file and page.size == 3 and page.mtime_ns
    folder = local.probe(wiki, listable=True)
    assert folder.is_dir and folder.listable
    assert not local.probe(wiki / "gone.md").exists
    assert not local.probe(tmp_path / "elsewhere").exists
    assert not wiki.exists()


def test_probe_tells_two_states_of_a_file_apart(store: Any) -> None:
    store.pages.put("a.md", b"one")
    page = store.directory("wiki") / "a.md"
    before = local.probe(page)
    store.pages.put("a.md", b"two")
    assert local.probe(page).ino != before.ino


def test_tree_stamp_follows_what_is_in_memory(store: Any) -> None:
    wiki = store.directory("wiki")
    store.pages.put("a.md", b"one")
    first = local.tree_stamp(wiki)
    assert first and local.tree_stamp(wiki) == first
    store.pages.put("a.md", b"two")
    second = local.tree_stamp(wiki)
    store.pages.put("b.md", b"two")
    assert len({first, second, local.tree_stamp(wiki)}) == 3


def test_config_of_a_root_in_memory_is_the_live_stores(store: Any, tmp_path: Path) -> None:
    root = tmp_path / "held"
    held = load_config(root)
    assert held["storage"]["backend"] == "memory"
    held["storage"]["backend"] = "files"
    assert load_config(root)["storage"]["backend"] == "memory"
    close_facade(store)
    assert "backend" not in load_config(root).get("storage", {})


def test_a_second_store_on_the_root_sees_the_first_ones_content(
    mixed: Any, tmp_path: Path
) -> None:
    notes = tmp_path / "mixed" / "notes"
    again = open_facade(MIXED, tmp_path / "mixed")
    dir_view(notes).files.put("x.md", b"kept", expect=None)
    close_facade(again)
    assert dir_view(notes).files.read("x.md") == b"kept"
    assert not notes.exists()
    other = open_facade(MIXED, tmp_path / "other", create=True)
    assert dir_view(tmp_path / "other" / "notes").files.read("x.md") is None
    close_facade(other)


def test_an_indexed_surface_in_memory_is_scanned(mixed: Any, tmp_path: Path) -> None:
    root = tmp_path / "mixed"
    notes = root / "notes"
    dir_view(notes).files.put("deep/n.md", b"note", expect=None)
    mixed.pages.put("p.md", b"page")
    assert [s.prefix for s in resolve_indexed_surfaces(root, MIXED, indexed_roots=[])] == ["notes"]
    scan = ScanStore(root / "wiki", {"wiki": root / "wiki", "extra0": notes})
    on_disk, held = StoreKey("wiki", "p.md"), StoreKey("extra0", "deep/n.md")
    (listed,) = scan.iter_meta("extra0")
    assert listed.key == held and scan.meta_of(held) == listed
    assert [m.key for m in scan.iter_meta("wiki")] == [on_disk]
    assert scan.meta_of(StoreKey("extra0", "gone.md")) is None
    wanted = [on_disk, held, StoreKey("extra0", "gone.md")]
    assert scan.read_many(wanted) == {on_disk: b"page", held: b"note"}


def test_history_store_leaves_out_what_is_in_memory(tmp_path: Path) -> None:
    memory = open_history_store(memory_config(), tmp_path / "none")
    assert not memory.capabilities.versioned
    with pytest.raises(UnknownSurfaceError):
        memory.read(StoreKey("wiki", "a.md"))
    part = open_history_store(MIXED, tmp_path)
    with pytest.raises(UnknownSurfaceError):
        part.read(StoreKey("notes", "a.md"))
    plain = {"storage": {"history": "none"}}
    assert (
        open_history_store(plain, tmp_path).capabilities == open_store(plain, tmp_path).capabilities
    )
