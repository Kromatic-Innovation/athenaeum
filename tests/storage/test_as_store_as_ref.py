# SPDX-License-Identifier: Apache-2.0
"""The ``as_store`` / ``as_ref`` helpers (athenaeum#3898, athenaeum#3919)."""

from __future__ import annotations

from pathlib import Path

import pytest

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


@pytest.mark.parametrize("as_text", [False, True])
def test_as_ref_refuses_a_path_and_names_the_replacement(
    store: StorageFacade, tmp_path: Path, as_text: bool
) -> None:
    path = tmp_path / "wiki" / "a.md"
    with pytest.raises(TypeError, match="put_undo_for_path") as raised:
        storage.as_ref(store, str(path) if as_text else path)  # type: ignore[arg-type]
    assert "store.<namespace>.ref(name)" in str(raised.value)
