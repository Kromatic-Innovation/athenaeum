# SPDX-License-Identifier: Apache-2.0
"""Containment through the path primitive (athenaeum#3505): the two bugs Quine found, symlink
escapes, swapped components and descriptor hygiene, at the backend and the local face."""

from __future__ import annotations

import gc
import os
import sys
import threading
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path

import pytest

from athenaeum.storage import local
from athenaeum.storage.backend import BackendKeyError, ConflictError, Key, NotFoundError
from athenaeum.storage.backends import files as files_mod
from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT, FilesBackend
from tests.env_contract import require

PAGE = Key("pages", "people/ada.md")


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
    require("case_folding_volume")
    store = tmp_path / "knowledge"
    store.mkdir()
    local.register_store_location(store)
    cache = tmp_path / "cache"
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger("audit_log", cache_dir=cache, override=tmp_path / "KNOWLEDGE" / "k.jsonl")
    assert not (store / "k.jsonl").exists()


def test_a_case_aliased_key_addresses_the_same_record(backend: FilesBackend, root: Path) -> None:
    require("case_folding_volume")
    backend.put(Key("pages", "people/Ada.md"), b"one")
    backend.put(Key("pages", "people/ada.md"), b"two")
    assert [p.name for p in (root / "wiki" / "people").iterdir()] == ["Ada.md"]
    assert backend.read(Key("pages", "people/ADA.md")) == b"two"
    assert [m.key.name for m in backend.list("pages").items] == ["people/Ada.md"]


def test_a_normalisation_variant_addresses_the_same_record(
    backend: FilesBackend, root: Path
) -> None:
    require("normalisation_folding_volume")
    nfc = unicodedata.normalize("NFC", "people/éa.md")
    nfd = unicodedata.normalize("NFD", "people/éa.md")
    backend.put(Key("pages", nfc), b"one")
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
    # Collect first: files an earlier test left in a reference cycle would otherwise
    # close between two counts and change the number.
    gc.collect()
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


# -- review of athenaeum#3505: races, cost, dangling links ---------------------------------


def test_a_read_racing_a_delete_finds_the_record_or_nothing(backend: FilesBackend) -> None:
    """Quine measured 66 of 6615 reads raising BackendKeyError while the key was being
    deleted and rewritten; a record that is gone is NotFoundError and nothing else."""
    for i in range(200):  # a directory big enough for a listing to lose the race
        backend.put(Key("pages", f"people/f{i}.md"), b"x")
    backend.put(PAGE, b"1")
    stop = threading.Event()
    writer_errors: list[BaseException] = []

    def churn() -> None:
        while not stop.is_set():
            try:
                backend.delete(PAGE)
                backend.put(PAGE, b"1")
            except BaseException as exc:  # noqa: BLE001 - reported below
                writer_errors.append(exc)
                return

    thread = threading.Thread(target=churn)
    thread.start()
    outcomes: dict[str, int] = {}
    deadline = time.monotonic() + 1.5
    try:
        while time.monotonic() < deadline:
            for alias in (PAGE, Key("pages", "people/ADA.md")):
                try:
                    backend.read(alias)
                    backend.stat(alias)
                    outcome = "found"
                except NotFoundError:
                    outcome = "missing"
                except Exception as exc:  # noqa: BLE001 - the assertion names it
                    outcome = f"{type(exc).__name__}: {exc}"
                outcomes[outcome] = outcomes.get(outcome, 0) + 1
    finally:
        stop.set()
        thread.join()
    assert not writer_errors, writer_errors
    assert set(outcomes) <= {"found", "missing"}, outcomes


