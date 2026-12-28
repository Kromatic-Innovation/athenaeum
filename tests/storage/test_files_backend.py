# SPDX-License-Identifier: Apache-2.0
"""What the files backend promises beyond the shared conformance suite (athenaeum#3234):
durability, serialized compare-and-swap across threads and processes, versions,
permissions, symlinks and listing hygiene."""

from __future__ import annotations

import ast
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.intake import discover_raw_files
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import content_reader_for
from athenaeum.storage.backend import BackendKeyError, ConflictError, Key
from athenaeum.storage.backends import files as files_mod
from athenaeum.storage.backends.files import (
    KNOWLEDGE_ROOT_LAYOUT,
    FilesBackend,
    NamespaceLayout,
)

REPO_SRC = Path(files_mod.__file__).resolve().parents[3]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "knowledge"


@pytest.fixture
def backend(root: Path) -> FilesBackend:
    return FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT)


PAGE = Key("pages", "people/ada.md")


# -- a write killed between the temp file and the rename ---------------------------


def _run_killed_put(root: Path) -> subprocess.CompletedProcess[str]:
    script = textwrap.dedent(
        f"""
        import os, signal
        from athenaeum.storage.backend import Key
        from athenaeum.storage.backends import files

        def die(src, dst, dir_fd):
            os.kill(os.getpid(), signal.SIGKILL)

        files._replace = die
        files.FilesBackend({str(root)!r}).put(Key("pages", "people/ada.md"), b"NEW")
        """
    )
    return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)


def test_a_write_killed_before_the_rename_leaves_the_old_object_intact(
    backend: FilesBackend, root: Path
) -> None:
    old_version = backend.put(PAGE, b"OLD")

    result = _run_killed_put(root)

    assert result.returncode == -9, result.stderr
    # The process died with the temp file written and the rename not done.
    leftovers = [p.name for p in (root / "wiki" / "people").iterdir() if p.name.endswith(".tmp")]
    assert len(leftovers) == 1
    assert backend.read(PAGE) == b"OLD"
    assert backend.stat(PAGE).version == old_version  # type: ignore[union-attr]
    # The leftover is never listed, and a later write goes through.
    assert [m.key.name for m in backend.list("pages").items] == ["people/ada.md"]
    backend.put(PAGE, b"AFTER", expect=old_version)
    assert backend.read(PAGE) == b"AFTER"


def test_a_write_killed_before_the_rename_creates_nothing_for_a_new_key(
    backend: FilesBackend, root: Path
) -> None:
    result = _run_killed_put(root)
    assert result.returncode == -9, result.stderr
    assert backend.stat(PAGE) is None
    assert backend.list("pages").items == ()
    backend.put(PAGE, b"fresh", expect=None)


