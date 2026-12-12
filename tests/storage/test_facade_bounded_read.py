# SPDX-License-Identifier: Apache-2.0
"""``StorageFacade.read(max_bytes=)``: the bound reaches the backend (athenaeum#3486)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import StorageFacade
from tests.storage.facade_support import _store_locations, as_owner, facade  # noqa: F401

pytestmark = pytest.mark.usefixtures("as_owner")


def test_a_bounded_facade_read_returns_the_leading_bytes(store: StorageFacade) -> None:
    store.pages.put("a.md", b"0123456789")
    ref = store.pages.ref("a.md")
    assert store.read(ref, max_bytes=4) == b"0123"
    assert store.read(ref, max_bytes=100) == b"0123456789"
    assert store.read(ref) == b"0123456789"


def test_the_bound_is_applied_by_the_backend_not_after_a_full_read(tmp_path: Path) -> None:
    store = facade(tmp_path)
    store.pages.put("a.md", b"0123456789")
    ref = store.pages.ref("a.md")
    location, _key = store._plan("read", ref, None)[1][0]  # type: ignore[index]
    backend = store._locations[location].backend
    asked: list[Any] = []
    real = backend.read

    def spy(key: Any, **kwargs: Any) -> bytes:
        asked.append(kwargs.get("max_bytes"))
        return real(key, **kwargs)

    backend.read = spy  # type: ignore[method-assign]
    store.read(ref, max_bytes=3)
    assert asked == [3]


def test_an_unbounded_read_calls_a_backend_without_the_keyword(tmp_path: Path) -> None:
    """A backend written before the bound existed still serves an unbounded read."""
    store = facade(tmp_path)
    store.pages.put("a.md", b"abc")
    ref = store.pages.ref("a.md")
    location, _key = store._plan("read", ref, None)[1][0]  # type: ignore[index]
    backend = store._locations[location].backend
    real = backend.read

    def old_style(key: Any) -> bytes:
        return real(key)

    backend.read = old_style  # type: ignore[method-assign]
    assert store.read(ref) == b"abc"
