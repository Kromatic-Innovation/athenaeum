# SPDX-License-Identifier: Apache-2.0
"""The shared rolling undo area (athenaeum#3617): one window, private, never in a store."""

from __future__ import annotations

import os
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import _cmd_run
from athenaeum.config import resolve_undo_window_days
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local, undo
from athenaeum.storage.facade import StorageFacade, open_store
from athenaeum.storage.routing import Ref
from tests.storage.facade_support import _store_locations  # noqa: F401

DAY = 86400.0
NOW = 1_800_000_000.0
SECRET = b"UNDO-MARKER-the-bytes-that-must-stay-out-of-the-store\n"
PAGE = Ref("raw", "auto-memory/proj/note.md")


@pytest.fixture(autouse=True)
def _owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _open(tmp_path: Path, history: str) -> tuple[StorageFacade, Path, Path]:
    root = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    store = open_store({"storage": {"history": history}}, root, create=True, cache_dir=cache)
    return store, root, cache


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def _area_dir(cache: Path) -> Path:
    return cache / "undo"


def _files_with(base: Path, marker: bytes) -> list[Path]:
    found = []
    for dirpath, _dirs, names in os.walk(base):
        for name in names:
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            if marker in path.read_bytes():
                found.append(path)
    return found


# -- the window key ---------------------------------------------------------------------


def test_window_key_defaults_to_seven_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATHENAEUM_UNDO_WINDOW_DAYS", raising=False)
    assert resolve_undo_window_days(None) == 7
    assert resolve_undo_window_days({"librarian": {"undo_window_days": 3}}) == 3
    assert resolve_undo_window_days({"librarian": {"undo_window_days": True}}) == 7
    assert resolve_undo_window_days({"librarian": {"undo_window_days": 0}}) == 7
    monkeypatch.setenv("ATHENAEUM_UNDO_WINDOW_DAYS", "2")
    assert resolve_undo_window_days({"librarian": {"undo_window_days": 3}}) == 2


def test_policy_doc_names_the_key() -> None:
    text = (Path(__file__).parents[2] / "docs/design/undo-window.md").read_text()
    assert "librarian.undo_window_days" in text


# -- put and restore --------------------------------------------------------------------


@pytest.mark.parametrize("history", ["git", "none"])
def test_put_and_restore_round_trip_keeps_mode(tmp_path: Path, history: str) -> None:
    store, root, cache = _open(tmp_path, history)
    store.put(PAGE, SECRET)
    on_disk = root / "raw/auto-memory/proj/note.md"
    os.chmod(on_disk, 0o640)

    undo_id = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW)
    store.delete(PAGE)
    assert not on_disk.exists()

    assert undo.restore_undo(store, undo_id, cache_dir=cache) == PAGE
    assert store.read(PAGE) == SECRET
    assert stat.S_IMODE(on_disk.stat().st_mode) == 0o640


def test_entry_records_original_path_and_time(tmp_path: Path) -> None:
    store, root, cache = _open(tmp_path, "none")
    store.put(PAGE, SECRET)
    undo_id = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW)
    header, data = undo._read_entry(undo_id, cache)
    assert data == SECRET
    assert header["path"] == str(root / "raw/auto-memory/proj/note.md")
    assert header["time"] == NOW
    assert header["ref"]["name"] == PAGE.name


def test_restore_of_an_unknown_or_malformed_id_is_refused(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "none")
    for bad in ("../../etc/passwd", "x", "000000000000001-zzzzzzzz", ""):
        with pytest.raises(undo.UndoError):
            undo.restore_undo(store, bad, cache_dir=cache)
    with pytest.raises(undo.UndoError):
        undo.restore_undo(store, "000000000000001-00000000", cache_dir=cache)


@pytest.mark.parametrize("history", ["git", "none"])
def test_find_undo_lists_the_entries_of_one_ref_newest_first(
    tmp_path: Path, history: str
) -> None:
    store, _root, cache = _open(tmp_path, history)
    other = Ref("raw", "auto-memory/proj/other.md")
    store.put(PAGE, SECRET)
    store.put(other, b"other")
    first = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW)
    undo.put_undo(store, other, cache_dir=cache, now=NOW + 1)
    second = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW + 2)
    (_area_dir(cache) / "notes.txt").write_text("not an entry")
    (_area_dir(cache) / "000000000000001-deadbeef.undo").write_bytes(b"no header")

    assert undo.find_undo(PAGE, cache_dir=cache) == [second, first]
    assert undo.find_undo(Ref("raw", "auto-memory/proj/none.md"), cache_dir=cache) == []
    assert undo.find_undo(PAGE, cache_dir=tmp_path / "no-cache") == []


