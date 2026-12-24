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


# ---------------------------------------------------------------------------
# location_of (athenaeum#3919): a folder the user names -> a location of an open store


def _location_store(root: Path) -> storage.StorageFacade:
    for name in ("wiki", "raw", "excluded", "mywiki"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "wiki" / "inner").mkdir()
    return storage.open_facade(PLAIN, root)


@pytest.mark.parametrize("namespace", ["wiki", "raw"])
def test_location_of_the_default_folder_is_the_default_location(
    tmp_path: Path, namespace: Any
) -> None:
    root = tmp_path / "kb"
    store = _location_store(root)
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    for spelling in (root / namespace, link / namespace, f"{root}/./{namespace}"):
        assert storage.location_of(store, spelling, namespace) == storage.DEFAULT_ADAPTER_NAME


def test_location_of_a_surface_root_is_that_surface(tmp_path: Path) -> None:
    store = _location_store(tmp_path)
    location = storage.location_of(store, tmp_path / "excluded", "wiki")
    assert location not in (None, storage.DEFAULT_ADAPTER_NAME)
    assert store.directory("wiki", location=location) == (tmp_path / "excluded").resolve()


def test_a_surface_root_is_not_a_raw_location(tmp_path: Path) -> None:
    """A surface holds pages only, so its root never stands for a raw/ folder."""
    store = _location_store(tmp_path)
    assert storage.location_of(store, tmp_path / "excluded", "wiki")
    with pytest.raises(TypeError, match="raw/ folder"):
        storage.location_of(store, tmp_path / "excluded", "raw")


@pytest.mark.parametrize(
    "folder,namespace",
    [
        ("mywiki", "wiki"),  # inside the root, mounted by no namespace
        ("wiki/inner", "wiki"),  # inside the default wiki
        ("raw", "wiki"),  # the other namespace's folder
        ("wiki", "raw"),
        ("", "wiki"),  # the knowledge root itself
    ],
)
def test_location_of_any_other_folder_raises_naming_it(
    tmp_path: Path, folder: str, namespace: Any
) -> None:
    store = _location_store(tmp_path)
    with pytest.raises(TypeError, match="athenaeum#3919") as caught:
        storage.location_of(store, tmp_path / folder, namespace)
    assert str((tmp_path / folder)).rstrip("/") in str(caught.value)


def test_location_of_searches_only_the_store_it_is_given(tmp_path: Path) -> None:
    """Another open store's wiki is not this store's: no other store is consulted or made."""
    mine = _location_store(tmp_path / "mine")
    theirs = _location_store(tmp_path / "theirs")
    assert storage.location_of(theirs, tmp_path / "theirs" / "wiki", "wiki")
    with pytest.raises(TypeError):
        storage.location_of(mine, tmp_path / "theirs" / "wiki", "wiki")
    before = set(facade_mod._RETAINED)
    with pytest.raises(TypeError):
        storage.location_of(mine, tmp_path / "nowhere", "wiki")
    assert set(facade_mod._RETAINED) == before


def test_location_of_refuses_an_unknown_namespace(tmp_path: Path) -> None:
    store = _location_store(tmp_path)
    with pytest.raises(ValueError, match="namespace"):
        storage.location_of(store, tmp_path / "wiki", "pages")  # type: ignore[arg-type]
