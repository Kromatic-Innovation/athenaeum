# SPDX-License-Identifier: Apache-2.0
"""Containment through the path primitive (athenaeum#3505): the two bugs Quine found, symlink
escapes, swapped components and descriptor hygiene, at the backend and the local face."""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path

import pytest

from athenaeum.storage import local
from athenaeum.storage.backend import BackendKeyError, ConflictError, Key
from athenaeum.storage.backends import files as files_mod
from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT, FilesBackend

PAGE = Key("pages", "people/ada.md")


def case_insensitive(tmp: Path) -> bool:
    probe = tmp / "CaseProbe"
    probe.mkdir()
    try:
        return (tmp / "caseprobe").exists()
    finally:
        probe.rmdir()


@pytest.fixture(autouse=True)
def _no_store_locations():
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "knowledge"


@pytest.fixture
def backend(root: Path) -> FilesBackend:
    return FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT)


# -- bug 1: case aliasing on a case-insensitive volume --------------------------------------


def test_a_case_aliased_spelling_of_a_store_location_is_inside_the_store(tmp_path: Path) -> None:
    """Bug 1 (Quine): /x/KNOWLEDGE/k under the root /x/knowledge was judged outside."""
    if not case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
    store = tmp_path / "knowledge"
    store.mkdir()
    local.register_store_location(store)
    cache = tmp_path / "cache"
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger("audit_log", cache_dir=cache, override=tmp_path / "KNOWLEDGE" / "k.jsonl")
    assert not (store / "k.jsonl").exists()


def test_a_case_aliased_key_addresses_the_same_record(backend: FilesBackend, root: Path) -> None:
    if not case_insensitive(root.parent):
        pytest.skip("case-sensitive filesystem")
    backend.put(Key("pages", "people/Ada.md"), b"one")
    backend.put(Key("pages", "people/ada.md"), b"two")
    assert [p.name for p in (root / "wiki" / "people").iterdir()] == ["Ada.md"]
    assert backend.read(Key("pages", "people/ADA.md")) == b"two"
    assert [m.key.name for m in backend.list("pages").items] == ["people/Ada.md"]


def test_a_normalisation_variant_addresses_the_same_record(
    backend: FilesBackend, root: Path
) -> None:
    nfc = unicodedata.normalize("NFC", "people/éa.md")
    nfd = unicodedata.normalize("NFD", "people/éa.md")
    backend.put(Key("pages", nfc), b"one")
    if not (root / "wiki" / nfd).exists():
        pytest.skip("filesystem distinguishes normalisation forms")
    backend.put(Key("pages", nfd), b"two")
    assert len(list((root / "wiki" / "people").iterdir())) == 1


# -- bug 2: a symlink combined with `..` -----------------------------------------------------


def test_symlink_plus_dotdot_override_is_refused_when_the_real_place_is_the_store(
    tmp_path: Path,
) -> None:
    """Bug 2 (Quine): the kernel goes through the link, normpath did not."""
    store = tmp_path / "store"
    (store / "sub").mkdir(parents=True)
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "link").symlink_to(store / "sub", target_is_directory=True)
    local.register_store_location(store)
    # the kernel resolves cache/link/../k.jsonl to store/k.jsonl
    with pytest.raises(local.LocalRefusal):
        local.ledger("audit_log", cache_dir=cache, override=cache / "link" / ".." / "k.jsonl")
    assert not (store / "k.jsonl").exists() and not (cache / "k.jsonl").exists()


def test_symlink_plus_dotdot_override_never_writes_where_it_was_not_checked(
    tmp_path: Path,
) -> None:
    store, outside = tmp_path / "store", tmp_path / "outside"
    store.mkdir()
    (outside / "dir").mkdir(parents=True)
    (store / "link").symlink_to(outside / "dir", target_is_directory=True)
    local.register_store_location(store)
    cache = tmp_path / "cache"
    spelled = store / "link" / ".." / "k.jsonl"
    with pytest.raises(local.LocalRefusal):
        local.ledger("audit_log", cache_dir=cache, override=spelled)
    assert not (store / "k.jsonl").exists() and not (outside / "k.jsonl").exists()


def test_a_dotdot_that_crosses_no_symlink_is_still_collapsed(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    (tmp_path / "shared").mkdir()
    cache.mkdir()
    local.ledger("audit_log", cache_dir=cache, override=cache / ".." / "shared" / "a.jsonl").append(
        {"a": 1}
    )
    assert (tmp_path / "shared" / "a.jsonl").exists()


def test_the_store_check_follows_a_symlinked_leaf_into_the_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "a.jsonl").symlink_to(store / "x.jsonl")
    local.register_store_location(store)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger("audit_log", cache_dir=cache, override=cache / "a.jsonl").append({"a": 1})
    assert not (store / "x.jsonl").exists()


