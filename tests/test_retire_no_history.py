# SPDX-License-Identifier: Apache-2.0
"""Retirement on every storage medium: a shared undo copy first (athenaeum#3164, athenaeum#3618).

Every retirement site copies what it removes into the shared undo area before it removes
it, whatever the store: a git repository, a synced folder (``storage.history: none``) or a
plain directory (no repository, history not declared). No site refuses because the store
has no history. A copy that cannot be written keeps the content in place. Under ``none``
no git call is made; under ``git`` with a repository the existing snapshot commits stay.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.corrections import retire_batch
from athenaeum.rules import drop_raw_file, retire_compiled_raw_file
from athenaeum.storage import facade_for, restore_undo


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


KINDS = ["git", "synced", "plain"]
HISTORY = {"git": "git", "synced": "none", "plain": "git"}


@pytest.fixture
def git_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `git` shim that records every call and fails, so any git use is visible."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    log = tmp_path / "git-calls.log"
    exe = bindir / "git"
    exe.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit 1\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def _kb(tmp_path: Path, history: str, kind: str | None = None) -> Path:
    root = tmp_path / "kb"
    root.mkdir()
    (root / "athenaeum.yaml").write_text(
        f"storage:\n  history: {history}\nrecall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
        encoding="utf-8",
    )
    if kind == "git":
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "seed"], check=True)
    return root


def _kind_kb(tmp_path: Path, kind: str) -> Path:
    return _kb(tmp_path, HISTORY[kind], kind)


def _file(root: Path, name: str) -> Path:
    path = root / "raw" / "graph-writer" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")
    return path


def _undo_entries() -> list[Path]:
    return sorted((Path(os.environ["ATHENAEUM_CACHE_DIR"]) / "undo").glob("*.undo"))


def _entries_for(path: Path) -> list[Path]:
    """The undo entries recorded for the file at *path*.

    Since athenaeum#3790 the storage layer also copies every page an operation replaces,
    so the area can hold entries for other objects of the same run.
    """
    wanted = os.path.abspath(path)
    found = []
    for entry in _undo_entries():
        header = json.loads(entry.read_bytes().partition(b"\n")[0])
        if os.path.abspath(header["path"]) == wanted:
            found.append(entry)
    return found


def _assert_undo_restores(root: Path, path: Path, expected: bytes) -> None:
    """One undo entry holds *expected*, and ``restore_undo`` writes exactly those bytes back."""
    entries = _entries_for(path)
    assert len(entries) == 1, entries
    assert entries[0].read_bytes().endswith(expected)
    assert not path.exists()
    restore_undo(facade_for(root), entries[0].stem, cache_dir=entries[0].parent.parent)
    assert path.read_bytes() == expected


def _auto_memory_root(root: Path) -> tuple[Path, list[Any]]:
    from athenaeum.merge import merge_clusters_to_wiki
    from tests.test_librarian_auto_memory import _raw_file, _write_am, _write_clusters

    scope = root / "raw" / "auto-memory" / "-Users-tristankromer-Code-home"
    _write_am(
        scope,
        "user_tristan_berlin_address.md",
        name="Tristan Berlin address",
        session="sess-berlin",
        turn=3,
        body="Tristan lives in Berlin, Germany.",
    )
    _write_clusters(
        root,
        [
            {
                "cluster_id": "home-0001",
                "member_paths": ["-Users-tristankromer-Code-home/user_tristan_berlin_address.md"],
                "centroid_score": 1.0,
                "rationale": "singleton",
            }
        ],
    )
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    return _raw_file(root), merge_clusters_to_wiki(_store(root))


class TestHistoryNone:
    def test_batch_retired_without_git(self, tmp_path: Path, git_calls: Path) -> None:
        root = _kb(tmp_path, "none")
        first, second = _file(root, "a.jsonl"), _file(root, "b.jsonl")
        assert retire_batch(_store(root), first) is True
        assert retire_batch(_store(root), second) is True
        assert not first.exists() and not second.exists()
        assert not git_calls.exists()
        assert len(_undo_entries()) == 2

    def test_batch_retired_even_when_a_repository_exists(self, tmp_path: Path) -> None:
        """Branches on the declared value, not on whether `.git` exists."""
        root = _kb(tmp_path, "none")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        batch = _file(root, "a.jsonl")
        assert retire_batch(_store(root), batch) is True
        assert not batch.exists()
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], capture_output=True
        )
        assert head.returncode != 0  # nothing was committed
        assert len(_undo_entries()) == 1

    def test_rules_retire_without_git(self, tmp_path: Path, git_calls: Path) -> None:
        root = _kb(tmp_path, "none")
        first, second = _file(root, "a.jsonl"), _file(root, "b.jsonl")
        assert retire_compiled_raw_file(_store(root), first, rule_tag="t@1") is True
        assert retire_compiled_raw_file(_store(root), second, rule_tag="t@1") is True
        assert not first.exists() and not second.exists()
        assert not git_calls.exists()
        assert len(_undo_entries()) == 2

    def test_raw_retirement_without_git(self, tmp_path: Path, git_calls: Path) -> None:
        from athenaeum.retire import run_retire_pass
        from tests.test_librarian_auto_memory import _raw_file

        root = _kb(tmp_path, "none")
        _raw, entries = _auto_memory_root(root)
        report = run_retire_pass(entries, facade_for(root))
        assert not _raw_file(root).exists()
        assert len(report.moved) == 1
        assert not git_calls.exists()
        assert len(_entries_for(_raw_file(root))) == 1


class TestPlainDirectoryNoLongerRefuses:
    """History declared ``git`` but no repository: the three sites used to refuse."""

    def test_batch_retires(self, tmp_path: Path) -> None:
        root = _kb(tmp_path, "git")
        batch = _file(root, "a.jsonl")
        assert retire_batch(_store(root), batch) is True
        assert not batch.exists()

    def test_rules_retires(self, tmp_path: Path) -> None:
        root = _kb(tmp_path, "git")
        raw = _file(root, "a.jsonl")
        assert retire_compiled_raw_file(_store(root), raw, rule_tag="t@1") is True
        assert not raw.exists()

    def test_raw_retirement_retires(self, tmp_path: Path) -> None:
        from athenaeum.retire import run_retire_pass

        root = _kb(tmp_path, "git")
        raw, entries = _auto_memory_root(root)
        report = run_retire_pass(entries, facade_for(root))
        assert not raw.exists()
        assert len(report.moved) == 1


@pytest.mark.parametrize("kind", KINDS)
class TestUndoCopyAtEverySite:
    """One undo copy per site, on a git store, a synced folder and a plain directory."""

    def test_retire_pass_undo_copy_restores(self, tmp_path: Path, kind: str) -> None:
        from athenaeum.retire import run_retire_pass

        root = _kind_kb(tmp_path, kind)
        raw, entries = _auto_memory_root(root)
        before = raw.read_bytes()
        report = run_retire_pass(entries, facade_for(root))
        assert len(report.moved) == 1
        # The medium's own backup stays where the store has history, and only there.
        log = (
            subprocess.run(
                ["git", "-C", str(root), "log", "--format=%s"], capture_output=True, text=True
            ).stdout
            if kind == "git"
            else ""
        )
        assert ("move-then-retire" in log) is (kind == "git")
        _assert_undo_restores(root, raw, before)

    def test_retire_pass_given_the_store_runs(self, tmp_path: Path, kind: str) -> None:
        """athenaeum#3919: the knowledge store itself, not its path, runs the same pass.

        A facade answers ``capabilities`` per location (a method); the pass used to read
        ``.capabilities.versioned`` off it and raise ``AttributeError``.
        """
        from athenaeum.retire import run_retire_pass

        root = _kind_kb(tmp_path, kind)
        raw, entries = _auto_memory_root(root)
        before = raw.read_bytes()
        report = run_retire_pass(entries, facade_for(root))
        assert len(report.moved) == 1
        assert not raw.exists()
        log = (
            subprocess.run(
                ["git", "-C", str(root), "log", "--format=%s"], capture_output=True, text=True
            ).stdout
            if kind == "git"
            else ""
        )
        assert ("move-then-retire" in log) is (kind == "git")
        _assert_undo_restores(root, raw, before)

    def test_correction_batch_undo_copy_restores(self, tmp_path: Path, kind: str) -> None:
        root = _kind_kb(tmp_path, kind)
        batch = _file(root, "a.jsonl")
        assert retire_batch(_store(root), batch) is True
        _assert_undo_restores(root, batch, b"x\n")

    def test_shape_rules_retire_undo_copy_restores(self, tmp_path: Path, kind: str) -> None:
        root = _kind_kb(tmp_path, kind)
        raw = _file(root, "a.jsonl")
        assert retire_compiled_raw_file(_store(root), raw, rule_tag="t@1") is True
        _assert_undo_restores(root, raw, b"x\n")

    def test_shape_rules_drop_undo_copy_restores(self, tmp_path: Path, kind: str) -> None:
        root = _kind_kb(tmp_path, kind)
        raw = _file(root, "a.jsonl")
        assert drop_raw_file(_store(root), raw, rule_tag="t@1") is True
        _assert_undo_restores(root, raw, b"x\n")

    def test_librarian_raw_removal_undo_copy_restores(self, tmp_path: Path, kind: str) -> None:
        from athenaeum.librarian import _remove_raw_with_undo

        root = _kind_kb(tmp_path, kind)
        raw = _file(root, "a.jsonl")
        facade = facade_for(root)
        _remove_raw_with_undo(facade, raw, Path(os.environ["ATHENAEUM_CACHE_DIR"]))
        _assert_undo_restores(root, raw, b"x\n")


def _no_undo(*_args: object, **_kwargs: object) -> str:
    raise OSError("the undo area is not writable")


@pytest.mark.parametrize("kind", KINDS)
class TestUndoCopyFailureKeepsTheContent:
    """Copy-then-remove: when the undo copy cannot be written nothing is removed."""

    def test_correction_batch(
        self, tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("athenaeum.corrections.put_undo_for_path", _no_undo)
        root = _kind_kb(tmp_path, kind)
        batch = _file(root, "a.jsonl")
        assert retire_batch(_store(root), batch) is False
        assert batch.exists()

    def test_shape_rules(self, tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("athenaeum.rules.put_undo_for_path", _no_undo)
        root = _kind_kb(tmp_path, kind)
        raw = _file(root, "a.jsonl")
        assert retire_compiled_raw_file(_store(root), raw, rule_tag="t@1") is False
        assert raw.exists()

    def test_retire_pass_keeps_the_member(
        self, tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.retire import SKIP, run_retire_pass

        monkeypatch.setattr("athenaeum.retire.put_undo_for_path", _no_undo)
        root = _kind_kb(tmp_path, kind)
        raw, entries = _auto_memory_root(root)
        report = run_retire_pass(entries, facade_for(root))
        assert raw.exists()
        assert report.moved == []
        assert any(d.disposition == SKIP for d in report.dispositions)

    def test_librarian_raw_removal(
        self, tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.librarian import _remove_raw_with_undo

        monkeypatch.setattr("athenaeum.storage.put_undo_for_path", _no_undo)
        root = _kind_kb(tmp_path, kind)
        raw = _file(root, "a.jsonl")
        with pytest.raises(OSError, match="no undo copy"):
            _remove_raw_with_undo(facade_for(root), raw, None)
        assert raw.exists()


class TestHistoryReadingCommands:
    @pytest.mark.parametrize(
        "argv",
        [
            ["storage", "move-type", "--undo", "no-such-record"],
            ["recover-parked", "restore", "--manifest", "m.jsonl"],
            ["pii-restore"],
        ],
    )
    def test_reports_no_history_and_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
    ) -> None:
        from athenaeum.cli import main

        root = _kb(tmp_path, "none")
        (root / "wiki").mkdir()
        flag = "--knowledge-root" if argv[0] == "pii-restore" else "--path"
        assert main([*argv, flag, str(root)]) == 0
        assert "no history" in capsys.readouterr().out

    def test_undo_under_git_is_unchanged(self, tmp_path: Path) -> None:
        from athenaeum.cli import main

        root = _kb(tmp_path, "git")
        assert main(["storage", "move-type", "--undo", "no-such-record", "--path", str(root)]) != 0


def _hold_raw(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Register a raw hold (athenaeum#3178) that keeps every existing raw file out of commits."""
    from athenaeum.storage.backends import git as git_backend

    def hold(repo: Path, rels: list[str]) -> list[str]:
        return [r for r in rels if r.startswith("raw/") and (Path(repo) / r).is_file()]

    monkeypatch.setitem(git_backend._RAW_HOLDS, root.resolve(), hold)
    # Opening a store with screening off clears the registry; keep this hold in place.
    monkeypatch.setattr(git_backend, "set_raw_hold", lambda *_a, **_k: None)
    monkeypatch.setattr("athenaeum.storage.facade.set_raw_hold", lambda *_a, **_k: None)
    monkeypatch.setattr("athenaeum.raw_screening.set_raw_hold", lambda *_a, **_k: None)


