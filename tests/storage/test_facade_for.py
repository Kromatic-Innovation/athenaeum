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
    facade_mod._DESCRIBED.clear()
    yield
    facade_mod._RETAINED.clear()
    facade_mod._DESCRIBED.clear()


def kept_roots() -> set[str]:
    return {root for root, _fingerprint in facade_mod._RETAINED}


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
    assert len(facade_mod._RETAINED) == 8 and str(root) not in kept_roots()
    assert storage.facade_for(tmp_path / "k0", PLAIN) is first  # used again: now the newest
    storage.facade_for(tmp_path / "k8", PLAIN)
    assert len(facade_mod._RETAINED) == 8
    assert str(tmp_path / "k1") not in kept_roots()
    assert storage.facade_for(tmp_path / "k0", PLAIN) is first


def test_never_creates_a_missing_root(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    store = storage.facade_for(root, PLAIN)
    assert not root.exists()
    with storage.acting_as(storage.Caller.system("cli")):
        assert store.pages.list() == []
    assert not root.exists()


def test_a_live_facade_is_preferred_over_a_retained_one(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    kept = storage.facade_for(root, PLAIN)
    assert storage.facade_for(root, PLAIN) is kept
    own = storage.open_facade(PLAIN, root)
    assert storage.facade_for(root, PLAIN) is own  # the caller's own store wins
    assert storage.facade_for(root) is own
    link = tmp_path / "alias"
    link.symlink_to(root, target_is_directory=True)
    assert storage.facade_for(link, PLAIN) is own  # found by identity, any spelling
    del own
    gc.collect()
    assert storage.facade_for(root, PLAIN) is kept


def test_a_different_configuration_is_never_served_a_stale_facade(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    other: dict[str, Any] = {"storage": {"history": "none", "backend": "memory"}}
    first = storage.facade_for(root, PLAIN)
    second = storage.facade_for(root, other)
    assert second is not first
    assert storage.facade_for(root, dict(PLAIN)) is first  # equal configuration, same facade
    assert storage.facade_for(root, other) is second
    root.mkdir()
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n")
    loaded = storage.facade_for(root)
    assert storage.facade_for(root) is loaded
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n  backend: memory\n")
    assert storage.facade_for(root) is not loaded  # the file changed: a new facade


def test_a_denied_read_stays_denied_after_the_retained_facade_is_evicted(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "excluded").mkdir()
    (root / "wiki" / "a.md").write_bytes(b"a")
    (root / "excluded" / "s.md").write_bytes(b"secret")
    storage.facade_for(root, PLAIN)
    wiki, vault = storage.dir_view(root / "wiki"), storage.dir_view(root / "excluded")

    def check() -> None:
        with storage.acting_as(storage.Caller.system("serve")):  # no grant on the vault
            assert wiki.files.read("a.md") == b"a"
            with pytest.raises(storage.AccessDenied):
                vault.files.read("s.md")
            with pytest.raises(storage.AccessDenied):
                storage.dir_view(root).files.read("excluded/s.md")
        with storage.acting_as(storage.Caller.system("cli")):
            assert vault.files.read("s.md") == b"secret"

    check()
    for index in range(8):
        storage.facade_for(tmp_path / f"k{index}", PLAIN)
    gc.collect()
    assert str(root) not in kept_roots()
    check()  # evicted: the store is reopened, the view never becomes plain file access


def test_a_configuration_whose_keys_mix_types_opens_and_is_kept(tmp_path: Path) -> None:
    """YAML reads keys like ``yes`` or ``1`` as non-strings (athenaeum#3919).

    The retained-table fingerprint sorted the keys and raised ``TypeError`` on such a
    configuration; a non-string key must also stay distinct from its string spelling.
    """
    root = tmp_path / "knowledge"
    mixed: dict[Any, Any] = {"storage": {"history": "none"}, "extra": {True: "a", "b": 1}}
    spelled: dict[Any, Any] = {"storage": {"history": "none"}, "extra": {"True": "a", "b": 1}}
    first = storage.facade_for(root, mixed)
    assert storage.facade_for(root, mixed) is first
    assert storage.facade_for(root, spelled) is not first
