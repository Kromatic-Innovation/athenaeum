# SPDX-License-Identifier: Apache-2.0
"""The test-store helper opens a real store, not a detached one (athenaeum#4116).

``tests/store_support.py`` replaces ``as_store(<path>)`` and
``resolve_store_arg(<path>, kind).store`` in tests. The counter-example: a store it
opens is found by a path lookup of its root (``resolve_store_arg`` rule 2, the lookup
``facade_for`` also makes), and a detached store over the same directory is not.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from athenaeum.storage.transition import resolve_store_arg
from tests import store_support
from tests.store_support import StoreOpener, location_root, scratch_store


def _found_by_path(root: Path) -> storage.StorageFacade:
    """What a path lookup of *root* finds: ``resolve_store_arg`` rule 2."""
    return resolve_store_arg(root, "knowledge_root").store


def test_an_opened_store_is_found_by_a_path_lookup_and_a_detached_one_is_not(
    tmp_path: Path, open_test_store: StoreOpener
) -> None:
    root = tmp_path / "k"
    root.mkdir()

    # With no store open over it, the lookup hands back a fresh detached store each
    # time: registered nowhere, so the next lookup cannot find it.
    detached = _found_by_path(root)
    assert _found_by_path(root) is not detached

    opened = open_test_store(root)
    assert _found_by_path(root) is opened
    assert _found_by_path(root) is not detached
    assert storage.facade_for(root) is opened


def test_closing_the_store_unregisters_it(tmp_path: Path) -> None:
    with scratch_store(tmp_path) as opened:
        assert _found_by_path(tmp_path) is opened
    assert _found_by_path(tmp_path) is not opened


def test_the_fixture_closes_what_it_opened(tmp_path: Path) -> None:
    opener = StoreOpener()
    opened = opener(tmp_path)
    assert _found_by_path(tmp_path) is opened
    opener.close()
    assert _found_by_path(tmp_path) is not opened


def test_one_root_opens_one_store(tmp_path: Path, open_test_store: StoreOpener) -> None:
    assert open_test_store(tmp_path) is open_test_store(tmp_path)
    assert open_test_store(tmp_path) is open_test_store(tmp_path / "x" / "..")


@pytest.mark.parametrize(("name", "kind"), [("wiki", "wiki_root"), ("raw", "raw_root")])
def test_a_wiki_or_raw_directory_stands_for_the_default_location(
    tmp_path: Path, open_test_store: StoreOpener, name: str, kind: str
) -> None:
    directory = tmp_path / name
    resolved = open_test_store.for_directory(directory)

    assert resolved.store is open_test_store(tmp_path)
    assert resolved.location == DEFAULT_ADAPTER_NAME
    assert resolved.store.directory(name) == directory
    # The lookup the converted test used to make now finds this same store and location.
    assert resolve_store_arg(directory, kind) == resolved  # type: ignore[arg-type]


def test_any_other_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a wiki/ or raw/ directory"):
        location_root(tmp_path / "mywiki")


def test_opening_writes_only_the_surface_directory(tmp_path: Path) -> None:
    """What ``create=True`` writes into an empty root: ``excluded/``, and nothing else."""
    root = tmp_path / "k"
    root.mkdir()
    with scratch_store(root):
        assert sorted(p.name for p in root.iterdir()) == ["excluded"]
        assert list((root / "excluded").iterdir()) == []


def test_the_module_helper_opens_a_registered_store(tmp_path: Path) -> None:
    opened = store_support.open_test_store(tmp_path)
    try:
        assert _found_by_path(tmp_path) is opened
    finally:
        storage.close_facade(opened)
