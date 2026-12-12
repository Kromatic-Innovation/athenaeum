# SPDX-License-Identifier: Apache-2.0
"""The transitional ``as_store`` / ``as_ref`` helpers (athenaeum#3898)."""

from __future__ import annotations

from pathlib import Path

from athenaeum import storage
from athenaeum.storage import Ref, StorageFacade


def test_as_store_returns_a_facade_unchanged(store: StorageFacade) -> None:
    assert storage.as_store(store) is store


def test_as_store_of_a_root_is_facade_for_that_root(store: StorageFacade, tmp_path: Path) -> None:
    assert storage.as_store(tmp_path) is storage.facade_for(tmp_path)
    assert storage.as_store(str(tmp_path)) is store


def test_as_ref_returns_a_ref_unchanged(store: StorageFacade, tmp_path: Path) -> None:
    ref = store.ref_for_path(tmp_path / "wiki" / "a.md")
    assert storage.as_ref(store, ref) is ref


def test_as_ref_of_a_path_is_ref_for_path(store: StorageFacade, tmp_path: Path) -> None:
    path = tmp_path / "wiki" / "a.md"
    got = storage.as_ref(store, path)
    assert isinstance(got, Ref)
    assert got == store.ref_for_path(path)
    assert storage.as_ref(store, str(path)) == got
