# SPDX-License-Identifier: Apache-2.0
"""The test-store helpers (athenaeum#4116, athenaeum#3919).

``open_test_store`` opens a real, registered store: a path lookup of its root
(``facade_for``) finds it. ``unopened_store`` is the counter-example, a store over the
same directory that no lookup finds.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME
from tests import store_support
from tests.store_support import (
    StoreOpener,
    _live_store_over,
    location_root,
    scratch_store,
    unopened_store,
)


def test_an_opened_store_is_found_by_a_path_lookup_and_an_unopened_one_is_not(
    tmp_path: Path, open_test_store: StoreOpener
) -> None:
    root = tmp_path / "k"
    root.mkdir()

    unopened = unopened_store(root)
    assert _live_store_over(root) is None
    assert unopened.directory("wiki") == root / "wiki"

    opened = open_test_store(root)
    assert _live_store_over(root) is opened
    assert storage.facade_for(root) is opened


def test_closing_the_store_unregisters_it(tmp_path: Path) -> None:
    with scratch_store(tmp_path) as opened:
        assert _live_store_over(tmp_path) is opened
    assert _live_store_over(tmp_path) is not opened


def test_the_fixture_closes_what_it_opened(tmp_path: Path) -> None:
    opener = StoreOpener()
    opened = opener(tmp_path)
    assert _live_store_over(tmp_path) is opened
    opener.close()
    assert _live_store_over(tmp_path) is not opened


def test_one_root_opens_one_store(tmp_path: Path, open_test_store: StoreOpener) -> None:
    assert open_test_store(tmp_path) is open_test_store(tmp_path)
    assert open_test_store(tmp_path) is open_test_store(tmp_path / "x" / "..")


@pytest.mark.parametrize("name", ["wiki", "raw"])
def test_a_wiki_or_raw_directory_stands_for_the_default_location(
    tmp_path: Path, open_test_store: StoreOpener, name: str
) -> None:
    directory = tmp_path / name
    resolved = open_test_store.for_directory(directory)

    assert resolved.store is open_test_store(tmp_path)
    assert resolved.location == DEFAULT_ADAPTER_NAME
    assert resolved.store.directory(name) == directory
    assert storage.location_of(resolved.store, directory, name) == resolved.location  # type: ignore[arg-type]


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
        assert _live_store_over(tmp_path) is opened
    finally:
        storage.close_facade(opened)