@pytest.mark.parametrize("history", ["git", "none"])
def test_a_file_in_no_namespace_is_copied_by_path_and_restored_there(
    tmp_path: Path, history: str
) -> None:
    _store, root, cache = _open(tmp_path, history)
    loose = root / "loose-page.md"  # a store's own root: no namespace owns it
    loose.write_bytes(SECRET)
    os.chmod(loose, 0o640)

    undo_id = undo.put_undo_file(loose, cache_dir=cache, now=NOW)
    loose.unlink()

    assert undo.restore_undo(_store, undo_id, cache_dir=cache) is None
    assert loose.read_bytes() == SECRET
    assert stat.S_IMODE(loose.stat().st_mode) == 0o640
    assert len(_files_with(_area_dir(cache), SECRET)) == 1
    with pytest.raises(undo.UndoError):
        undo.put_undo_file(root / "absent.md", cache_dir=cache)


@pytest.mark.parametrize("history", ["git", "none"])
def test_a_store_file_named_by_its_path_is_copied_and_found_by_that_path(
    tmp_path: Path, history: str
) -> None:
    """``put_undo_for_path`` / ``find_undo_for_path`` take the place of ``as_ref(path)``
    for a file named by its path (athenaeum#3919)."""
    store, root, cache = _open(tmp_path, history)
    ref = Ref("raw", "auto-memory/proj/a.md")
    store.put(ref, SECRET)
    path = root / "raw" / "auto-memory" / "proj" / "a.md"

    undo_id = undo.put_undo_for_path(store, path, cache_dir=cache, now=NOW, refuse_outside=True)

    assert undo.find_undo_for_path(store, path, cache_dir=cache) == [undo_id]
    assert undo.read_undo(undo_id, cache_dir=cache) == SECRET


@pytest.mark.parametrize("history", ["git", "none"])
def test_refuse_outside_copies_nothing_for_a_path_no_namespace_owns(
    tmp_path: Path, history: str
) -> None:
    store, root, cache = _open(tmp_path, history)
    loose = root / "loose-page.md"
    loose.write_bytes(SECRET)

    with pytest.raises(ValueError):
        undo.put_undo_for_path(store, loose, cache_dir=cache, refuse_outside=True)
    with pytest.raises(ValueError):
        undo.find_undo_for_path(store, loose, cache_dir=cache)
    assert _files_with(_area_dir(cache), SECRET) == []
    # Without it, the file is copied by its path as before.
    assert undo.put_undo_for_path(store, loose, cache_dir=cache, now=NOW)
    assert len(_files_with(_area_dir(cache), SECRET)) == 1


# -- location, modes, and never in the store --------------------------------------------


@pytest.mark.parametrize("history", ["git", "none"])
def test_undo_copy_is_only_in_the_shared_area_and_never_in_store_history(
    tmp_path: Path, history: str
) -> None:
    store, root, cache = _open(tmp_path, history)
    store.put(PAGE, SECRET)
    undo.put_undo(store, PAGE, cache_dir=cache, now=NOW)

    area = _area_dir(cache)
    inside = _files_with(area, SECRET)
    assert len(inside) == 1
    # The only copy of the bytes outside the store's own object is in the area.
    holders = _files_with(tmp_path, SECRET)
    allowed = {root / "raw/auto-memory/proj/note.md", *inside}
    stray = [p for p in holders if p not in allowed and ".git/objects" not in p.as_posix()]
    assert stray == []
    if history == "git":
        _git(root, "add", "-A")
        assert "undo" not in _git(root, "ls-files")
        assert _git(root, "status", "--porcelain").count(".undo") == 0
        for blob in _git(root, "rev-list", "--objects", "--all").splitlines():
            assert ".undo" not in blob


def test_area_modes_are_private(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "none")
    store.put(PAGE, SECRET)
    undo.put_undo(store, PAGE, cache_dir=cache, now=NOW)
    area = _area_dir(cache)
    assert stat.S_IMODE(area.stat().st_mode) == 0o700
    entries = list(area.iterdir())
    assert entries and all(stat.S_IMODE(e.stat().st_mode) == 0o600 for e in entries)


