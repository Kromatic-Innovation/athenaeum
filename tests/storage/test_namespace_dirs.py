# SPDX-License-Identifier: Apache-2.0
"""A namespace's own directory, directories of a namespace that only has files under
them, and the ``state`` file mode that ``athenaeum init`` needs."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, acting_as
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import BackendKeyError, ConflictError, Key
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.backends.git import GitBackend
from athenaeum.storage.facade import open_store, place_file
from athenaeum.storage.routing import Ref
from tests.storage.facade_support import RecordingAuthorizer, _store_locations  # noqa: F401


@pytest.fixture
def as_cli() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


# -- state mode ---------------------------------------------------------------------------


def test_namespace_modes_accepts_state_so_the_index_is_0644(tmp_path: Path, as_cli: None) -> None:
    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        store = open_store(
            None,
            root,
            create=True,
            create_surfaces=False,
            namespace_modes={"state": 0o666, "pages": 0o666},
        )
        assert store.ref_for_path(root / "wiki" / "_index.md").namespace == "state"
        assert place_file(root / "wiki" / "_index.md", b"x") == "written"
    finally:
        os.umask(old)
    assert _mode(root / "wiki" / "_index.md") == 0o644


def test_a_state_file_stays_0600_without_the_option(tmp_path: Path, as_cli: None) -> None:
    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        open_store(None, root, create=True, create_surfaces=False)
        place_file(root / "wiki" / "_index.md", b"x")
    finally:
        os.umask(old)
    assert _mode(root / "wiki" / "_index.md") == 0o600


# -- the namespace's own directory ----------------------------------------------------------


def test_the_files_backend_creates_and_removes_a_namespace_own_directory(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    assert backend.ensure_dir("raw") is True
    assert (tmp_path / "raw").is_dir()
    assert backend.ensure_dir("raw") is False
    assert backend.remove_empty_dir("raw") is True
    assert not (tmp_path / "raw").exists()
    assert backend.remove_empty_dir("raw") is False
    assert backend.ensure_dir("pages") is True
    assert (tmp_path / "wiki").is_dir()


def test_a_non_empty_namespace_directory_is_not_removed(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    backend.put(Key("raw", "keep.md"), b"mine")
    with pytest.raises(ConflictError, match="not empty"):
        backend.remove_empty_dir("raw")
    assert (tmp_path / "raw" / "keep.md").read_bytes() == b"mine"


def test_the_location_root_and_a_redirected_mount_are_not_a_namespace_directory(
    tmp_path: Path,
) -> None:
    backend = FilesBackend(tmp_path)
    with pytest.raises(BackendKeyError, match="location root"):
        backend.remove_empty_dir("config")
    assert backend.ensure_dir("config") is False  # the root exists
    kb = tmp_path / "git"
    kb.mkdir()
    git = GitBackend.open(kb, initialize=True)
    with pytest.raises(BackendKeyError, match="outside"):
        git.ensure_dir("journal")
    with pytest.raises(BackendKeyError):
        backend.ensure_dir("nope")


def test_an_empty_name_is_still_refused_by_every_other_operation(
    tmp_path: Path, as_cli: None
) -> None:
    store = open_store(None, tmp_path / "kb", create=True, create_surfaces=False)
    for name in ("", "."):
        ref = Ref("raw", name)
        for call in (
            lambda r=ref: store.read(r),
            lambda r=ref: store.put(r, b"x"),
            lambda r=ref: store.delete(r),
            lambda r=ref: store.stat(r),
        ):
            with pytest.raises(BackendKeyError):
                call()


def test_the_facade_makes_and_removes_namespace_directories(tmp_path: Path, as_cli: None) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, create_surfaces=False)
    for ref, path in (
        (Ref("raw", ""), root / "raw"),
        (Ref("raw", "."), root / "raw"),
        (Ref("pages", ""), root / "wiki"),
    ):
        path.rmdir() if path.exists() else None
        assert store.ensure_dir(ref) is True
        assert path.is_dir()
        assert store.ensure_dir(ref) is False
        assert store.remove_empty_dir(ref) is True
        assert not path.exists()


def test_namespace_directory_operations_go_through_the_authorizer(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    allow = RecordingAuthorizer()
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, create=True, create_surfaces=False, authorizer=allow)
        store.ensure_dir(Ref("raw", ""))
        store.remove_empty_dir(Ref("raw", ""))
    assert [(op, loc) for _, op, loc in allow.asked] == [
        ("put", "wiki-markdown-embedded"),
        ("delete", "wiki-markdown-embedded"),
    ]
    with acting_as(Caller.system("cli")):
        denied = open_store(None, root, authorizer=RecordingAuthorizer(deny_all=True))
        with pytest.raises(AccessDenied):
            denied.ensure_dir(Ref("raw", ""))
    assert not (root / "raw").exists()


def test_a_directory_of_a_namespace_with_files_only_under_it_is_addressable(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, create_surfaces=False)
    for name in ("templates", "rules"):
        ref = store.ref_for_path(root / name / "x.md")
        dir_ref = Ref(ref.namespace, name, None, ref.location)
        assert store.ensure_dir(dir_ref) is True
        assert (root / name).is_dir()
        assert store.remove_empty_dir(dir_ref) is True
        assert not (root / name).exists()


# -- the failed-init rollback, at the storage level -----------------------------------------


def test_a_rollback_leaves_a_pre_existing_raw_with_content_and_removes_the_rest(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "kb"
    (root / "raw").mkdir(parents=True)
    (root / "raw" / "keep.md").write_text("mine")
    (root / "notes.txt").write_text("mine")
    store = open_store(None, root, create=True, create_surfaces=False)
    made_dirs = [Ref("raw", ""), Ref("raw", "sessions"), Ref("pages", "")]
    made_dirs = [r for r in made_dirs if store.ensure_dir(r)]
    assert Ref("raw", "") not in made_dirs  # it was there before
    place_file(root / "wiki" / "_index.md", b"x")
    store.history("wiki-markdown-embedded").discard_created_repository()
    store.delete(store.ref_for_path(root / "wiki" / "_index.md"))
    for ref in reversed(made_dirs):
        store.remove_empty_dir(ref)
    store.discard_created_root()
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == [
        "notes.txt",
        "raw",
        "raw/keep.md",
    ]