# -- symlink escapes at the backend ----------------------------------------------------------


def test_a_symlinked_directory_that_stays_inside_is_still_refused(
    backend: FilesBackend, root: Path
) -> None:
    backend.put(PAGE, b"x")
    (root / "wiki" / "alias").symlink_to(root / "wiki" / "people", target_is_directory=True)
    (root / "wiki" / "_alias").symlink_to(root / "wiki" / "people", target_is_directory=True)
    for op in (
        lambda: backend.read(Key("pages", "alias/ada.md")),
        lambda: backend.put(Key("pages", "alias/new.md"), b"y"),
        lambda: backend.append(Key("ledgers", "_alias/x.jsonl"), b"y"),
    ):
        with pytest.raises(BackendKeyError):
            op()
    assert [p.name for p in (root / "wiki" / "people").iterdir()] == ["ada.md"]


def test_a_symlink_to_another_directory_never_receives_a_write(
    backend: FilesBackend, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "people").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BackendKeyError):
        backend.put(PAGE, b"x")
    backend.put(Key("pages", "a.md"), b"y")
    with pytest.raises(BackendKeyError):
        backend.move(Key("pages", "a.md"), PAGE)
    with pytest.raises(BackendKeyError):
        backend.ensure_dir(Key("pages", "people/sub"))
    assert list(outside.iterdir()) == []


def test_a_directory_swapped_for_a_symlink_after_the_walk_cannot_redirect_a_put(
    backend: FilesBackend, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check and the writer share one descriptor: swapping a component between them is moot."""
    backend.put(PAGE, b"old")
    outside = tmp_path / "outside"
    outside.mkdir()
    real_lock = files_mod._lock_fd

    def swap_then_lock(fd: int) -> None:
        people = root / "wiki" / "people"
        people.rename(root / "wiki" / "moved")
        people.symlink_to(outside, target_is_directory=True)
        real_lock(fd)

    monkeypatch.setattr(files_mod, "_lock_fd", swap_then_lock)
    backend.put(PAGE, b"new")
    assert list(outside.iterdir()) == []
    assert (root / "wiki" / "moved" / "ada.md").read_bytes() == b"new"


def test_a_leaf_swapped_for_a_link_leaving_the_location_is_never_written_through(
    backend: FilesBackend, root: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret"
    secret.write_text("keep")
    backend.put(PAGE, b"x")
    (root / "wiki" / "people" / "ada.md").unlink()
    (root / "wiki" / "people" / "ada.md").symlink_to(secret)
    with pytest.raises(BackendKeyError):
        backend.append(Key("pages", "people/ada.md"), b"more")
    assert secret.read_text() == "keep"


def test_ensure_dir_through_a_file_in_the_way_is_a_conflict(backend: FilesBackend) -> None:
    backend.put(Key("raw", "a"), b"file")
    with pytest.raises(ConflictError):
        backend.ensure_dir(Key("raw", "a/b"))


# -- descriptors ------------------------------------------------------------------------------


def _open_fds() -> int:
    return len(os.listdir("/dev/fd"))


def test_backend_operations_leak_no_descriptors(backend: FilesBackend, root: Path) -> None:
    backend.put(PAGE, b"x")
    backend.append(Key("ledgers", "_log.jsonl"), b"{}\n")
    before = _open_fds()
    for i in range(20):
        key = Key("pages", f"people/p{i}.md")
        backend.put(key, b"x")
        backend.read(key)
        backend.stat(key)
        list(backend.read_stream(key))
        backend.move(key, Key("pages", f"people/q{i}.md"))
        backend.delete(Key("pages", f"people/q{i}.md"))
    backend.list("pages")
    backend.list("ledgers")
    backend.ensure_dir(Key("raw", "d/e"))
    backend.remove_empty_dir(Key("raw", "d/e"))
    with pytest.raises(BackendKeyError):
        backend.read(Key("pages", "../x"))
    assert _open_fds() == before


def test_a_failed_write_leaks_no_descriptor_and_no_temp_file(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.put(PAGE, b"x")
    before = _open_fds()

    def boom(src: str, dst: str, dir_fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(files_mod, "_replace", boom)
    with pytest.raises(OSError, match="disk full"):
        backend.put(PAGE, b"y")
    assert _open_fds() == before
    assert [p.name for p in (root / "wiki" / "people").iterdir()] == ["ada.md"]


# -- the root is the operator's anchor --------------------------------------------------------


def test_a_root_reached_through_a_symlink_is_fine(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    be = FilesBackend(link, KNOWLEDGE_ROOT_LAYOUT)
    be.put(PAGE, b"x")
    assert (real / "wiki" / "people" / "ada.md").read_bytes() == b"x"