def test_area_inside_a_store_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    store = open_store(
        {"storage": {"history": "none"}}, root, create=True, cache_dir=root / "inner-cache"
    )
    store.put(PAGE, SECRET)
    with pytest.raises(local.LocalRefusal):
        undo.put_undo(store, PAGE, cache_dir=root / "inner-cache", now=NOW)
    assert _files_with(root, SECRET) == [root / "raw/auto-memory/proj/note.md"]


def test_undo_area_kind_is_private_cache_dir_kind() -> None:
    kind = local.kind(undo.UNDO_AREA_KIND)
    assert (kind.private, kind.anchor, kind.shape, kind.relpath) == (True, "cache", "dir", "undo")


# -- purge -------------------------------------------------------------------------------


def test_purge_removes_only_entries_older_than_the_window_and_is_idempotent(
    tmp_path: Path,
) -> None:
    store, _root, cache = _open(tmp_path, "none")
    store.put(PAGE, SECRET)
    old = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW - 8 * DAY)
    edge = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW - 7 * DAY + 60)
    new = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW - 60)

    assert undo.purge_undo(None, cache_dir=cache, now=NOW) == [old]
    assert undo.purge_undo(None, cache_dir=cache, now=NOW) == []
    remaining = {p.name for p in _area_dir(cache).iterdir()}
    assert remaining == {edge + ".undo", new + ".undo"}


def test_purge_uses_the_configured_window(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "none")
    store.put(PAGE, SECRET)
    a = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW - 2 * DAY)
    cfg = {"librarian": {"undo_window_days": 1}}
    assert undo.purge_undo(cfg, cache_dir=cache, now=NOW) == [a]


def test_purge_leaves_foreign_names_and_never_leaves_the_area(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "none")
    store.put(PAGE, SECRET)
    undo.put_undo(store, PAGE, cache_dir=cache, now=NOW - 30 * DAY)
    area = _area_dir(cache)
    (area / "notes.txt").write_text("keep")
    outside = tmp_path / "outside.undo"
    outside.write_text("keep")
    (area / "000000000000001-deadbeef.undo").symlink_to(outside)

    assert len(undo.purge_undo(None, cache_dir=cache, now=NOW)) == 2
    assert (area / "notes.txt").exists()
    assert outside.read_text() == "keep"


def test_purge_rejects_a_nonsense_window(tmp_path: Path) -> None:
    with pytest.raises(undo.UndoError):
        undo.purge_undo(None, window_days=0, cache_dir=tmp_path / "cache", now=NOW)


def test_purge_with_no_area_is_a_noop(tmp_path: Path) -> None:
    assert undo.purge_undo(None, cache_dir=tmp_path / "cache", now=NOW) == []


def _fill(cache: Path, expired: int, fresh: int = 1) -> Path:
    """An area with that many entries, and its directory."""
    local.area(undo.UNDO_AREA_KIND, cache_dir=cache).put("notes.txt", b"keep")
    area = _area_dir(cache)
    for n in range(expired + fresh):
        ms = int((NOW - (30 if n < expired else 1) * DAY) * 1000) + n
        (area / f"{ms:015d}-{n:08x}.undo").write_bytes(b'{"ref": null, "path": "/x"}\nbody')
    return area


@pytest.fixture
def directory_reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Each directory opened or listed from here on."""
    seen: list[str] = []
    for name in ("open", "scandir", "listdir"):

        def counted(*args: Any, _real: Any = getattr(os, name), **kwargs: Any) -> Any:
            seen.append(_real.__name__)
            return _real(*args, **kwargs)

        monkeypatch.setattr(os, name, counted)
    yield seen


def test_a_purge_reads_no_more_directories_for_more_entries(
    tmp_path: Path, directory_reads: list[str]
) -> None:
    """athenaeum#4592: each entry was checked against each store location again."""
    for n in range(10):
        (tmp_path / f"store{n}").mkdir()
        local.register_store_location(tmp_path / f"store{n}")
    reads = []
    for expired, fresh in ((2, 1), (200, 1), (200, 500)):
        cache = tmp_path / f"cache-{expired}-{fresh}"
        _fill(cache, expired, fresh)
        directory_reads.clear()
        assert len(undo.purge_undo(None, cache_dir=cache, now=NOW)) == expired
        reads.append(len(directory_reads))
    assert reads[0] == reads[1] == reads[2]