def test_a_failed_publish_removes_its_temp_file(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.put(PAGE, b"OLD")

    def boom(src: str, dst: str, dir_fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(files_mod, "_replace", boom)
    with pytest.raises(OSError, match="disk full"):
        backend.put(PAGE, b"NEW")
    assert backend.read(PAGE) == b"OLD"
    assert sorted(p.name for p in (root / "wiki" / "people").iterdir()) == ["ada.md"]


def test_a_write_fsyncs_the_file_then_renames_then_fsyncs_the_directory(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    real_fsync, real_replace = os.fsync, files_mod._replace

    def fsync(fd: int) -> None:
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        events.append(f"fsync-{kind}")
        real_fsync(fd)

    def replace(src: str, dst: str, dir_fd: int) -> None:
        events.append("rename")
        real_replace(src, dst, dir_fd)

    backend.put(PAGE, b"warm the directories")
    events.clear()
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(files_mod, "_replace", replace)
    backend.put(PAGE, b"x")
    assert events == ["fsync-file", "rename", "fsync-dir"]


# -- compare-and-swap is serialized -----------------------------------------------------


def _thread_cas_race(backend: FilesBackend, key: Key, count: int = 6) -> list[str | BaseException]:
    v0 = backend.put(key, b"base")
    barrier = threading.Barrier(count)
    results: list[str | BaseException] = [RuntimeError("did not finish")] * count

    def writer(i: int) -> None:
        barrier.wait()
        try:
            results[i] = backend.put(key, f"w{i}".encode(), expect=v0)
        except BaseException as exc:  # noqa: BLE001 - classified by the caller
            results[i] = exc

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def _widen_the_check_to_publish_window(monkeypatch: pytest.MonkeyPatch) -> None:
    real = files_mod._replace

    def slow_replace(src: str, dst: str, dir_fd: int) -> None:
        time.sleep(0.05)
        real(src, dst, dir_fd)

    monkeypatch.setattr(files_mod, "_replace", slow_replace)


def test_threads_racing_a_cas_have_exactly_one_winner_even_with_a_slow_publish(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    _widen_the_check_to_publish_window(monkeypatch)
    results = _thread_cas_race(backend, PAGE)
    assert sum(isinstance(r, str) for r in results) == 1, results
    assert sum(isinstance(r, ConflictError) for r in results) == 5, results


def test_the_race_test_catches_a_missing_lock(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: with the lock disabled the same race has several winners."""
    _widen_the_check_to_publish_window(monkeypatch)
    monkeypatch.setattr(files_mod, "_lock_fd", lambda fd: None)
    results = _thread_cas_race(backend, PAGE)
    assert sum(isinstance(r, str) for r in results) > 1, results


def _process_race(root: Path, count: int, *, create_only: bool) -> list[str]:
    start_at = time.time() + 1.5
    script = textwrap.dedent(
        f"""
        import sys, time
        from athenaeum.storage.backend import Key, ConflictError
        from athenaeum.storage.backends import files

        real = files._replace
        def slow(src, dst, dir_fd):
            time.sleep(0.05)
            real(src, dst, dir_fd)
        files._replace = slow

        be = files.FilesBackend({str(root)!r})
        key = Key("pages", "race.md")
        expect = None if {create_only!r} else sys.argv[2]
        while time.time() < {start_at!r}:
            time.sleep(0.001)
        try:
            be.put(key, sys.argv[1].encode(), expect=expect)
            print("won")
        except ConflictError:
            print("lost")
        """
    )
    version = ""
    if not create_only:
        version = FilesBackend(root).put(Key("pages", "race.md"), b"base")
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, f"w{i}", version],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(count)
    ]
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        outputs.append(out.strip())
    return outputs


def test_processes_racing_a_cas_have_exactly_one_winner(root: Path) -> None:
    outputs = _process_race(root, 5, create_only=False)
    assert sorted(outputs) == ["lost"] * 4 + ["won"], outputs


def test_processes_racing_a_create_have_exactly_one_winner(root: Path) -> None:
    outputs = _process_race(root, 5, create_only=True)
    assert sorted(outputs) == ["lost"] * 4 + ["won"], outputs


def test_no_lock_file_is_left_in_the_tree(backend: FilesBackend, root: Path) -> None:
    backend.put(PAGE, b"x")
    backend.put(PAGE, b"y")
    backend.delete(PAGE)
    assert sorted(p.name for p in (root / "wiki").rglob("*") if p.is_file()) == []


# -- versions ----------------------------------------------------------------------------


def test_a_version_has_mtime_size_inode_and_a_content_hash(
    backend: FilesBackend, root: Path
) -> None:
    backend.put(Key("raw", "a.md"), b"abc")
    st = (root / "raw" / "a.md").stat()
    version = backend.stat(Key("raw", "a.md")).version  # type: ignore[union-attr]
    stamp, digest = version.rsplit(":", 1)
    assert stamp == f"{st.st_mtime_ns}:3:{st.st_ino}"
    assert len(digest) == 32


@pytest.mark.parametrize(
    ("namespace", "name", "relative"),
    [
        ("pages", "a.md", "wiki/a.md"),
        ("state", "_stuck_files.json", "wiki/_stuck_files.json"),
        ("ledgers", "_drops.jsonl", "wiki/_drops.jsonl"),
        ("raw", "a.md", "raw/a.md"),
        ("quarantine", "src/a.md", "wiki/_quarantine/src/a.md"),
    ],
)
def test_an_in_place_edit_that_keeps_size_mtime_and_inode_changes_every_version(
    backend: FilesBackend, root: Path, namespace: str, name: str, relative: str
) -> None:
    """The ABA case: a rewrite that reuses the inode, size and a coarse mtime."""
    key = Key(namespace, name)
    version = backend.put(key, b"abc")
    path = root / relative
    st = path.stat()
    with open(path, "r+b") as fh:
        fh.write(b"xyz")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert backend.stat(key).version != version  # type: ignore[union-attr]
    with pytest.raises(ConflictError):
        backend.put(key, b"stale", expect=version)
    assert path.read_bytes() == b"xyz"


def test_a_stale_cas_after_an_in_place_edit_is_refused(backend: FilesBackend, root: Path) -> None:
    version = backend.put(Key("pages", "a.md"), b"abc")
    path = root / "wiki" / "a.md"
    st = path.stat()
    path.write_bytes(b"xyz")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    with pytest.raises(ConflictError):
        backend.put(Key("pages", "a.md"), b"mine", expect=version)
    assert path.read_bytes() == b"xyz"


# -- permissions ------------------------------------------------------------------------------


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@contextmanager
def _umask(value: int) -> Iterator[None]:
    old = os.umask(value)
    try:
        yield
    finally:
        os.umask(old)


@pytest.mark.parametrize(("umask", "expected"), [(0o022, 0o600), (0o077, 0o600), (0o000, 0o600)])
def test_a_new_file_is_0600_whatever_the_umask(
    backend: FilesBackend, root: Path, umask: int, expected: int
) -> None:
    with _umask(umask):
        backend.put(PAGE, b"x")
        backend.append(Key("ledgers", "_drops.jsonl"), b"x\n")
    assert _mode(root / "wiki" / "people" / "ada.md") == expected
    assert _mode(root / "wiki" / "_drops.jsonl") == expected


@pytest.mark.parametrize(("umask", "expected"), [(0o022, 0o644), (0o077, 0o600), (0o002, 0o664)])
def test_a_namespace_mode_is_the_creation_mode_and_the_umask_still_applies(
    root: Path, umask: int, expected: int
) -> None:
    layout = {"pages": NamespaceLayout("", mode=0o666)}
    be = FilesBackend(root, layout)
    with _umask(umask):
        be.put(Key("pages", "a.md"), b"x")
        be.append(Key("pages", "log"), b"x")
    assert _mode(root / "a.md") == expected & 0o666
    assert _mode(root / "log") == expected & 0o666


def test_the_default_namespace_mode_is_0600() -> None:
    assert all(layout.mode == 0o600 for layout in KNOWLEDGE_ROOT_LAYOUT.values())


@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_a_rewrite_keeps_a_pre_existing_0644_mode(
    backend: FilesBackend, root: Path, umask: int
) -> None:
    path = root / "wiki" / "people" / "ada.md"
    path.parent.mkdir(parents=True)
    path.write_text("legacy")
    path.chmod(0o644)
    with _umask(umask):
        backend.put(PAGE, b"y")
    assert path.read_bytes() == b"y"
    assert _mode(path) == 0o644


def test_a_rewrite_keeps_any_existing_mode(backend: FilesBackend, root: Path) -> None:
    backend.put(PAGE, b"x")
    path = root / "wiki" / "people" / "ada.md"
    path.chmod(0o640)
    backend.put(PAGE, b"y")
    assert _mode(path) == 0o640


def test_a_sensitive_location_writes_0600_files_and_0700_directories(
    root: Path,
) -> None:
    be = FilesBackend(root, {"pages": NamespaceLayout("", mode=0o666)}, sensitive=True)
    with _umask(0o000):
        be.put(Key("pages", "a/b/c.md"), b"x")
        be.append(Key("pages", "a/log"), b"x\n")
    assert _mode(root / "a" / "b" / "c.md") == 0o600
    assert _mode(root / "a" / "log") == 0o600
    assert _mode(root / "a") == 0o700
    assert _mode(root / "a" / "b") == 0o700
    (root / "a" / "b" / "c.md").chmod(0o644)
    be.put(Key("pages", "a/b/c.md"), b"y")
    assert _mode(root / "a" / "b" / "c.md") == 0o600


def test_native_append_appends_in_place(backend: FilesBackend, root: Path) -> None:
    key = Key("ledgers", "_drops.jsonl")
    backend.append(key, b"one\n")
    backend.append(key, b"two\n")
    assert (root / "wiki" / "_drops.jsonl").read_bytes() == b"one\ntwo\n"


# -- symlinks and listing hygiene ------------------------------------------------------------


def test_a_symlink_that_stays_inside_is_listed_and_one_that_leaves_is_skipped_and_reported(
    backend: FilesBackend, root: Path, tmp_path: Path
) -> None:
    backend.put(Key("pages", "real.md"), b"real")
    outside = tmp_path / "outside.md"
    outside.write_text("secret")
    wiki = root / "wiki"
    (wiki / "inside-link.md").symlink_to(wiki / "real.md")
    (wiki / "outside-link.md").symlink_to(outside)
    (wiki / "outside-dir-link.md").symlink_to(tmp_path, target_is_directory=True)

    page = backend.list("pages")

    assert [m.key.name for m in page.items] == ["inside-link.md", "real.md"]
    assert page.skipped == ("outside-dir-link.md", "outside-link.md")
    assert backend.read(Key("pages", "inside-link.md")) == b"real"
    with pytest.raises(BackendKeyError):
        backend.read(Key("pages", "outside-link.md"))
    with pytest.raises(BackendKeyError):
        backend.put(Key("pages", "outside-link.md"), b"x")
    assert outside.read_text() == "secret"


def test_git_metadata_and_leftover_temp_files_are_never_listed(
    backend: FilesBackend, root: Path
) -> None:
    backend.put(PAGE, b"x")
    (root / "wiki" / ".git").mkdir()
    (root / "wiki" / ".git" / "config").write_text("[core]")
    (root / "wiki" / "people" / ".ada.md.abcd1234.tmp").write_text("half")
    assert [m.key.name for m in backend.list("pages").items] == ["people/ada.md"]


def test_a_listing_with_a_directory_prefix_walks_only_that_directory(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a/1.md", "a/2.md", "b/1.md", "c/d/1.md"):
        backend.put(Key("pages", name), b"x")
    scanned: list[str] = []
    real = files_mod._scandir

    def spy(fd: int, display: str):
        scanned.append(os.path.basename(display))
        return real(fd, display)

    monkeypatch.setattr(files_mod, "_scandir", spy)
    page = backend.list("pages", "a/")
    assert [m.key.name for m in page.items] == ["a/1.md", "a/2.md"]
    assert scanned == ["a"]


def test_listing_a_namespace_whose_directory_does_not_exist_yet_is_empty(
    backend: FilesBackend,
) -> None:
    assert backend.list("raw").items == ()
    assert backend.stat(Key("raw", "x")) is None
    assert backend.delete(Key("raw", "x")) is False


# -- tier 0 -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "athenaeum/storage/backend.py",
        "athenaeum/storage/backends/memory.py",
        "athenaeum/storage/backends/files.py",
        "athenaeum/storage/conformance.py",
    ],
)
def test_the_backend_modules_import_only_the_standard_library_and_each_other(path: str) -> None:
    tree = ast.parse((REPO_SRC / path).read_text(encoding="utf-8"))
    allowed_athenaeum = {
        "athenaeum.clock",
        "athenaeum.storage",
        "athenaeum.storage.backend",
    }
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        for name in names:
            top = name.split(".")[0]
            if top == "athenaeum":
                assert name in allowed_athenaeum, f"{path} imports {name}"
            elif top != "__future__":
                assert top in sys.stdlib_module_names, f"{path} imports non-stdlib {name}"


def test_importing_the_backends_pulls_in_no_other_athenaeum_module() -> None:
    code = (
        "import sys\n"
        "import athenaeum.storage.backends.memory, athenaeum.storage.backends.files\n"
        "import athenaeum.storage.conformance\n"
        "extra = sorted(m for m in sys.modules if m.startswith('athenaeum') and m not in {\n"
        "    'athenaeum', 'athenaeum._rights_port', 'athenaeum.clock',\n"
        "    'athenaeum.storage', 'athenaeum.storage.backend',\n"
        "    'athenaeum.storage.backends', 'athenaeum.storage.backends.memory',\n"
        "    'athenaeum.storage.backends.files', 'athenaeum.storage.conformance',\n"
        "    'athenaeum.storage.paths'})\n"
        "assert not extra, extra\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# -- listing without reading (athenaeum#3444) ---------------------------------------------


@pytest.fixture
def aged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every file look old, so ``list`` is out of the racily-clean window."""
    monkeypatch.setattr(files_mod, "_now_ns", lambda: time.time_ns() + 3_600 * 10**9)


@contextmanager
def _no_reads() -> Iterator[None]:
    """Fail if the backend opens a file or hashes bytes inside the block."""

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("list must not open or hash a file")

    patch_open = pytest.MonkeyPatch()
    try:
        patch_open.setattr(files_mod, "open", boom, raising=False)
        patch_open.setattr(files_mod.hashlib, "sha256", boom)
        yield
    finally:
        patch_open.undo()


def test_list_neither_opens_nor_hashes_a_file(backend: FilesBackend, aged: None) -> None:
    for i in range(5):
        backend.put(Key("pages", f"p{i}.md"), b"x" * (i + 1))
    with _no_reads():
        page = backend.list("pages")
    assert [m.key.name for m in page.items] == [f"p{i}.md" for i in range(5)]
    assert [m.size for m in page.items] == [1, 2, 3, 4, 5]


def test_a_version_taken_from_list_satisfies_put_and_delete_expect(
    backend: FilesBackend, aged: None
) -> None:
    backend.put(PAGE, b"one")
    listed = backend.list("pages").items[0].version
    new = backend.put(PAGE, b"two", expect=listed)
    assert backend.read(PAGE) == b"two"
    listed = backend.list("pages").items[0].version
    assert backend.delete(PAGE, expect=listed) is True
    assert backend.stat(PAGE) is None
    assert isinstance(new, str)


def test_a_list_version_is_stable_while_nothing_changes(backend: FilesBackend, aged: None) -> None:
    backend.put(PAGE, b"one")
    first = backend.list("pages").items[0].version
    backend.stat(PAGE)  # reading the strong version must not change the listed form
    assert backend.list("pages").items[0].version == first


def test_a_list_version_goes_stale_when_the_object_is_replaced(
    backend: FilesBackend, aged: None
) -> None:
    backend.put(PAGE, b"one")
    listed = backend.list("pages").items[0].version
    backend.put(PAGE, b"two")
    with pytest.raises(ConflictError):
        backend.put(PAGE, b"stale", expect=listed)
    with pytest.raises(ConflictError):
        backend.delete(PAGE, expect=listed)
    assert backend.read(PAGE) == b"two"


def test_an_in_place_edit_that_restores_the_mtime_refuses_a_list_version(
    backend: FilesBackend, root: Path, aged: None
) -> None:
    """The ABA case again, for a version that carries no content hash: the
    inode, size and mtime are all put back, but ctime cannot be."""
    backend.put(PAGE, b"abc")
    listed = backend.list("pages").items[0].version
    path = root / "wiki" / "people" / "ada.md"
    st = path.stat()
    time.sleep(0.01)
    with open(path, "r+b") as fh:
        fh.write(b"xyz")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = path.stat()
    assert (after.st_mtime_ns, after.st_size, after.st_ino) == (
        st.st_mtime_ns,
        st.st_size,
        st.st_ino,
    )
    with pytest.raises(ConflictError):
        backend.put(PAGE, b"stale", expect=listed)
    with pytest.raises(ConflictError):
        backend.delete(PAGE, expect=listed)
    assert path.read_bytes() == b"xyz"


def test_a_cas_with_a_strong_version_hashes_only_when_the_stat_matches(
    backend: FilesBackend,
) -> None:
    version = backend.put(PAGE, b"abc")
    backend.put(PAGE, b"abcd")  # a new file: the stat no longer matches

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("a stat mismatch must refuse without hashing")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(files_mod.hashlib, "sha256", boom)
        with pytest.raises(ConflictError):
            backend.put(PAGE, b"stale", expect=version)


@pytest.mark.parametrize("token", ["", "garbage", "1:2:3", "stat:1:2:3", "a:b:c:d", "1:2:3:4:5"])
def test_a_malformed_version_is_a_conflict_not_a_parse_error(
    backend: FilesBackend, token: str
) -> None:
    backend.put(PAGE, b"abc")
    with pytest.raises(ConflictError):
        backend.put(PAGE, b"x", expect=token)
    with pytest.raises(ConflictError):
        backend.delete(PAGE, expect=token)


def test_listing_a_few_thousand_files_is_a_small_multiple_of_walk_and_stat(
    root: Path, aged: None
) -> None:
    count = 3000
    wiki = root / "wiki"
    for d in range(30):
        (wiki / f"d{d:02d}").mkdir(parents=True)
    for i in range(count):
        (wiki / f"d{i % 30:02d}" / f"p{i}.md").write_bytes(b"x" * 2048)
    backend = FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT)

    def walk_and_stat() -> int:
        total = 0
        for base, _dirs, files in os.walk(wiki):
            for name in files:
                total += os.stat(os.path.join(base, name)).st_size
        return total

    def best(fn: object, runs: int = 3) -> float:
        times = []
        for _ in range(runs):
            start = time.perf_counter()
            fn()  # type: ignore[operator]
            times.append(time.perf_counter() - start)
        return min(times)

    baseline = best(walk_and_stat)
    listed = best(lambda: backend.list("pages", limit=count))
    assert len(backend.list("pages", limit=count).items) == count
    # Reading every file costs well over 10x a walk; a generous 8x bound keeps CI calm.
    assert listed <= max(baseline * 8, 0.25), (listed, baseline)


# -- the public addressing API (athenaeum#3444) --------------------------------------------


@pytest.mark.parametrize(
    ("key", "relative"),
    [
        (Key("pages", "people/ada.md"), "wiki/people/ada.md"),
        (Key("queue", "_deferred_work.md"), "wiki/_deferred_work.md"),
        (Key("ledgers", "_verdicts/a.jsonl"), "wiki/_verdicts/a.jsonl"),
        (Key("ledgers", "_store_reviews/r.json"), "_store_reviews/r.json"),
        (Key("state", "registry.json"), "registry.json"),
        (Key("config", "wiki/_schema/person.yaml"), "wiki/_schema/person.yaml"),
        (Key("config", "athenaeum.yaml"), "athenaeum.yaml"),
        (Key("quarantine", "src/a.md"), "wiki/_quarantine/src/a.md"),
        (Key("quarantine", "_type_rejected/a.md"), "wiki/_type_rejected/a.md"),
        (Key("raw", "notes/x.txt"), "raw/notes/x.txt"),
    ],
)
def test_rel_path_and_key_for_round_trip_through_every_mount(
    backend: FilesBackend, key: Key, relative: str
) -> None:
    from pathlib import PurePosixPath

    assert backend.rel_path(key) == PurePosixPath(relative)
    assert backend.key_for(relative) == key
    assert backend.key_for(PurePosixPath(relative)) == key


@pytest.mark.parametrize(
    "relative",
    ["stray.txt", "wiki/notes.txt", "wiki/_Schema/x.yaml", "/abs/x.md", "wiki/../x", "", "."],
)
def test_key_for_is_none_for_a_path_no_namespace_owns(backend: FilesBackend, relative: str) -> None:
    assert backend.key_for(relative) is None


def test_rel_path_refuses_a_key_its_namespace_does_not_accept(backend: FilesBackend) -> None:
    with pytest.raises(BackendKeyError):
        backend.rel_path(Key("pages", "_hidden.md"))
    with pytest.raises(BackendKeyError):
        backend.rel_path(Key("nope", "x"))


def test_rel_path_names_the_file_the_backend_writes(backend: FilesBackend, root: Path) -> None:
    backend.put(PAGE, b"x")
    assert (root / backend.rel_path(PAGE)).read_bytes() == b"x"


def test_a_redirected_mount_has_no_path_under_the_root(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    layout = {**KNOWLEDGE_ROOT_LAYOUT, "side": NamespaceLayout(".side")}
    backend = FilesBackend(tmp_path / "root", layout, redirects={".side": str(elsewhere)})
    key = Key("side", "a/b.txt")
    backend.put(key, b"1")
    assert (elsewhere / "a" / "b.txt").read_bytes() == b"1"
    assert [m.key for m in backend.list("side").items] == [key]
    with pytest.raises(BackendKeyError, match="outside"):
        backend.rel_path(key)
    assert backend.key_for(".side/a/b.txt") is None


# -- racily clean files (athenaeum#3444) ---------------------------------------------------


def test_a_recently_written_file_is_listed_with_the_strong_version(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a clock that never leaves the racy window, however slow the machine
    monkeypatch.setattr(files_mod, "_now_ns", lambda: 0)
    backend.put(PAGE, b"abc")
    listed = backend.list("pages").items[0].version
    assert not listed.startswith("stat:")
    assert listed == backend.stat(PAGE).version  # type: ignore[union-attr]


def test_an_old_file_is_listed_with_the_stat_version(backend: FilesBackend, aged: None) -> None:
    backend.put(PAGE, b"abc")
    assert backend.list("pages").items[0].version.startswith("stat:")


def test_a_racy_listed_version_refuses_a_same_stat_rewrite(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The coarse-clock case: a same-size rewrite in the same tick leaves the whole
    stat equal. Model it by serving the old stat for the rewritten file. A stat-only
    token would pass; the strong token a racy file is listed with must not."""
    backend.put(PAGE, b"AAAA")
    path = root / "wiki" / "people" / "ada.md"
    old = path.stat()
    # List "now", however long a loaded machine takes to get here: past the window the
    # file is not racy and gets the stat token.
    monkeypatch.setattr(files_mod, "_now_ns", lambda: max(old.st_mtime_ns, old.st_ctime_ns))
    listed = backend.list("pages").items[0].version
    assert not listed.startswith("stat:")
    path.write_bytes(b"BBBB")
    real = FilesBackend._stat_regular
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            FilesBackend,
            "_stat_regular",
            lambda self, t: old if t.leaf == path.name else real(self, t),
        )
        with pytest.raises(ConflictError):
            backend.put(PAGE, b"stale", expect=listed)
        with pytest.raises(ConflictError):
            backend.delete(PAGE, expect=listed)
    assert path.read_bytes() == b"BBBB"


def test_the_racy_window_is_measured_from_the_newer_of_mtime_and_ctime(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.put(PAGE, b"abc")
    path = root / "wiki" / "people" / "ada.md"
    st = path.stat()
    # mtime is old, ctime (just now) is not: still racy.
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns - 10**11))
    assert not backend.list("pages").items[0].version.startswith("stat:")
    # A clock far behind the file (a timestamp in the future) is racy too.
    monkeypatch.setattr(files_mod, "_now_ns", lambda: 0)
    assert not backend.list("pages").items[0].version.startswith("stat:")


def test_key_for_logs_a_path_a_mount_accepts_but_a_key_cannot_hold(
    backend: FilesBackend, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger=files_mod.__name__):
        assert backend.key_for("raw/back\\slash.txt") is None
    assert "not addressable" in caplog.text


def test_stat_asks_for_the_stored_spelling_of_the_leaf(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills the mutant that reports the caller's spelling in ``Meta.key`` (athenaeum#3513).

    Linux cannot reach two spellings of one file, so the request for the stored
    spelling is pinned here and the folding volume run is in ``test_leases.py``.
    """
    backend.put(PAGE, b"x", expect=None)
    seen: list[bool] = []
    real = backend._resolve

    def spy(*args: object, **kw: object) -> tuple[int, str]:
        seen.append(bool(kw["stored_name"]))
        return real(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(backend, "_resolve", spy)
    meta = backend.stat(PAGE)
    assert meta is not None and meta.key == PAGE
    assert seen == [True]


# -- athenaeum#4280: one file that cannot be read does not fail the listing ------------

OTHER = Key("pages", "people/grace.md")


@pytest.fixture(params=["mtime-ahead-of-the-clock", "clock-inside-the-window"])
def unreadable(
    backend: FilesBackend,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[Path]:
    """PAGE, mode 000 and inside the racy window, beside a readable OTHER."""
    backend.put(PAGE, b"abc")
    backend.put(OTHER, b"def")
    path = root / "wiki" / "people" / "ada.md"
    if request.param == "mtime-ahead-of-the-clock":
        later = time.time() + 86_400
        os.utime(path, (later, later))
    else:
        monkeypatch.setattr(files_mod, "_now_ns", lambda: 0)
    path.chmod(0)
    yield path
    path.chmod(0o644)


def test_an_unreadable_file_is_listed_beside_the_others(
    backend: FilesBackend, unreadable: Path
) -> None:
    listed = {meta.key.name: meta for meta in backend.list("pages").items}
    assert set(listed) == {PAGE.name, OTHER.name}
    assert listed[PAGE.name].size == 3
    assert listed[PAGE.name].version.startswith("unknown:")
    assert not listed[OTHER.name].version.startswith("unknown:")
    with pytest.raises(PermissionError):
        backend.read(PAGE)


def test_an_unknown_version_is_never_taken_as_the_content(
    backend: FilesBackend, unreadable: Path
) -> None:
    first, second = (backend.list("pages", PAGE.name).items[0].version for _ in range(2))
    assert first != second  # a cache comparing the two reads again
    assert not backend.version_matches(PAGE, first)
    with pytest.raises(ConflictError):
        backend.put(PAGE, b"xyz", expect=first)
    with pytest.raises(ConflictError):
        backend.delete(PAGE, expect=first)
    unreadable.chmod(0o644)
    assert not backend.version_matches(PAGE, first)  # nor once it can be read
    assert unreadable.read_bytes() == b"abc"


def test_a_folder_that_cannot_be_read_still_fails_the_listing(
    backend: FilesBackend, root: Path
) -> None:
    backend.put(PAGE, b"abc")
    folder = root / "wiki" / "people"
    folder.chmod(0)
    try:
        with pytest.raises(PermissionError):
            backend.list("pages")
    finally:
        folder.chmod(0o755)


def test_a_containment_refusal_still_fails_the_listing(
    backend: FilesBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.put(PAGE, b"abc")
    monkeypatch.setattr(files_mod, "_now_ns", lambda: 0)

    def refuse(*args: object, **kwargs: object) -> None:
        raise BackendKeyError("resolves outside the location")

    monkeypatch.setattr(FilesBackend, "_read_state", refuse)
    with pytest.raises(BackendKeyError):
        backend.list("pages")


def test_raw_intake_is_still_found_beside_an_unreadable_file(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    notes = root / "raw" / "notes"
    (root / "wiki").mkdir(parents=True)
    notes.mkdir(parents=True)
    names = ["20261201T000000Z-aaaa1111.md", "20261201T000000Z-bbbb2222.md"]
    for name in names:
        (notes / name).write_text("A note.\n", encoding="utf-8")
    later = time.time() + 86_400
    os.utime(notes / names[0], (later, later))
    (notes / names[0]).chmod(0)
    try:
        with acting_as(Caller.system("cli")):
            found = discover_raw_files(
                storage.facade_for(root), {}, reader=content_reader_for(root, {})
            )
        assert sorted(raw.path.name for raw in found) == names
    finally:
        (notes / names[0]).chmod(0o644)