def test_a_put_racing_a_delete_of_an_aliased_name_still_lands(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored-spelling lookup of a write tolerates the entry vanishing under it."""
    require("case_folding_volume")
    backend.put(Key("pages", "people/Ada.md"), b"one")
    real_listdir = os.listdir

    def vanish_then_list(where: object) -> list[str]:
        (root / "wiki" / "people" / "Ada.md").unlink(missing_ok=True)
        return real_listdir(where)  # type: ignore[arg-type]

    monkeypatch.setattr(files_mod.paths, "_kernel_spelling", lambda *a: None)
    monkeypatch.setattr(os, "listdir", vanish_then_list)
    backend.put(PAGE, b"two")
    monkeypatch.undo()
    assert backend.read(PAGE) == b"two"


def test_reading_a_record_never_lists_its_directory(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a folding volume every read listed the whole parent directory (about 110 times
    slower in a directory of 5000). A read, stat, stream, append or delete opens the name."""
    backend.put(PAGE, b"one")
    backend.put(Key("pages", "people/Bob.md"), b"b")

    def no_listing(*_: object, **__: object) -> None:
        raise AssertionError("a directory was listed to address one record")

    monkeypatch.setattr(os, "listdir", no_listing)
    monkeypatch.setattr(os, "scandir", no_listing)
    for key in (PAGE, Key("pages", "people/ADA.md"), Key("pages", "people/bob.md")):
        try:
            backend.read(key)
            assert backend.stat(key) is not None
            b"".join(backend.read_stream(key))
        except NotFoundError:
            pass  # a case-sensitive volume: the alias is another, absent, record
    backend.append(Key("raw", "log.jsonl"), b"x\n")
    backend.delete(Key("pages", "people/Bob.md"))


@pytest.mark.skipif(sys.platform != "darwin", reason="the stored spelling comes from F_GETPATH")
def test_replacing_a_record_through_an_alias_never_lists_its_directory(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require("case_folding_volume")
    backend.put(Key("pages", "people/Ada.md"), b"one")

    def no_listing(*_: object, **__: object) -> None:
        raise AssertionError("a directory was listed to address one record")

    monkeypatch.setattr(os, "listdir", no_listing)
    backend.put(PAGE, b"two")
    monkeypatch.undo()
    assert [p.name for p in (root / "wiki" / "people").iterdir()] == ["Ada.md"]


def _per_read_seconds(backend: FilesBackend, directory: str, count: int) -> float:
    keys = [Key("pages", f"{directory}/P{i}.md") for i in range(count)]
    for key in keys:
        backend.put(key, b"x")
    probes = [Key("pages", f"{directory}/p{i}.md") for i in range(min(count, 20))]
    best = float("inf")
    for _ in range(5):
        started = time.perf_counter()
        for key in probes:
            try:
                backend.read(key)
            except NotFoundError:
                pass
        best = min(best, (time.perf_counter() - started) / len(probes))
    return best


def test_the_cost_of_a_read_does_not_grow_with_the_directory(backend: FilesBackend) -> None:
    """A generous bound: reads in a directory 100 times larger may not cost 8 times more.
    Listing the parent made them about 40 times slower at this size."""
    small = _per_read_seconds(backend, "small", 20)
    large = _per_read_seconds(backend, "large", 2000)
    assert large < 8 * small + 0.0005, f"{large * 1e6:.0f} us per read against {small * 1e6:.0f}"


def test_a_put_over_a_link_into_a_missing_directory_is_refused(
    backend: FilesBackend, root: Path
) -> None:
    """It raised a raw FileNotFoundError. Where the link leads cannot be judged (there is no
    directory to open), so it is refused, and the link is neither followed nor replaced."""
    people = root / "wiki" / "people"
    people.mkdir(parents=True)
    (people / "ada.md").symlink_to("missingdir/t.md")
    with pytest.raises(BackendKeyError, match="does not exist"):
        backend.put(PAGE, b"y")
    with pytest.raises(BackendKeyError, match="does not exist"):
        backend.append(PAGE, b"y")
    assert (people / "ada.md").is_symlink() and not (people / "missingdir").exists()
    assert backend.stat(PAGE) is None
    with pytest.raises(NotFoundError):
        backend.read(PAGE)


def test_a_put_over_a_dangling_link_that_stays_inside_replaces_the_link(
    backend: FilesBackend, root: Path
) -> None:
    people = root / "wiki" / "people"
    people.mkdir(parents=True)
    (people / "ada.md").symlink_to("gone.md")
    backend.put(PAGE, b"y")
    assert not (people / "ada.md").is_symlink() and not (people / "gone.md").exists()
    assert backend.read(PAGE) == b"y"


@pytest.fixture
def swap_leaf_after_it_is_vetted(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Callable[[], None]]:
    """``(secret, arm)``: once armed, the next link check of ``ada.md`` is followed by the
    leaf being replaced with a symlink to a file outside, as a racing writer would."""
    secret = tmp_path / "secret"
    secret.write_text("keep")
    real = files_mod.paths.follow_leaf
    armed: list[bool] = []

    def follow_then_swap(parent_fd: int, leaf: str, roots: object) -> tuple[int, str, bool]:
        result = real(parent_fd, leaf, roots)  # type: ignore[arg-type]
        if armed and leaf == "ada.md":
            armed.clear()
            target = root / "wiki" / "people" / "ada.md"
            target.unlink(missing_ok=True)
            target.symlink_to(secret)
        return result

    monkeypatch.setattr(files_mod.paths, "follow_leaf", follow_then_swap)
    return secret, lambda: armed.append(True)


@pytest.mark.parametrize("operation", ["read", "read_stream", "stat"])
def test_a_leaf_swapped_for_a_link_after_the_check_is_never_read_through(
    backend: FilesBackend,
    swap_leaf_after_it_is_vetted: tuple[Path, Callable[[], None]],
    operation: str,
) -> None:
    """The open itself refuses a link (O_NOFOLLOW); read_stream let the raw ELOOP through."""
    _secret, arm = swap_leaf_after_it_is_vetted
    backend.put(PAGE, b"x")
    arm()
    with pytest.raises(BackendKeyError):
        result = getattr(backend, operation)(PAGE)
        if operation == "read_stream":
            result = b"".join(result)
        pytest.fail(f"read through the link: {result!r}")


def test_a_leaf_swapped_for_a_link_after_the_check_is_never_appended_through(
    backend: FilesBackend, swap_leaf_after_it_is_vetted: tuple[Path, Callable[[], None]]
) -> None:
    secret, arm = swap_leaf_after_it_is_vetted
    backend.put(PAGE, b"x")
    arm()
    with pytest.raises(BackendKeyError):
        backend.append(PAGE, b"INJECTED")
    assert secret.read_text() == "keep"


def test_a_planted_temporary_name_is_never_written_through(
    backend: FilesBackend, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The temporary file of a put is created exclusively and never through a link."""
    secret = tmp_path / "secret"
    secret.write_text("keep")
    people = root / "wiki" / "people"
    people.mkdir(parents=True)
    monkeypatch.setattr(FilesBackend, "_temp_name", staticmethod(lambda basename: ".planted.tmp"))
    (people / ".planted.tmp").symlink_to(secret)
    with pytest.raises(FileExistsError):
        backend.put(PAGE, b"INJECTED")
    assert secret.read_text() == "keep"
    assert (people / ".planted.tmp").is_symlink()


def test_a_key_that_names_a_directory_is_a_record_that_does_not_exist(
    backend: FilesBackend,
) -> None:
    """It raised IsADirectoryError and left the descriptor open (found by the review bot)."""
    backend.put(Key("raw", "notes/a.txt"), b"x")
    directory = Key("raw", "notes")
    before = _open_fds()
    for _ in range(5):
        with pytest.raises(NotFoundError):
            backend.read(directory)
        with pytest.raises(NotFoundError):
            backend.read_stream(directory)
        assert backend.stat(directory) is None
        assert backend.read_many([directory]) == {}
    assert _open_fds() == before
    assert not backend.delete(directory)


def test_only_a_write_that_renames_onto_the_name_asks_for_its_stored_spelling(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup costs an open of the entry (or a listing), so it is made only where the
    answer is used: ``put`` replaces the entry by rename and must keep the stored name, and
    ``stat`` reports the stored spelling in ``Meta.key`` (athenaeum#3513)."""
    asked: list[bool] = []
    real = files_mod.paths.resolve_beneath

    def spy(*args: object, **kw: object) -> tuple[int, str]:
        asked.append(bool(kw.get("stored_name", True)))
        return real(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(files_mod.paths, "resolve_beneath", spy)
    backend.put(PAGE, b"one")
    assert asked == [True]
    asked.clear()
    backend.read(PAGE)
    b"".join(backend.read_stream(PAGE))
    backend.append(Key("raw", "log.jsonl"), b"x\n")
    backend.move(PAGE, Key("pages", "people/bob.md"))
    backend.delete(Key("pages", "people/bob.md"))
    assert asked and not any(asked), asked
    asked.clear()
    backend.put(PAGE, b"one")
    asked.clear()
    backend.stat(PAGE)
    assert asked == [True]


def test_a_directory_is_never_made_or_removed_through_a_symlinked_parent(
    backend: FilesBackend, root: Path, tmp_path: Path
) -> None:
    """Directory addressing walks its parents like a key does: a symlinked parent is
    refused wherever it points, out of the location or back at its root."""
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (root / "raw").mkdir(parents=True)
    (root / "raw" / "link").symlink_to(outside, target_is_directory=True)
    (root / "raw" / "home").symlink_to(root, target_is_directory=True)
    for name in ("link/new", "home/new"):
        with pytest.raises(BackendKeyError):
            backend.ensure_dir(Key("raw", name))
    with pytest.raises(BackendKeyError):
        backend.remove_empty_dir(Key("raw", "link/sub"))
    assert (outside / "sub").is_dir()
    assert not (outside / "new").exists() and not (root / "new").exists()


def test_a_record_that_is_a_link_leaving_the_location_is_refused_by_every_operation(
    backend: FilesBackend, root: Path, tmp_path: Path
) -> None:
    """A link is judged by where it leads before anything is decided from it: a stat
    through the link would call it an existing record and let delete and move act on it."""
    secret = tmp_path / "secret"
    secret.write_text("keep")
    people = root / "wiki" / "people"
    people.mkdir(parents=True)
    (people / "ada.md").symlink_to(secret)
    other = Key("pages", "people/bob.md")
    operations = {
        "delete": lambda: backend.delete(PAGE),
        "move": lambda: backend.move(PAGE, other),
        "put": lambda: backend.put(PAGE, b"x", expect=None),
        "read": lambda: backend.read(PAGE),
        "stat": lambda: backend.stat(PAGE),
    }
    for name, operation in operations.items():
        with pytest.raises(BackendKeyError):
            operation()
            pytest.fail(f"{name} acted on a link that leaves the location")
    assert secret.read_text() == "keep"
    assert (people / "ada.md").is_symlink() and not (people / "bob.md").exists()
