# SPDX-License-Identifier: Apache-2.0
"""``StorageFacade.directory``: the folder of a location (athenaeum#3919).

The method replaced the transitional ``storage.legacy_path`` for code that still needs a
file path. ``legacy_path`` is deleted (athenaeum#3919); its body is kept below, frozen, as
the oracle: for every kind of
location a converted caller can hold (the knowledge root, the default wiki and raw, a
surface on disk, a surface and a main store kept in memory, and both shapes of detached
store), the two give the same path, so a caller moved from one to the other keeps its
behaviour and never branches on what kind of store it holds.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.storage import DEFAULT_ADAPTER_NAME, Resolved
from athenaeum.storage import facade as facade_mod
from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT
from tests.storage.facade_support import VAULT_CONFIG
from tests.storage.facade_support import facade as open_test_facade

PLAIN: dict[str, Any] = {"storage": {"history": "none"}}
KINDS = (("knowledge_root", None), ("wiki_root", "wiki"), ("raw_root", "raw"))


@pytest.fixture(autouse=True)
def _as_owner() -> Iterator[None]:
    facade_mod._RETAINED.clear()
    with storage.acting_as(storage.Caller.system("cli")):
        yield
    facade_mod._RETAINED.clear()


def _knowledge(root: Path) -> Path:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    (root / "raw").mkdir(exist_ok=True)
    (root / "wiki" / "a.md").write_bytes(b"a")
    (root / "raw" / "r.md").write_bytes(b"r")
    return root


def _live_default(tmp_path: Path) -> tuple[storage.StorageFacade, str | None]:
    return storage.open_facade(PLAIN, _knowledge(tmp_path / "k")), None


def _live_default_named(tmp_path: Path) -> tuple[storage.StorageFacade, str | None]:
    return storage.open_facade(PLAIN, _knowledge(tmp_path / "k")), DEFAULT_ADAPTER_NAME


def _surface_on_disk(tmp_path: Path) -> tuple[storage.StorageFacade, str | None]:
    root = _knowledge(tmp_path / "k")
    (root / "excluded").mkdir()
    (root / "excluded" / "s.md").write_bytes(b"s")
    store = storage.open_facade(PLAIN, root)
    location = storage.resolve_store_arg(root / "excluded", "wiki_root").location
    assert location not in (None, DEFAULT_ADAPTER_NAME)
    return store, location


def _surface_in_memory(tmp_path: Path) -> tuple[storage.StorageFacade, str | None]:
    store = open_test_facade(tmp_path, VAULT_CONFIG)
    assert store._locations["vault"].root is None
    return store, "vault"


def _main_store_in_memory(tmp_path: Path) -> tuple[storage.StorageFacade, str | None]:
    config = {"storage": {"history": "none", "backend": "memory"}}
    store = storage.open_facade(config, tmp_path / "k")
    assert store._locations[DEFAULT_ADAPTER_NAME].root is None
    return store, None


def _detached_over_a_directory(tmp_path: Path) -> tuple[storage.StorageFacade, str | None]:
    (tmp_path / "x.md").write_bytes(b"x")
    resolved = storage.resolve_store_arg(tmp_path, "wiki_root")
    assert resolved.store._detached is not None
    return resolved


def _detached_over_a_raw_directory(tmp_path: Path) -> tuple[storage.StorageFacade, str | None]:
    (tmp_path / "item.md").write_bytes(b"i")
    return storage.resolve_store_arg(tmp_path, "raw_root")


def _detached_over_a_knowledge_root(
    tmp_path: Path,
) -> tuple[storage.StorageFacade, str | None]:
    resolved = storage.resolve_store_arg(_knowledge(tmp_path / "k"), "knowledge_root")
    assert resolved.store._detached is not None
    return resolved


def _legacy_path(resolved: Resolved, kind: str) -> Path:
    """The deleted ``storage.legacy_path``, frozen as it was, as the oracle below."""
    store, location = resolved
    root = store._knowledge_root
    subdir = {"wiki_root": "wiki", "raw_root": "raw"}
    if kind == "knowledge_root":
        return Path(root)
    if store._detached is not None:
        if store._locations[DEFAULT_ADAPTER_NAME].layout is KNOWLEDGE_ROOT_LAYOUT:
            return Path(root) / subdir[kind]
        return Path(root)
    if location is not None and location != DEFAULT_ADAPTER_NAME:
        loc = store._locations[location]
        return Path(loc.root if loc.root is not None else str(loc.token))
    return Path(root) / subdir[kind]


SHAPES: dict[str, Callable[[Path], tuple[storage.StorageFacade, str | None]]] = {
    "live-default": _live_default,
    "live-default-named": _live_default_named,
    "surface-on-disk": _surface_on_disk,
    "surface-in-memory": _surface_in_memory,
    "main-store-in-memory": _main_store_in_memory,
    "detached-directory": _detached_over_a_directory,
    "detached-raw-directory": _detached_over_a_raw_directory,
    "detached-knowledge-root": _detached_over_a_knowledge_root,
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
@pytest.mark.parametrize("kind,namespace", KINDS)
def test_directory_is_the_path_legacy_path_gives(
    tmp_path: Path, shape: str, kind: Any, namespace: Any
) -> None:
    """For every location kind, ``store.directory`` equals ``legacy_path`` exactly."""
    store, location = SHAPES[shape](tmp_path)
    oracle = _legacy_path(Resolved(store, location), kind)
    # legacy_path ignores the location for the whole store; directory() takes none.
    got = store.directory(namespace, location=None if namespace is None else location)
    assert isinstance(got, Path)
    assert os.fspath(got) == os.fspath(oracle)


def test_the_shapes_cover_every_answer_legacy_path_can_give(tmp_path: Path) -> None:
    """Negative control on the matrix: each branch of the oracle is reached by some row."""
    answers = set()
    for i, make in enumerate(SHAPES.values()):
        (tmp_path / str(i)).mkdir()
        store, location = make(tmp_path / str(i))
        root = Path(store._knowledge_root)
        got = store.directory("wiki", location=location)
        if location not in (None, DEFAULT_ADAPTER_NAME) and store._detached is None:
            answers.add("surface-token" if store._locations[location].root is None else "surface")
        elif got == root:
            answers.add("detached-root")
        elif got == root / "wiki":
            answers.add("root-subdir")
    assert answers == {"surface", "surface-token", "detached-root", "root-subdir"}


def test_directory_refuses_what_it_cannot_answer(tmp_path: Path) -> None:
    store, _ = _live_default(tmp_path)
    with pytest.raises(ValueError, match="namespace must be"):
        store.directory("pages")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="pass namespace too"):
        store.directory(location=DEFAULT_ADAPTER_NAME)
    with pytest.raises(ValueError, match="no location 'nowhere'"):
        store.directory("wiki", location="nowhere")
