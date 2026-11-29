# SPDX-License-Identifier: Apache-2.0
"""``place_file``: an operator-named file placed through the store that owns its
path, or through ``local.export`` when no store does (athenaeum#3470)."""

from __future__ import annotations

import gc
import os
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import local
from athenaeum.storage.local import LocalRefusal
from tests.storage.facade_support import _store_locations, as_owner, facade  # noqa: F401

pytestmark = pytest.mark.usefixtures("as_owner")


@pytest.fixture
def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    return facade(tmp_path)


def test_it_is_part_of_the_storage_surface() -> None:
    assert storage.place_file is facade_mod.place_file
    assert "place_file" in storage.__all__


def test_inside_a_store_a_new_file_is_written_through_the_facade(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    target = tmp_path / "knowledge" / "wiki" / "a.md"
    assert storage.place_file(target, b"one") == "written"
    assert store.pages.read("a.md") == b"one"
    assert target.read_bytes() == b"one"


def test_inside_a_store_an_existing_file_is_skipped_and_kept(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    target = tmp_path / "knowledge" / "wiki" / "a.md"
    storage.place_file(target, b"one")
    assert storage.place_file(target, b"two") == "skipped"
    assert target.read_bytes() == b"one"


def test_inside_a_store_overwrite_replaces_the_file(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    target = tmp_path / "knowledge" / "wiki" / "a.md"
    storage.place_file(target, b"one")
    assert storage.place_file(target, b"two", overwrite=True) == "written"
    assert store.pages.read("a.md") == b"two"


def test_the_longest_root_owns_a_surface_inside_the_knowledge_root(tmp_path: Path) -> None:
    config = {
        "storage": {
            "history": "none",
            "adapters": {"mount": {"backend": "files", "surface_root": "m", "corpus_policy": {}}},
        }
    }
    store = facade(tmp_path, config)
    assert storage.place_file(tmp_path / "knowledge" / "m" / "p.md", b"x") == "written"
    assert store.pages.read("p.md", location="mount") == b"x"


def test_the_classification_never_touches_the_filesystem(
    store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    target = os.fspath(tmp_path / "knowledge") + "/wiki/./sub/../a.md"

    def boom(*a: object, **k: object) -> None:
        raise AssertionError("the filesystem was touched to classify")

    monkeypatch.setattr(os.path, "realpath", boom)
    monkeypatch.setattr(Path, "resolve", boom)
    assert facade_mod._owning_facade(os.path.normpath(target)) is store


def test_outside_every_store_the_file_is_exported(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    target = tmp_path / "elsewhere" / "deep" / "out.txt"
    assert storage.place_file(target, b"one") == "written"
    assert target.read_bytes() == b"one"


def test_outside_every_store_an_existing_file_is_skipped_unless_overwriting(
    store,
    tmp_path: Path,  # type: ignore[no-untyped-def]
) -> None:
    target = tmp_path / "out.txt"
    target.write_bytes(b"mine")
    assert storage.place_file(target, b"theirs") == "skipped"
    assert target.read_bytes() == b"mine"
    assert storage.place_file(target, b"theirs", overwrite=True) == "written"
    assert target.read_bytes() == b"theirs"


def test_a_sibling_directory_sharing_a_root_prefix_is_outside(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    target = tmp_path / "knowledge-notes" / "a.md"
    assert storage.place_file(target, b"x") == "written"
    assert target.read_bytes() == b"x"


def test_a_path_a_store_owns_but_no_namespace_maps_is_refused(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    target = tmp_path / "knowledge" / "nope" / "a.md"
    with pytest.raises(ValueError, match="no namespace"):
        storage.place_file(target, b"x")
    assert not target.exists()


def test_the_store_root_itself_is_refused(store, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(LocalRefusal):
        storage.place_file(tmp_path / "knowledge", b"x", overwrite=True)


def test_a_store_location_no_open_facade_describes_is_refused_not_skipped(tmp_path: Path) -> None:
    held = tmp_path / "held"
    held.mkdir()
    (held / "a.md").write_bytes(b"x")
    local.register_store_location(held)
    with pytest.raises(LocalRefusal):
        storage.place_file(held / "a.md", b"y")
    with pytest.raises(LocalRefusal):
        storage.place_file(held / "new.md", b"y", overwrite=True)
    assert (held / "a.md").read_bytes() == b"x"


def test_a_dropped_facade_stops_owning_its_paths(tmp_path: Path) -> None:
    store = facade(tmp_path)
    target = tmp_path / "knowledge" / "wiki" / "a.md"
    assert facade_mod._owning_facade(os.fspath(target)) is store
    del store
    gc.collect()
    assert facade_mod._owning_facade(os.fspath(target)) is None


def test_the_facade_authorization_is_not_bypassed(tmp_path: Path) -> None:
    facade(tmp_path, require_caller=True)
    target = tmp_path / "knowledge" / "wiki" / "a.md"
    with acting_as(None), pytest.raises(facade_mod.NoCallerError):
        storage.place_file(target, b"x")
    assert not target.exists()
    with acting_as(Caller.system("cli")):
        assert storage.place_file(target, b"x") == "written"