def test_a_store_location_costs_one_directory_read_and_not_the_way_up(
    tmp_path: Path, directory_reads: list[str]
) -> None:
    cache = tmp_path / "cache"
    _fill(cache, 1)
    area = local.area(undo.UNDO_AREA_KIND, cache_dir=cache)
    reads = []
    for n in range(12):
        (tmp_path / f"store{n}").mkdir()
        local.register_store_location(tmp_path / f"store{n}")
        directory_reads.clear()
        assert area.present("notes.txt")
        reads.append(len(directory_reads))
    assert reads[11] - reads[0] == 11


def test_a_purge_stopped_halfway_leaves_a_usable_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _root, cache = _open(tmp_path, "none")
    store.put(PAGE, SECRET)
    area = _fill(cache, 5, 0)
    kept = undo.put_undo(store, PAGE, cache_dir=cache, now=NOW)
    unlink, done = os.unlink, []

    def stopped(*args: Any, **kwargs: Any) -> None:
        if len(done) == 2:
            raise KeyboardInterrupt
        done.append(args)
        unlink(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", stopped)
        with pytest.raises(KeyboardInterrupt):
            undo.purge_undo(None, cache_dir=cache, now=NOW)

    assert len(list(area.glob("*.undo"))) == 4
    assert undo.read_undo(kept, cache_dir=cache) == SECRET
    assert len(undo.purge_undo(None, cache_dir=cache, now=NOW)) == 3
    assert {p.name for p in area.iterdir()} == {f"{kept}.undo", "notes.txt"}


def test_a_purge_of_an_area_inside_a_store_removes_nothing(tmp_path: Path) -> None:
    area = _fill(tmp_path / "cache", 3)
    local.register_store_location(tmp_path)
    with pytest.raises(local.LocalRefusal):
        undo.purge_undo(None, cache_dir=tmp_path / "cache", now=NOW)
    assert len(list(area.glob("*.undo"))) == 4


def test_delete_all_takes_the_names_delete_takes_and_follows_no_link(tmp_path: Path) -> None:
    area_dir = _fill(tmp_path / "cache", 0, 0)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a").write_text("keep")
    (area_dir / "link").symlink_to(outside)
    (area_dir / "leaf").symlink_to(outside / "a")
    area = local.area(undo.UNDO_AREA_KIND, cache_dir=tmp_path / "cache")
    area.put("sub/a", b"x")

    area.delete_all(["leaf", "sub/a", "gone", "nowhere/a"])
    for name in ("link/a", "../outside/a", "/etc/hosts"):
        with pytest.raises(local.LocalRefusal):
            area.delete_all([name])

    assert (outside / "a").read_text() == "keep"
    assert area.list() == ["notes.txt"]


# -- nightly wiring ----------------------------------------------------------------------


def test_nightly_run_purges_the_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store, root, cache = _open(tmp_path, "none")
    store.put(PAGE, SECRET)
    undo.put_undo(store, PAGE, cache_dir=cache, now=time.time() - 30 * DAY)
    kept = undo.put_undo(store, PAGE, cache_dir=cache)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    with caplog.at_level("INFO"):
        _cmd_run._purge_undo_area(store, cache)
    assert caplog.messages == ["removing 1 expired undo entries", "purged 1 expired undo entries"]
    assert [p.name for p in _area_dir(cache).iterdir()] == [kept + ".undo"]


def test_nightly_purge_failure_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(undo, "purge_undo", boom)
    _cmd_run._purge_undo_area(open_test_store(tmp_path), tmp_path / "cache")


def test_no_module_writes_an_undo_copy_outside_the_shared_area() -> None:
    """Nothing but the storage module registers or writes the undo kind."""
    src = Path(__file__).parents[2] / "src" / "athenaeum"
    users = [
        p.relative_to(src).as_posix()
        for p in src.rglob("*.py")
        if '"undo_area"' in p.read_text() or "UNDO_AREA_KIND" in p.read_text()
    ]
    assert sorted(users) == ["storage/local.py", "storage/registry.py", "storage/undo.py"]
