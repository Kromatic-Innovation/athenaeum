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
from tests.env_contract import require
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


def test_a_non_empty_ancestor_refuses_up_front_so_nothing_is_half_removed(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "a" / "b" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    (tmp_path / "a" / "b" / "other.txt").write_text("x")
    with pytest.raises(ConflictError, match="b"):
        store.discard_created_root()
    assert root.is_dir()  # nothing was removed, not even the empty deeper directory
    assert (tmp_path / "a" / "b" / "other.txt").exists()
    assert len(store.created_root_dirs()) == 3


def test_a_directory_already_gone_is_fine(tmp_path: Path, as_cli: None) -> None:
    root = tmp_path / "a" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    (root / "athenaeum.yaml").unlink()  # the store's marker (athenaeum#3646) goes too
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
    (root / "athenaeum.yaml").unlink()  # the store's marker (athenaeum#3646) goes too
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


def test_a_case_alias_of_an_existing_ancestor_is_not_taken_for_missing(
    tmp_path: Path, as_cli: None
) -> None:
    require("case_folding_volume")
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


# -- review fixes ------------------------------------------------------------------------


def test_a_directory_a_peer_made_after_the_probe_is_not_recorded_or_removed(
    tmp_path: Path, as_cli: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.mkdir

    def racing(path: Any, *a: Any, **k: Any) -> None:
        if Path(path).name == "shared":
            real(path)  # the peer wins
        real(path, *a, **k)

    monkeypatch.setattr(facade_mod.os, "mkdir", racing)
    root = tmp_path / "shared" / "kb"
    store = _open(root)
    monkeypatch.undo()
    assert store.created_root_dirs() == (root,)
    _discard_all(store)
    assert (tmp_path / "shared").is_dir() and not root.exists()


def test_a_failed_mkdir_part_way_removes_the_levels_already_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.mkdir

    def denied(path: Any, *a: Any, **k: Any) -> None:
        if Path(path).name == "kb" and Path(path).parent.is_dir():  # after its parents exist
            raise PermissionError(13, "injected", os.fspath(path))
        real(path, *a, **k)

    monkeypatch.setattr(facade_mod.os, "mkdir", denied)
    with pytest.raises(PermissionError, match="injected"):
        open_store(None, tmp_path / "x" / "y" / "kb", create=True)
    monkeypatch.undo()
    assert not (tmp_path / "x").exists()
    assert tmp_path.is_dir()


def test_a_relative_root_survives_a_later_chdir(
    tmp_path: Path, as_cli: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(tmp_path)
    store = _open(Path("rel") / "kb")
    assert store.created_root_dirs() == (tmp_path / "rel" / "kb", tmp_path / "rel")
    store.history("wiki-markdown-embedded").discard_created_repository()
    monkeypatch.chdir(other)
    store.discard_created_root()
    assert not (tmp_path / "rel").exists()
    assert other.is_dir()


def test_dot_dot_in_the_root_does_not_record_a_pre_existing_directory(
    tmp_path: Path, as_cli: None
) -> None:
    (tmp_path / "t").mkdir()
    root = tmp_path / "t" / "new" / ".." / "k"
    store = _open(root)
    assert store.created_root_dirs() == (tmp_path / "t" / "k",)
    _discard_all(store)
    assert (tmp_path / "t").is_dir() and not (tmp_path / "t" / "k").exists()


def test_the_surface_root_is_not_half_removed_while_the_repository_exists(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "a" / "kb"
    store = open_store(None, root, create=True)
    with pytest.raises(ConflictError, match="repository"):
        store.discard_created_root()
    assert (root / "excluded").is_dir() and (root / ".git").is_dir()
    assert len(store.created_root_dirs()) == 3


def test_a_file_swapped_in_for_a_created_directory_is_a_conflict(
    tmp_path: Path, as_cli: None
) -> None:
    store = _open(tmp_path / "a" / "kb")
    store.history("wiki-markdown-embedded").discard_created_repository()
    (tmp_path / "a" / "kb" / "athenaeum.yaml").unlink()  # the store's marker (athenaeum#3646)
    (tmp_path / "a" / "kb").rmdir()
    (tmp_path / "a").rmdir()
    (tmp_path / "a").write_text("a file now")
    with pytest.raises(ConflictError, match="not a directory"):
        store.discard_created_root()
    assert (tmp_path / "a").read_text() == "a file now"


def test_discard_is_authorized_on_every_location_whose_directories_it_removes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "a" / "kb"
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, create=True)
        store.history("wiki-markdown-embedded").discard_created_repository()
        store._authorizer = RecordingAuthorizer(deny={("delete", "excluded")})
        with pytest.raises(AccessDenied):
            store.discard_created_root()
        assert (root / "excluded").is_dir()  # refused before anything was removed
        allow = RecordingAuthorizer()
        store._authorizer = allow
        store.discard_created_root()
    assert {("delete", "excluded"), ("delete", "wiki-markdown-embedded")} <= {
        (op, loc) for _, op, loc in allow.asked
    }
    assert not (tmp_path / "a").exists()


def test_an_ancestor_swapped_for_a_symlink_after_the_checks_is_never_followed(
    tmp_path: Path, as_cli: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quine (athenaeum#3505): the islink check and the rmdir were two steps on one string."""
    from athenaeum.storage import facade as facade_mod

    root = tmp_path / "a" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "kb").mkdir(parents=True)
    real_preflight = facade_mod._preflight_created_dirs

    def swap_after_the_checks(dirs: object) -> None:
        real_preflight(dirs)  # type: ignore[arg-type]
        (root).rmdir()
        (tmp_path / "a").rmdir()
        (tmp_path / "a").symlink_to(elsewhere, target_is_directory=True)

    monkeypatch.setattr(facade_mod, "_preflight_created_dirs", swap_after_the_checks)
    with pytest.raises(ConflictError, match="symlink"):
        store.discard_created_root()
    assert (elsewhere / "kb").is_dir()
    assert (tmp_path / "a").is_symlink()


def _swap_for_a_different_empty_dir(path: Path) -> None:
    path.rename(path.with_name(path.name + "-moved"))
    path.mkdir()


def test_a_created_directory_swapped_for_another_directory_is_refused(
    tmp_path: Path, as_cli: None
) -> None:
    """Kills the mutant that skips the pinned ``(st_dev, st_ino)`` check (athenaeum#3513)."""
    root = tmp_path / "a" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    _swap_for_a_different_empty_dir(root)
    with pytest.raises(ConflictError, match="not the directory this open created"):
        store.discard_created_root()
    assert root.is_dir() and (tmp_path / "a").is_dir()  # nothing was removed
    assert (tmp_path / "a" / "kb-moved").is_dir()


def test_a_swap_between_the_checks_and_the_removal_is_refused_at_the_removal(
    tmp_path: Path, as_cli: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The up-front check alone is a window; the final rmdir verifies the pin too."""
    root = tmp_path / "a" / "kb"
    store = _open(root)
    store.history("wiki-markdown-embedded").discard_created_repository()
    real_preflight = facade_mod._preflight_created_dirs

    def swap_after_the_checks(dirs: object) -> None:
        real_preflight(dirs)  # type: ignore[arg-type]
        _swap_for_a_different_empty_dir(root)

    monkeypatch.setattr(facade_mod, "_preflight_created_dirs", swap_after_the_checks)
    with pytest.raises(ConflictError, match="not the directory this open created"):
        store.discard_created_root()
    assert root.is_dir()
