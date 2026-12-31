# SPDX-License-Identifier: Apache-2.0
"""The local face checks the directory it writes in, not only the path it was given
(athenaeum#3505).

Every write of a machine-local kind makes two store-location checks: one on the path,
when the accessor is built and before each write, and one on the *open directory
descriptor* the write then uses. The second is what a directory swapped for a symlink
between the first check and the write cannot get past. A review deleted every one of the
descriptor checks and the suite stayed green; these tests are the ones that would have
failed. Each swaps the kind's directory for a symlink into a store at the last moment
before the write opens it, and requires a refusal with nothing written to the store.
"""

from __future__ import annotations

import inspect
import logging
import os
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from athenaeum.storage import local, paths
from tests.env_contract import require

ALL_APIS = tuple(sorted(local.APIS - {"config"}))


@pytest.fixture(autouse=True)
def _no_store_locations() -> Iterator[None]:
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    path.mkdir()
    local.register_store_location(path)
    return path


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    return tmp_path / "cache"


@pytest.fixture
def kinds() -> Iterator[None]:
    local.register_kind("g_file", private=True, relpath="g/file.json", apis=ALL_APIS)
    local.register_kind("g_dir", private=True, relpath="g-area", shape="dir", apis=ALL_APIS)
    yield
    for name in ("g_file", "g_dir"):
        local._unregister_kind(name)


@pytest.fixture
def swap_before_the_open(store: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], None]:
    """Arm a swap of *directory* for a symlink to the store, made after every path-level
    check has passed: at the moment the write opens the directory it will use."""
    armed: list[Path] = []
    real_open_parent = local._open_parent

    def swap_then_open(path: Path) -> int:
        while armed:
            directory = armed.pop()
            directory.rename(directory.with_name(directory.name + ".moved"))
            directory.symlink_to(store, target_is_directory=True)
        return real_open_parent(path)

    monkeypatch.setattr(local, "_open_parent", swap_then_open)
    return armed.append


def _nothing_reached(store: Path) -> bool:
    return list(store.iterdir()) == []


def _use_lock(cache: Path) -> None:
    with local.lock("g_file", cache_dir=cache):
        pass


WRITES: dict[str, Callable[[Path], object]] = {
    "ledger.append": lambda cache: local.ledger("g_file", cache_dir=cache).append({"a": 1}),
    "log.append": lambda cache: local.log("g_file", cache_dir=cache).append("line"),
    "log_handler": lambda cache: local.log_handler("g_file", cache_dir=cache),
    "sqlite": lambda cache: local.sqlite("g_file", cache_dir=cache),
    "lock": _use_lock,
    "state.put": lambda cache: local.state("g_file", cache_dir=cache).put({"a": 1}, expect=None),
    "secret.write": lambda cache: local.secret("g_file", cache_dir=cache).write(b"s"),
}


@pytest.mark.parametrize("write", WRITES.values(), ids=WRITES.keys())
def test_a_directory_swapped_for_a_symlink_after_the_check_cannot_redirect_a_file_kind(
    write: Callable[[Path], object],
    cache: Path,
    store: Path,
    kinds: None,
    swap_before_the_open: Callable[[Path], None],
) -> None:
    (cache / "g").mkdir(parents=True)
    swap_before_the_open(cache / "g")
    with pytest.raises(local.LocalRefusal, match="store location"):
        write(cache)
    assert _nothing_reached(store)


def test_a_directory_swapped_for_a_symlink_after_the_check_cannot_redirect_an_area_put(
    cache: Path, store: Path, kinds: None, swap_before_the_open: Callable[[Path], None]
) -> None:
    area = local.area("g_dir", cache_dir=cache)
    area.put("first", b"x")
    swap_before_the_open(cache / "g-area")
    with pytest.raises(local.LocalRefusal, match="store location"):
        area.put("second", b"y")
    assert _nothing_reached(store)


def test_a_directory_swapped_for_a_symlink_after_the_check_cannot_redirect_a_temp_put(
    store: Path, swap_before_the_open: Callable[[Path], None]
) -> None:
    scratch = local.temp()
    directory = scratch.path
    try:
        swap_before_the_open(directory)
        with pytest.raises(local.LocalRefusal, match="store location"):
            scratch.put("x", b"y")
        assert _nothing_reached(store)
    finally:
        directory.unlink()
        directory.with_name(directory.name + ".moved").rename(directory)
        scratch.close()


