# SPDX-License-Identifier: Apache-2.0
"""``storage.facade_for``: the facade of a knowledge root (athenaeum#3517)."""

from __future__ import annotations

import gc
import weakref
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.storage import facade as facade_mod
from tests.storage.facade_support import _store_locations  # noqa: F401

PLAIN: dict[str, Any] = {"storage": {"history": "none"}}


@pytest.fixture(autouse=True)
def _empty_table() -> Any:
    facade_mod._RETAINED.clear()
    yield
    facade_mod._RETAINED.clear()


def test_returns_the_live_facade(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    live = storage.open_facade(PLAIN, root, create=True)
    assert storage.facade_for(root) is live
    assert storage.facade_for(str(root)) is live
    assert storage.facade_for(root / ".." / "knowledge", PLAIN) is live  # matched as text
    assert len(facade_mod._RETAINED) == 0  # a live one is not retained again
    # a surface inside the root is not the knowledge root
    other = storage.facade_for(root / "wiki", PLAIN)
    assert other is not live


def test_opens_and_retains_when_none_is_live(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n")
    opened = storage.facade_for(root)  # the config is loaded from the root
    assert isinstance(opened, storage.StorageFacade)
    assert opened.capabilities("wiki-markdown-embedded").directories
    ref = weakref.ref(opened)
    del opened
    gc.collect()
    assert ref() is not None and storage.facade_for(root) is ref()  # kept alive, and reused

    # at most eight, least recently used dropped
    first = storage.facade_for(tmp_path / "k0", PLAIN)
    for index in range(1, 8):
        storage.facade_for(tmp_path / f"k{index}", PLAIN)
    assert len(facade_mod._RETAINED) == 8 and str(root) not in facade_mod._RETAINED
    assert storage.facade_for(tmp_path / "k0", PLAIN) is first  # used again: now the newest
    storage.facade_for(tmp_path / "k8", PLAIN)
    assert len(facade_mod._RETAINED) == 8
    assert str(tmp_path / "k1") not in facade_mod._RETAINED
    assert storage.facade_for(tmp_path / "k0", PLAIN) is first


def test_never_creates_a_missing_root(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    store = storage.facade_for(root, PLAIN)
    assert not root.exists()
    with storage.acting_as(storage.Caller.system("cli")):
        assert store.pages.list() == []
    assert not root.exists()