def test_retire_pass_with_a_held_raw_member_completes_and_never_commits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#3618: a held (never tracked) member is copied to the undo area and removed;
    the pass commits the wiki change instead of aborting on ``git add`` of a deleted path."""
    from athenaeum.retire import run_retire_pass

    root = _kind_kb(tmp_path, "git")
    raw, entries = _auto_memory_root(root)
    before = raw.read_bytes()
    _hold_raw(monkeypatch, root)
    report = run_retire_pass(entries, facade_for(root))
    assert len(report.moved) == 1
    assert report.committed is True
    assert not raw.exists()
    tracked = subprocess.run(
        ["git", "-C", str(root), "log", "--all", "--name-only", "--format="],
        capture_output=True,
        text=True,
    ).stdout
    assert "raw/auto-memory" not in tracked
    assert "wiki/" in tracked
    _assert_undo_restores(root, raw, before)


@pytest.mark.parametrize("site", ["compiled", "drop", "batch"])
def test_a_non_default_cache_dir_holds_the_undo_copy(tmp_path: Path, site: str) -> None:
    """athenaeum#3618: a caller's cache dir is where the undo copy lands, not the default."""
    from athenaeum.rules import drop_raw_file

    root = _kb(tmp_path, "none")
    path = _file(root, "a.jsonl")
    cache = tmp_path / "elsewhere"
    if site == "compiled":
        assert retire_compiled_raw_file(_store(root), path, rule_tag="t@1", cache_dir=cache) is True
    elif site == "drop":
        assert drop_raw_file(_store(root), path, rule_tag="t@1", cache_dir=cache) is True
    else:
        assert retire_batch(_store(root), path, cache_dir=cache) is True
    assert not path.exists()
    assert len(list((cache / "undo").glob("*.undo"))) == 1
    assert _undo_entries() == []
