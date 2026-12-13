# SPDX-License-Identifier: Apache-2.0
"""The transitional store-argument seam (athenaeum#3940, plan athenaeum#3275)."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.storage import DEFAULT_ADAPTER_NAME, Resolved, local
from athenaeum.storage import facade as facade_mod
from tests.storage.facade_support import _store_locations  # noqa: F401

PLAIN: dict[str, Any] = {"storage": {"history": "none"}}


@pytest.fixture(autouse=True)
def _as_owner() -> Iterator[None]:
    facade_mod._RETAINED.clear()
    with storage.acting_as(storage.Caller.system("cli")):
        yield
    facade_mod._RETAINED.clear()


def _store(root: Path) -> storage.StorageFacade:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    (root / "raw").mkdir(exist_ok=True)
    (root / "wiki" / "a.md").write_bytes(b"a")
    (root / "raw" / "r.md").write_bytes(b"r")
    return storage.open_facade(PLAIN, root)


def _spellings(tmp_path: Path) -> tuple[Path, Path]:
    """``d`` as opened, and the same directory spelled through a symlink."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    return real, link


@pytest.mark.parametrize(
    "kind,subdir,name", [("wiki_root", "wiki", "a.md"), ("raw_root", "raw", "r.md")]
)
@pytest.mark.parametrize("via_link", [False, True])
def test_default_location_is_found_by_identity(
    tmp_path: Path, kind: Any, subdir: str, name: str, via_link: bool
) -> None:
    """AC1: wiki/ and raw/ of a live store resolve to it, under any spelling of the root."""
    real, link = _spellings(tmp_path)
    store = _store(real)
    given = (link if via_link else real) / subdir
    resolved = storage.resolve_store_arg(given, kind)
    assert resolved.store is store
    assert resolved.location == DEFAULT_ADAPTER_NAME
    space = store.pages if subdir == "wiki" else store.raw
    assert name in [item.meta.key.name for item in space.list(location=resolved.location)]


def test_resolving_does_not_register_or_misroute(tmp_path: Path) -> None:
    """AC2: the owner of a page under wiki/ is still the opened store; nothing is registered."""
    store = _store(tmp_path)
    before = local.store_locations()
    for kind in ("wiki_root", "raw_root"):
        sub = "wiki" if kind == "wiki_root" else "raw"
        storage.resolve_store_arg(tmp_path / sub, kind)  # type: ignore[arg-type]
    assert facade_mod._owning_facade(os.fspath(tmp_path / "wiki" / "a.md")) is store
    assert local.store_locations() == before


def test_unopened_knowledge_root_wiki_is_facade_for_the_root(tmp_path: Path) -> None:
    """AC3: with no live store, d/wiki is facade_for(d) at the default location."""
    (tmp_path / "wiki").mkdir()
    resolved = storage.resolve_store_arg(tmp_path / "wiki", "wiki_root")
    assert resolved.store is storage.facade_for(tmp_path)
    assert resolved.location == DEFAULT_ADAPTER_NAME


def test_detached_store_over_a_bare_directory(tmp_path: Path) -> None:
    """AC4: a bare directory resolves to a detached, unregistered store."""
    (tmp_path / "x.md").write_bytes(b"x")
    registered = local.store_locations()
    resolved = storage.resolve_store_arg(tmp_path, "wiki_root")
    store = resolved.store
    assert resolved.location == DEFAULT_ADAPTER_NAME
    assert [i.meta.key.name for i in store.pages.list()] == ["x.md"]
    verdict = store.ledgers.ref("_verdicts/v.jsonl")
    store.put(verdict, b"{}\n")
    assert (tmp_path / "_verdicts" / "v.jsonl").read_bytes() == b"{}\n"
    assert store.read(verdict) == b"{}\n"
    store.queue.put("_pending_merges.md", b"q")
    assert (tmp_path / "_pending_merges.md").read_bytes() == b"q"
    assert store.queue.read("_pending_merges.md") == b"q"
    assert local.store_locations() == registered
    assert store not in list(facade_mod._OPEN_FACADES)
    assert facade_mod._owning_facade(os.fspath(tmp_path / "x.md")) is None
    assert not facade_mod._RETAINED
    assert not (tmp_path / "wiki").exists()
    assert os.fspath(storage.legacy_path(resolved, "wiki_root")) == os.fspath(tmp_path)


