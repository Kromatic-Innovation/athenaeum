# SPDX-License-Identifier: Apache-2.0
"""What the storage package answers about a location kept in memory (athenaeum#3221)."""

from __future__ import annotations

import gc
import logging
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
    facade_for,
    load_config,
    local,
    open_facade,
    open_history_store,
    open_store,
    resolve_indexed_surfaces,
)
from athenaeum.storage.backend import NotFoundError
from athenaeum.storage.filestore import UnknownSurfaceError
from athenaeum.storage.lease import lease_key
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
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


def _empty_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "starts empty" in r.getMessage()]


@pytest.fixture
def opened(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    caplog.set_level(logging.WARNING)
    with acting_as(caller()):
        yield


def test_reopening_a_root_whose_memory_store_held_data_warns_once(
    opened: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "held"
    first = open_facade(memory_config(), root)
    first.pages.put("a.md", b"one")
    second = open_facade(memory_config(), root)
    del first
    gc.collect()
    third = open_facade(memory_config(), root)
    assert third.pages.read("a.md") == b"one"
    assert _empty_warnings(caplog) == []  # a store on the root was alive all along
    del second, third
    gc.collect()
    store = open_facade(memory_config(), root)
    with pytest.raises(NotFoundError):
        store.pages.read("a.md")
    (message,) = _empty_warnings(caplog)
    assert str(root) in message
    # Said once: neither a store beside this one nor the one after it, which lost nothing.
    beside = open_facade(memory_config(), root)
    del store, beside
    gc.collect()
    open_facade(memory_config(), root)
    assert len(_empty_warnings(caplog)) == 1


def test_reopening_through_facade_for_or_a_link_to_the_root_warns(
    opened: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "held"
    root.mkdir()
    (tmp_path / "link").symlink_to(root)
    open_facade(memory_config(), root).pages.put("a.md", b"one")
    gc.collect()
    kept = facade_for(tmp_path / "link", memory_config())
    (message,) = _empty_warnings(caplog)
    assert str(tmp_path / "link") in message
    assert facade_for(root, memory_config()) is kept
    assert len(_empty_warnings(caplog)) == 1


def test_a_closed_store_somebody_still_holds_has_ended_too(
    opened: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = open_facade(memory_config(), tmp_path / "held")
    first.pages.put("a.md", b"one")
    close_facade(first)
    open_facade(memory_config(), tmp_path / "held")
    assert len(_empty_warnings(caplog)) == 1


def test_a_surface_in_memory_beside_a_store_on_disk_warns(
    opened: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "mixed"
    first = open_facade(MIXED, root, create=True)
    dir_view(root / "notes").files.put("x.md", b"kept", expect=None)
    del first
    gc.collect()
    open_facade(MIXED, root)
    (message,) = _empty_warnings(caplog)
    assert str(root) in message and "notes" in message


def test_reopening_a_root_that_held_no_data_is_silent(
    opened: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "empty"
    first = open_facade(memory_config(), root)
    # A lease leaves a record of its own behind, which is no data of the user's.
    first._locations[DEFAULT_ADAPTER_NAME].backend.put(lease_key("run"), b"{}")
    del first
    gc.collect()
    open_facade(memory_config(), root)
    # Nor does another root's data count.
    open_facade(memory_config(), tmp_path / "other").pages.put("a.md", b"one")
    gc.collect()
    open_facade(memory_config(), root)
    assert _empty_warnings(caplog) == []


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
