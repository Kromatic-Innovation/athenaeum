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

        def die(src, dst):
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

    def boom(src: str, dst: str) -> None:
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

    def replace(src: str, dst: str) -> None:
        events.append("rename")
        real_replace(src, dst)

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

    def slow_replace(src: str, dst: str) -> None:
        time.sleep(0.05)
        real(src, dst)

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
        def slow(src, dst):
            time.sleep(0.05)
            real(src, dst)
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
    real = os.scandir

    def spy(path: str):  # type: ignore[no-untyped-def]
        scanned.append(os.path.basename(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", spy)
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
        "    'athenaeum', 'athenaeum.clock', 'athenaeum.storage', 'athenaeum.storage.backend',\n"
        "    'athenaeum.storage.backends', 'athenaeum.storage.backends.memory',\n"
        "    'athenaeum.storage.backends.files', 'athenaeum.storage.conformance'})\n"
        "assert not extra, extra\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