def test_a_directory_swapped_for_a_symlink_after_the_check_cannot_redirect_an_export(
    tmp_path: Path, store: Path, swap_before_the_open: Callable[[Path], None]
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    swap_before_the_open(out)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.export(out / "report.json").write(b"{}")
    assert _nothing_reached(store)


def test_a_directory_swapped_for_a_symlink_after_the_check_cannot_redirect_a_secret_delete(
    cache: Path, store: Path, kinds: None, swap_before_the_open: Callable[[Path], None]
) -> None:
    """The delete would otherwise unlink the store's file of the same name."""
    secret = local.secret("g_file", cache_dir=cache)
    secret.write(b"s")
    (store / "file.json").write_text("store content")
    swap_before_the_open(cache / "g")
    with pytest.raises(local.LocalRefusal, match="store location"):
        secret.delete()
    assert (store / "file.json").read_text() == "store content"


def test_a_leaf_swapped_for_a_symlink_after_the_chase_is_refused_not_followed(
    cache: Path, store: Path, kinds: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file itself is opened without following a link, so a link planted between the
    link chase and the open is a refusal, never a write through it."""
    target = store / "page.md"
    target.write_text("store content")
    real_chase = paths.chase_leaf

    def chase_then_plant(parent_fd: int, leaf: str) -> tuple[int, str, bool]:
        result = real_chase(parent_fd, leaf)
        os.symlink(target, leaf, dir_fd=parent_fd)
        return result

    monkeypatch.setattr(paths, "chase_leaf", chase_then_plant)
    with pytest.raises(local.LocalRefusal, match="symlink"):
        local.ledger("g_file", cache_dir=cache).append({"a": 1})
    assert target.read_text() == "store content"


@pytest.mark.parametrize("opener", ["_write_atomic", "_open_checked"])
def test_the_descriptor_check_cannot_be_left_out_by_omission(opener: str) -> None:
    """``guard`` has no default: a write that does not say which kind it guards is a
    TypeError, not an unguarded write. Only the two settings files that are
    in the store by design pass ``None``."""
    guard = inspect.signature(getattr(local, opener)).parameters["guard"]
    assert guard.default is inspect.Parameter.empty
    assert guard.kind is inspect.Parameter.KEYWORD_ONLY
    lock_guard = inspect.signature(local._FileLock.__init__).parameters["guard"]
    assert lock_guard.default is inspect.Parameter.empty


def test_only_the_two_settings_files_in_the_store_are_written_unguarded(
    tmp_path: Path, store: Path
) -> None:
    local.write_config(store, "a: 1\n")  # the config file lives in the store, by design
    assert local.read_config(store) == "a: 1\n"
    # So does the record of its settings. Both are written whole under a new name and renamed:
    # a link of the file's name is replaced, not followed.
    record = store / local.SETTINGS_RECORD_RELPATH
    record.parent.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("mine\nsections: storage\n", encoding="utf-8")
    record.symlink_to(outside)
    local.write_settings_record(store, frozenset({"privacy"}))
    assert outside.read_text(encoding="utf-8") == "mine\nsections: storage\n"
    assert not record.is_symlink()
    assert local.settings_record(store) == {"privacy", "storage"}
    writers = (local.write_config, local.write_settings_record)
    assert [inspect.getsource(writer).count("guard=None") for writer in writers] == [1, 1]
    assert inspect.getsource(local).count("guard=None") == 2, "only those two may pass guard=None"


@pytest.mark.parametrize("store_exists", [True, False])
def test_a_path_the_kernel_cannot_resolve_is_treated_as_inside_the_store(
    tmp_path: Path, cache: Path, store_exists: bool
) -> None:
    """Not provably outside is refused, whether or not the store directory exists yet."""
    location = tmp_path / "knowledge"
    if store_exists:
        location.mkdir()
    local.register_store_location(location)
    (tmp_path / "loopa").symlink_to("loopb")
    (tmp_path / "loopb").symlink_to("loopa")
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger("audit_log", cache_dir=cache, override=tmp_path / "loopa" / "k.jsonl")


def test_a_case_alias_of_a_store_that_does_not_exist_yet_is_refused(
    tmp_path: Path, cache: Path
) -> None:
    """Quine's probe: before ``athenaeum init`` made the store, ``KNOWLEDGE/logs/k.jsonl``
    was accepted as a ledger path and the append then created the store directory."""
    require("case_folding_volume")
    location = tmp_path / "knowledge"
    local.register_store_location(location)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger("audit_log", cache_dir=cache, override=location / "k.jsonl")
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger(
            "audit_log", cache_dir=cache, override=tmp_path / "KNOWLEDGE" / "logs" / "k.jsonl"
        )
    assert not location.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root passes every permission check")
def test_a_kind_under_an_ancestor_that_can_only_be_searched_still_works(
    tmp_path: Path, store: Path
) -> None:
    """Every accessor raised PermissionError here: the containment check opened ``..``
    for reading on its way up."""
    locked = tmp_path / "a711"
    cache = locked / "b" / "cache"
    cache.mkdir(parents=True)
    locked.chmod(0o111)
    try:
        ledger = local.ledger("audit_log", cache_dir=cache)
        ledger.append({"a": 1})
        assert ledger.read() == [{"a": 1}]
    finally:
        locked.chmod(0o755)


# --- the descriptor checks of remove, delete and fresh (athenaeum#3518 review) ------------


def test_host_file_remove_checks_the_directory_it_unlinks_in(
    tmp_path: Path, store: Path, swap_before_the_open: Callable[[Path], None]
) -> None:
    home = tmp_path / "home"
    state = home / ".local" / "state" / "athenaeum"
    state.mkdir(parents=True)
    (store / "schedule-run.log").write_text("a store page")
    victim = local.host_file("schedule_run_log", home=home)
    swap_before_the_open(state)
    with pytest.raises(local.LocalRefusal, match="store location"):
        victim.remove()
    assert (store / "schedule-run.log").read_text() == "a store page"


def test_text_delete_checks_the_directory_it_unlinks_in(
    cache: Path, store: Path, swap_before_the_open: Callable[[Path], None]
) -> None:
    cache.mkdir()
    (store / "disabled").write_text("a store page")
    target = local.text("kill_switch", cache_dir=cache)
    swap_before_the_open(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        target.delete()
    assert (store / "disabled").read_text() == "a store page"


def test_sqlite_fresh_checks_the_directory_it_removes_from(
    cache: Path, store: Path, swap_before_the_open: Callable[[Path], None]
) -> None:
    cache.mkdir()
    (store / "wiki-index.db").write_text("a store page")
    swap_before_the_open(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.sqlite("wiki_index", cache_dir=cache, fresh=True)
    assert (store / "wiki-index.db").read_text() == "a store page"


# ---------------------------------------------------------------------------
# athenaeum#3513: reopen-by-path windows, hardlinks, Area follow-ups
# ---------------------------------------------------------------------------


def _record(text: str = "hello") -> logging.LogRecord:
    return logging.LogRecord("t", logging.INFO, __file__, 1, text, None, None)


def test_log_handler_reopens_through_the_checked_open_after_close(
    cache: Path, store: Path, kinds: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills the mutant ``_open`` that falls back to ``super()._open()`` (a path reopen that
    follows a link planted after the check) or one that only checks on construction."""
    handler = local.log_handler("g_file", cache_dir=cache)
    log_file = cache / "g" / "file.json"
    handler.close()  # the next emit reopens lazily
    target = store / "page.md"
    target.write_text("store content")
    log_file.unlink()
    log_file.write_text("")
    # The path-level guard sees an ordinary file; the link lands only afterwards.
    real_guard = local._guard
    swapped: list[bool] = []

    def guard_then_swap(k: local.Kind, path: Path) -> None:
        real_guard(k, path)
        if not swapped:
            swapped.append(True)
            log_file.unlink()
            log_file.symlink_to(target)

    monkeypatch.setattr(local, "_guard", guard_then_swap)
    monkeypatch.setattr(logging, "raiseExceptions", False)
    handler.emit(_record())
    assert target.read_text() == "store content"


def test_log_handler_stream_is_built_on_a_checked_descriptor(
    cache: Path, store: Path, kinds: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every open of the handler's stream, the first and the one after ``close()``, goes
    through ``_open_checked``."""
    opened: list[Path] = []
    real = local._open_checked

    def spy(path: Path, flags: int, mode: int, *, guard: str | None) -> int:
        opened.append(path)
        return real(path, flags, mode, guard=guard)

    handler = local.log_handler("g_file", cache_dir=cache)
    monkeypatch.setattr(local, "_open_checked", spy)
    try:
        handler._open().close()  # construction path
        handler.close()
        handler.emit(_record("again"))  # lazy reopen
    finally:
        handler.close()
    assert len(opened) == 2
    assert "again" in (cache / "g" / "file.json").read_text()


def test_log_handler_open_refuses_a_file_swapped_for_a_symlink_into_the_store(
    cache: Path, store: Path, kinds: None
) -> None:
    handler = local.log_handler("g_file", cache_dir=cache)
    handler.close()
    log_file = cache / "g" / "file.json"
    target = store / "page.md"
    target.write_text("store content")
    log_file.unlink()
    log_file.symlink_to(target)
    with pytest.raises(local.LocalRefusal, match="store location"):
        handler._open()
    assert target.read_text() == "store content"


def test_sqlite_refuses_a_database_swapped_between_the_check_and_the_connect(
    cache: Path, kinds: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills the mutant that drops the identity comparison after ``sqlite3.connect``."""
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"")
    before = outside.stat()
    real_connect = sqlite3.connect
    db = cache / "g" / "file.json"

    def swap_then_connect(*args: object, **kw: object) -> sqlite3.Connection:
        db.unlink()
        db.symlink_to(outside)
        return real_connect(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(local.sqlite3, "connect", swap_then_connect)
    with pytest.raises(local.LocalRefusal, match="replaced"):
        local.sqlite("g_file", cache_dir=cache)
    after = outside.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_sqlite_read_only_refuses_a_database_swapped_before_the_connect(
    cache: Path, kinds: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local.sqlite("g_file", cache_dir=cache).close()
    outside = tmp_path / "outside.db"
    sqlite3.connect(outside).close()
    real_connect = sqlite3.connect
    db = cache / "g" / "file.json"

    def swap_then_connect(*args: object, **kw: object) -> sqlite3.Connection:
        db.unlink()
        db.symlink_to(outside)
        return real_connect(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(local.sqlite3, "connect", swap_then_connect)
    with pytest.raises(local.LocalRefusal, match="replaced"):
        local.sqlite("g_file", cache_dir=cache, read_only=True)


def test_sqlite_unswapped_still_connects(cache: Path, kinds: None) -> None:
    conn = local.sqlite("g_file", cache_dir=cache)
    conn.execute("CREATE TABLE t (a)")
    conn.close()
    local.sqlite("g_file", cache_dir=cache, read_only=True).close()


def _hardlinked(cache: Path, tmp_path: Path, relative: str) -> Path:
    """Make ``cache/relative`` a second name of a file outside the cache."""
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("outside\n")
    target = cache / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    os.link(outside, target)
    return outside


HARDLINK_APPENDS: dict[str, Callable[[Path], object]] = {
    "ledger.append": lambda cache: local.ledger("g_file", cache_dir=cache).append({"a": 1}),
    "log.append": lambda cache: local.log("g_file", cache_dir=cache).append("line"),
    "ledger.ensure_writable": lambda cache: local.ledger(
        "g_file", cache_dir=cache
    ).ensure_writable(),
    "log_handler": lambda cache: local.log_handler("g_file", cache_dir=cache),
}


@pytest.mark.parametrize("append", HARDLINK_APPENDS.values(), ids=HARDLINK_APPENDS.keys())
def test_an_append_refuses_a_file_with_another_hard_link(
    append: Callable[[Path], object], cache: Path, tmp_path: Path, kinds: None
) -> None:
    """Kills the mutant that omits the ``st_nlink`` check: the write would land in the
    outside file through its second name."""
    outside = _hardlinked(cache, tmp_path, "g/file.json")
    with pytest.raises(local.LocalRefusal, match="hard link"):
        append(cache)
    assert outside.read_text() == "outside\n"


def test_area_append_refuses_a_file_with_another_hard_link(
    cache: Path, tmp_path: Path, kinds: None
) -> None:
    outside = _hardlinked(cache, tmp_path, "g-area/obj")
    with pytest.raises(local.LocalRefusal, match="hard link"):
        local.area("g_dir", cache_dir=cache).append("obj", b"x")
    assert outside.read_text() == "outside\n"


def test_export_append_refuses_a_file_with_another_hard_link(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("outside\n")
    out = tmp_path / "out.txt"
    os.link(outside, out)
    with pytest.raises(local.LocalRefusal, match="hard link"):
        local.export(out).append(b"x")
    assert outside.read_text() == "outside\n"


def test_an_append_to_an_ordinary_file_is_not_refused(cache: Path, kinds: None) -> None:
    local.ledger("g_file", cache_dir=cache).append({"a": 1})
    local.ledger("g_file", cache_dir=cache).append({"a": 2})
    local.area("g_dir", cache_dir=cache).append("obj", b"x")
    assert len(local.ledger("g_file", cache_dir=cache).read()) == 2


def test_area_list_does_not_follow_a_symlinked_subdirectory(
    cache: Path, tmp_path: Path, kinds: None
) -> None:
    """Kills the mutant that tests ``entry.is_dir()`` (following links) instead of the
    no-follow check: the far directory's files would be listed as ``link/name``."""
    area = local.area("g_dir", cache_dir=cache)
    area.put("top", b"x")
    far = tmp_path / "far"
    far.mkdir()
    (far / "secret").write_text("s")
    (cache / "g-area" / "link").symlink_to(far, target_is_directory=True)
    assert area.list() == ["top"]


def test_area_read_refuses_a_symlinked_leaf(cache: Path, tmp_path: Path, kinds: None) -> None:
    """Kills the mutant that drops ``O_NOFOLLOW`` from the read."""
    area = local.area("g_dir", cache_dir=cache)
    area.put("top", b"x")
    far = tmp_path / "far.txt"
    far.write_text("far content")
    (cache / "g-area" / "leaf").symlink_to(far)
    with pytest.raises(local.LocalRefusal, match="symlink"):
        area.read("leaf")


def test_area_append_on_a_symlinked_leaf_is_a_refusal_not_a_bare_oserror(
    cache: Path, tmp_path: Path, kinds: None
) -> None:
    """``LocalRefusal`` is not an ``OSError``, so a fail-open ``except OSError`` around an
    append cannot swallow the refusal into success."""
    assert not issubclass(local.LocalRefusal, OSError)
    area = local.area("g_dir", cache_dir=cache)
    area.put("top", b"x")
    far = tmp_path / "far.txt"
    far.write_text("far content")
    (cache / "g-area" / "leaf").symlink_to(far)
    with pytest.raises(local.LocalRefusal, match="symlink"):
        area.append("leaf", b"more")
    assert far.read_text() == "far content"


def test_area_list_refuses_a_directory_swapped_for_a_symlink_to_a_store(
    cache: Path, store: Path, kinds: None
) -> None:
    """Kills the mutant that lists by path: the store's names would be returned although
    every content operation on the swapped directory is refused."""
    area = local.area("g_dir", cache_dir=cache)
    area.put("mine", b"x")
    (store / "page.md").write_text("store content")
    held = cache / "g-area"
    held.rename(cache / "g-area.moved")
    held.symlink_to(store, target_is_directory=True)
    with pytest.raises(local.LocalRefusal, match="store location"):
        area.read("page.md")
    with pytest.raises(local.LocalRefusal, match="store location"):
        area.list()


def test_area_list_of_an_absent_directory_is_empty(cache: Path, kinds: None) -> None:
    assert local.area("g_dir", cache_dir=cache).list() == []


def test_area_list_lists_one_level_down(cache: Path, kinds: None) -> None:
    area = local.area("g_dir", cache_dir=cache)
    area.put("a", b"1")
    area.put("d/b", b"2")
    assert area.list() == ["a", "d/b"]
