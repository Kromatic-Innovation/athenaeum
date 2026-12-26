# SPDX-License-Identifier: Apache-2.0
"""The ``as_store`` / ``as_ref`` helpers (athenaeum#3898, athenaeum#3919)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.storage import StorageFacade


def test_as_store_returns_a_facade_unchanged(store: StorageFacade) -> None:
    assert storage.as_store(store) is store


@pytest.mark.parametrize("as_text", [False, True])
def test_as_store_refuses_a_path_and_names_the_replacement(
    store: StorageFacade, tmp_path: Path, as_text: bool
) -> None:
    """Even the root of an open store: a path is never looked up."""
    with pytest.raises(TypeError, match="facade_for") as raised:
        storage.as_store(str(tmp_path) if as_text else tmp_path)  # type: ignore[arg-type]
    assert "location_of" in str(raised.value)
    assert ("str" if as_text else type(tmp_path).__name__) in str(raised.value)


def test_as_store_refuses_nothing_at_all() -> None:
    with pytest.raises(TypeError, match="facade_for"):
        storage.as_store(None)  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["StoreArg", "resolve_store_arg", "legacy_path"])
def test_the_transitional_names_are_gone(name: str) -> None:
    assert not hasattr(storage, name)
    assert name not in storage.__all__


def test_as_ref_returns_a_ref_unchanged(store: StorageFacade, tmp_path: Path) -> None:
    ref = store.ref_for_path(tmp_path / "wiki" / "a.md")
    assert storage.as_ref(store, ref) is ref


@pytest.mark.parametrize("as_text", [False, True])
def test_as_ref_refuses_a_path_and_names_the_replacement(
    store: StorageFacade, tmp_path: Path, as_text: bool
) -> None:
    path = tmp_path / "wiki" / "a.md"
    with pytest.raises(TypeError, match="put_undo_for_path") as raised:
        storage.as_ref(store, str(path) if as_text else path)  # type: ignore[arg-type]
    assert "store.<namespace>.ref(name)" in str(raised.value)
