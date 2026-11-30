# SPDX-License-Identifier: Apache-2.0
"""Rolling back the knowledge root and the ancestors ``open_store`` created (athenaeum#3502).

Mirrors ``discard_created_repository``: exactly what this open made, deepest first,
each only if empty, never recursive, never a directory it did not create.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import facade as facade_mod
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import ConflictError
from athenaeum.storage.facade import open_store
from tests.storage.facade_support import RecordingAuthorizer, _store_locations  # noqa: F401


@pytest.fixture
def as_cli() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _open(root: Path, **kw: Any) -> Any:
    return open_store(None, root, create=True, create_surfaces=False, **kw)


def _discard_all(store: Any) -> None:
    # the repository inside the root is the init rollback's first step
    store.history("wiki-markdown-embedded").discard_created_repository()
    store.discard_created_root()


def test_created_ancestors_are_removed_and_pre_existing_ones_survive(
    tmp_path: Path, as_cli: None
) -> None:
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    root = fresh / "a" / "knowledge"
    store = _open(root)
    assert store.created_root_dirs() == (root, fresh / "a")
    _discard_all(store)
    assert not (fresh / "a").exists()
    assert fresh.is_dir()
    assert store.created_root_dirs() == ()


def test_nothing_is_recorded_when_the_root_already_existed(tmp_path: Path, as_cli: None) -> None:
    root = tmp_path / "kb"
    root.mkdir()
    store = _open(root)
    assert store.created_root_dirs() == ()
    store.history("wiki-markdown-embedded").discard_created_repository()
    store.discard_created_root()
    assert root.is_dir()


def test_only_the_missing_part_of_the_chain_is_recorded(tmp_path: Path, as_cli: None) -> None:
    (tmp_path / "keep").mkdir()
    root = tmp_path / "keep" / "x" / "y"
    store = _open(root)
    assert store.created_root_dirs() == (root, tmp_path / "keep" / "x")
    _discard_all(store)
    assert (tmp_path / "keep").is_dir() and not (tmp_path / "keep" / "x").exists()


def test_a_non_empty_directory_raises_conflict_and_keeps_its_content(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "a" / "knowledge"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    (root / "mine.txt").write_text("keep")
    with pytest.raises(ConflictError, match="knowledge"):
        store.discard_created_root()
    assert (root / "mine.txt").read_text() == "keep"
    assert (tmp_path / "a").is_dir()
    # the repository still inside the root also makes it non-empty
    store2 = _open(tmp_path / "b" / "kb")
    with pytest.raises(ConflictError):
        store2.discard_created_root()
    assert (tmp_path / "b" / "kb" / ".git").is_dir()


def test_removal_stops_at_the_first_non_empty_directory(tmp_path: Path, as_cli: None) -> None:
    root = tmp_path / "a" / "b" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    (tmp_path / "a" / "b" / "other.txt").write_text("x")
    with pytest.raises(ConflictError, match="b"):
        store.discard_created_root()
    assert not root.exists()  # deeper, empty: gone
    assert (tmp_path / "a" / "b" / "other.txt").exists()
    assert store.created_root_dirs() == (tmp_path / "a" / "b", tmp_path / "a")


def test_a_directory_already_gone_is_fine(tmp_path: Path, as_cli: None) -> None:
    root = tmp_path / "a" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    root.rmdir()
    store.discard_created_root()
    assert not (tmp_path / "a").exists()


def test_a_symlinked_created_directory_is_never_followed_or_removed(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "a" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "kb").mkdir(parents=True)
    root.rmdir()
    (tmp_path / "a").rmdir()
    (tmp_path / "a").symlink_to(elsewhere)  # `a` swapped for a symlink
    with pytest.raises(ConflictError, match="symlink"):
        store.discard_created_root()
    assert (elsewhere / "kb").is_dir()
    assert (tmp_path / "a").is_symlink()


def test_an_existing_symlinked_ancestor_is_not_recorded(tmp_path: Path, as_cli: None) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    root = tmp_path / "link" / "kb"
    store = _open(root)
    assert store.created_root_dirs() == (root,)
    _discard_all(store)
    assert (tmp_path / "link").is_symlink() and real.is_dir() and not (real / "kb").exists()


def _case_insensitive(path: Path) -> bool:
    probe = path / "CaseProbe"
    probe.mkdir()
    try:
        return (path / "caseprobe").exists()
    finally:
        probe.rmdir()


def test_a_case_alias_of_an_existing_ancestor_is_not_taken_for_missing(
    tmp_path: Path, as_cli: None
) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
    (tmp_path / "Fresh").mkdir()
    root = tmp_path / "fresh" / "kb"  # spelled differently from the directory that exists
    store = _open(root)
    assert store.created_root_dirs() == (root,)
    _discard_all(store)
    assert (tmp_path / "Fresh").is_dir()
    assert not (tmp_path / "Fresh" / "kb").exists()


def test_surface_roots_made_inside_the_root_are_removed_deepest_first(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "a" / "kb"
    store = open_store(None, root, create=True)
    dirs = store.created_root_dirs()
    assert dirs[0] == root / "excluded" and dirs[-1] == tmp_path / "a"
    _discard_all(store)
    assert not (tmp_path / "a").exists()


def test_a_failed_open_store_leaves_no_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(facade_mod, "DefaultAuthorizer", boom)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    with pytest.raises(RuntimeError, match="injected"):
        open_store(None, fresh / "a" / "knowledge", create=True)
    assert not (fresh / "a").exists()
    assert fresh.is_dir()


def test_a_failed_open_store_keeps_a_pre_existing_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(facade_mod, "DefaultAuthorizer", boom)
    root = tmp_path / "kb"
    root.mkdir()
    (root / "mine.txt").write_text("keep")
    with pytest.raises(RuntimeError):
        open_store(None, root, create=True)
    assert (root / "mine.txt").read_text() == "keep"


def test_a_failed_open_store_with_content_in_the_root_keeps_it_and_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        (tmp_path / "a" / "kb" / "late.txt").write_text("x")
        raise RuntimeError("injected")

    monkeypatch.setattr(facade_mod, "DefaultAuthorizer", boom)
    with pytest.raises(RuntimeError, match="injected"):  # not masked by the rollback's refusal
        open_store(None, tmp_path / "a" / "kb", create=True)
    assert (tmp_path / "a" / "kb" / "late.txt").exists()


def test_discard_created_root_goes_through_the_authorizer(tmp_path: Path) -> None:
    allow = RecordingAuthorizer()
    with acting_as(Caller.system("cli")):
        store = _open(tmp_path / "a" / "kb", authorizer=allow)
        store.history("wiki-markdown-embedded").discard_created_repository()
        store.discard_created_root()
    assert ("delete", "wiki-markdown-embedded") in [(op, loc) for _, op, loc in allow.asked]
    assert not (tmp_path / "a").exists()

    root = tmp_path / "b" / "kb"
    with acting_as(Caller.system("cli")):
        store = _open(root)
        store.history("wiki-markdown-embedded").discard_created_repository()
        store._authorizer = RecordingAuthorizer(deny_all=True)
        with pytest.raises(AccessDenied):
            store.discard_created_root()
    assert root.is_dir()
    assert os.path.isdir(tmp_path / "b")