def test_detached_raw_root_has_raw_at_the_top(tmp_path: Path) -> None:
    (tmp_path / "item.md").write_bytes(b"i")
    store = storage.resolve_store_arg(tmp_path, "raw_root").store
    assert [i.meta.key.name for i in store.raw.list()] == ["item.md"]
    assert not (tmp_path / "raw").exists()
    assert local.store_locations() == ()


def test_surface_root_resolves_to_its_location(tmp_path: Path) -> None:
    """AC5: a surface root is (knowledge store, surface name) and lists only itself."""
    store = _store(tmp_path)
    (tmp_path / "excluded").mkdir()
    (tmp_path / "excluded" / "s.md").write_bytes(b"s")
    store = storage.open_facade(PLAIN, tmp_path)
    resolved = storage.resolve_store_arg(tmp_path / "excluded", "wiki_root")
    assert resolved.store is store
    assert resolved.location not in (None, DEFAULT_ADAPTER_NAME)
    names = [i.meta.key.name for i in store.pages.list(location=resolved.location)]
    assert names == ["s.md"]
    assert "a.md" not in names


def test_a_path_inside_a_location_is_refused_naming_the_issue(tmp_path: Path) -> None:
    """AC6."""
    _store(tmp_path)
    (tmp_path / "wiki" / "sub").mkdir()
    for given, kind in (
        (tmp_path / "wiki" / "sub", "wiki_root"),
        (tmp_path / "wiki" / "a.md", "wiki_root"),
        (tmp_path, "wiki_root"),
        (tmp_path / "wiki", "raw_root"),
    ):
        with pytest.raises(TypeError, match=r"athenaeum#3940"):
            storage.resolve_store_arg(given, kind)  # type: ignore[arg-type]


def test_merge_legacy(tmp_path: Path) -> None:
    """AC7."""
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    store = _store(d1)
    _store(d2)
    with pytest.raises(TypeError, match="not both"):
        storage.merge_legacy(store, wiki_root=d1 / "wiki")
    with pytest.raises(TypeError, match="different stores"):
        storage.merge_legacy(None, knowledge_root=d1, wiki_root=d2 / "wiki")
    with pytest.raises(TypeError, match="required"):
        storage.merge_legacy(None)
    same = storage.merge_legacy(None, knowledge_root=d1, wiki_root=d1 / "wiki")
    assert same.store is store
    only_wiki = storage.merge_legacy(None, wiki_root=d1 / "wiki")
    assert only_wiki == Resolved(store, DEFAULT_ADAPTER_NAME)
    assert storage.merge_legacy(d1 / "wiki", kind="wiki_root").store is store


def test_legacy_path_round_trips_by_identity(tmp_path: Path) -> None:
    """AC8: rules 3, 4 and 6."""
    live = tmp_path / "live"
    _store(live)
    (live / "excluded").mkdir()
    bare = tmp_path / "bare"
    bare.mkdir()
    for given, kind in (
        (live / "wiki", "wiki_root"),
        (live / "raw", "raw_root"),
        (live / "excluded", "wiki_root"),
        (bare, "wiki_root"),
        (bare, "raw_root"),
    ):
        resolved = storage.resolve_store_arg(given, kind)  # type: ignore[arg-type]
        back = storage.legacy_path(resolved, kind)  # type: ignore[arg-type]
        assert os.path.samefile(back, given)
    assert storage.legacy_path(storage.facade_for(live), "knowledge_root") == live


def _mypy(*args: str) -> tuple[str, int]:
    pytest.importorskip("mypy.api")
    from mypy import api

    out, _err, status = api.run(["--no-incremental", "--ignore-missing-imports", *args])
    return out, status


def test_mypy_accepts_the_seam_and_rejects_unknown_keywords(tmp_path: Path) -> None:
    """AC9: the legacy keyword takes a Path, StoreArg takes a positional Path, a typo fails."""
    fixture = Path(__file__).with_name("store_arg_mypy_fixture.py")
    out, status = _mypy(os.fspath(fixture))
    assert status == 0, out
    broken = tmp_path / "broken_fixture.py"
    shutil.copy(fixture, broken)
    with broken.open("a", encoding="utf-8") as handle:
        handle.write(
            "    converted(store, unknown=Path('w'))\n"
            # the aliases are real types, not Any: a wrong value is refused
            "    converted(store, wiki_root=1)\n"
            "    converted(1)\n"
        )
    out, status = _mypy(os.fspath(broken))
    assert status == 1, out
    assert "Unexpected keyword argument" in out, out
    assert out.count("error:") == 3, out
