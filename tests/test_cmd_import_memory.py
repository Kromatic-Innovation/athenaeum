# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum import-memory`` (issue athenaeum#2316).

No test in this module makes a real compile call (issue athenaeum#2316
ruling 5) — every call to :func:`run_import` substitutes a fake
``compile_fn``. Fixtures write memory files under ``tmp_path`` only; no
``/home``, ``/Users``, or ``~`` path literal appears anywhere here.

``TestDefaultCompileBatch`` (issue athenaeum#2582) is the one exception to
"every call substitutes a fake ``compile_fn``": it calls the REAL
:func:`_default_compile_batch` directly, with only its own deepest
dependency — :func:`athenaeum.librarian.run` itself — patched to a
recording/sentinel-detecting stand-in, never a real compile call.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum._cmd_import_memory import (
    EXIT_INCOMPLETE,
    _cmd_import_memory,
    _default_compile_batch,
    _is_imported,
    _pending_files,
    _stage_file,
    check_provider_usable,
    load_state,
    run_import,
    save_state,
    select_projects,
)
from athenaeum.memory_discovery import MemoryFile, ProjectMemory, discover_project_memories


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _retire_everything(knowledge_root: Path, **_: object) -> int:
    """A ``compile_fn`` fake that simulates a FULLY successful real compile:
    the default-on move-then-retire pass unlinks every raw file it
    processes. Every ``run_import`` test whose fixture wants "the compile
    succeeded for everything staged" uses this rather than a bare
    ``lambda *a, **k: 0`` — a fake that leaves staged files in place is
    indistinguishable, post-fix, from one where intake silently dropped
    them (see ``TestRunImport.test_file_silently_skipped_by_intake_is_not_
    marked_imported``), so "succeeded" fakes must actually remove what they
    claim to have compiled.
    """
    for p in (knowledge_root / "raw" / "auto-memory").rglob("*.md"):
        p.unlink()
    return 0


def _discover(tmp_path: Path, projects: dict[str, list[str]]) -> list[ProjectMemory]:
    """Write *projects* (scope -> list of filenames) under a fresh projects
    root and return what :func:`discover_project_memories` finds."""
    root = tmp_path / "claude-projects"
    for scope, filenames in projects.items():
        for name in filenames:
            _write(root / scope / "memory" / name, "content of " + name)
    return discover_project_memories(root)


class TestSelectProjects:
    def test_cli_projects_skip_the_picker(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"], "proj-b": ["MEMORY.md"]})
        picker_called = []
        selected, unknown = select_projects(
            discovered, ["proj-a"], picker=lambda d: picker_called.append(d) or []
        )
        assert [p.scope for p in selected] == ["proj-a"]
        assert unknown == []
        assert picker_called == []

    def test_unknown_cli_project_is_reported(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        selected, unknown = select_projects(discovered, ["does-not-exist"])
        assert selected == []
        assert unknown == ["does-not-exist"]

    def test_no_cli_projects_uses_picker_with_nothing_preselected(
        self, tmp_path: Path
    ) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"], "proj-b": ["MEMORY.md"]})

        seen = []

        def fake_picker(projects: list[ProjectMemory]) -> list[str]:
            seen.append([p.scope for p in projects])
            return []  # AC4: blank input selects nothing.

        selected, unknown = select_projects(discovered, None, picker=fake_picker)
        assert selected == []
        assert seen == [["proj-a", "proj-b"]]

    def test_picker_selection_is_honoured(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"], "proj-b": ["MEMORY.md"]})
        selected, _ = select_projects(discovered, None, picker=lambda d: ["proj-b"])
        assert [p.scope for p in selected] == ["proj-b"]


class TestResumableState:
    def test_round_trip(self, tmp_path: Path) -> None:
        state = load_state(tmp_path)
        f = MemoryFile(path=Path("/x/MEMORY.md"), size_bytes=10, mtime=123.0)
        assert not _is_imported(state, "proj-a", f)
        state["imported"]["proj-a/MEMORY.md"] = {
            "size_bytes": 10,
            "mtime": 123.0,
            "imported_at": "2026-11-11T00:00:00Z",
        }
        save_state(tmp_path, state)

        reloaded = load_state(tmp_path)
        assert _is_imported(reloaded, "proj-a", f)

    def test_changed_source_file_is_pending_again(self, tmp_path: Path) -> None:
        state = load_state(tmp_path)
        state["imported"]["proj-a/MEMORY.md"] = {
            "size_bytes": 10,
            "mtime": 123.0,
            "imported_at": "x",
        }
        changed = MemoryFile(path=Path("/x/MEMORY.md"), size_bytes=99, mtime=999.0)
        assert not _is_imported(state, "proj-a", changed)

    def test_corrupt_state_file_fails_open(self, tmp_path: Path) -> None:
        (tmp_path / "import_memory_state.json").write_text("{not json", encoding="utf-8")
        state = load_state(tmp_path)
        assert state == {"version": 1, "imported": {}}

    def test_state_file_is_private_after_write_and_overwrite(self, tmp_path: Path) -> None:
        # Mode regression (athenaeum#3253): the old atomic writer made it 0600.
        path = tmp_path / "import_memory_state.json"
        save_state(tmp_path, {"version": 1, "imported": {}})
        assert (path.stat().st_mode & 0o777) == 0o600
        save_state(tmp_path, {"version": 1, "imported": {"a": {"size_bytes": 1}}})
        assert (path.stat().st_mode & 0o777) == 0o600

    def test_pending_files_excludes_imported(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md", "topic.md"]})
        project = discovered[0]
        state = load_state(tmp_path)
        imported_file = next(f for f in project.files if f.path.name == "MEMORY.md")
        state["imported"]["proj-a/MEMORY.md"] = {
            "size_bytes": imported_file.size_bytes,
            "mtime": imported_file.mtime,
            "imported_at": "x",
        }
        pending = _pending_files([project], state)
        assert [f.path.name for _, f in pending] == ["topic.md"]


class _FakeLock:
    def __init__(self) -> None:
        self.released = False

    def release(self) -> None:
        self.released = True


class TestRunImport:
    def _knowledge_root(self, tmp_path: Path) -> Path:
        root = tmp_path / "knowledge"
        (root / "raw" / "auto-memory").mkdir(parents=True)
        return root

    def test_nothing_selected_reads_nothing(self, tmp_path: Path) -> None:
        """AC1/AC4: declining to select anything is a clean no-op."""
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        compile_calls = []
        # Kept on the path form on purpose: the legacy keyword alone still works
        # (athenaeum#3919 wave 1).
        rc = run_import(
            knowledge_root=knowledge_root,
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=None,
            auto_yes=False,
            max_files=20,
            max_calls=100,
            picker=lambda d: [],
            compile_fn=lambda *a, **k: compile_calls.append((a, k)) or 0,
        )
        assert rc == 0
        assert compile_calls == []
        assert not (knowledge_root / "raw" / "auto-memory" / "proj-a").exists()

    def test_declining_confirmation_reads_nothing(self, tmp_path: Path) -> None:
        """AC1/AC7: a decline at the proceed prompt leaves everything untouched,
        and the command itself is otherwise complete (returns 0)."""
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        compile_calls = []
        # Kept on the store-plus-legacy-root form on purpose: the store is the scope
        # gate and the root comes from the keyword (athenaeum#3919 wave 1).
        rc = run_import(
            store=_store(knowledge_root),
            knowledge_root=knowledge_root,
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=False,
            max_files=20,
            max_calls=100,
            confirm=lambda: False,
            compile_fn=lambda *a, **k: compile_calls.append((a, k)) or 0,
        )
        assert rc == 0
        assert compile_calls == []
        assert not (knowledge_root / "raw" / "auto-memory" / "proj-a").exists()

    def test_unchosen_project_is_never_staged_or_read(self, tmp_path: Path) -> None:
        """AC6 counter-example: a project NOT selected is never read, proven
        by making its file's content unreadable and selecting only the
        other project."""
        discovered = _discover(
            tmp_path, {"proj-a": ["MEMORY.md"], "proj-b": ["MEMORY.md"]}
        )
        unchosen_path = next(
            f.path for p in discovered if p.scope == "proj-b" for f in p.files
        )
        knowledge_root = self._knowledge_root(tmp_path)

        real_read_text = Path.read_text

        def _guarded_read_text(self: Path, *a: object, **k: object) -> str:
            if self == unchosen_path:
                raise AssertionError("unchosen project's file was read")
            return real_read_text(self, *a, **k)

        import pytest as _pytest  # local import keeps monkeypatch scoping simple

        mp = _pytest.MonkeyPatch()
        mp.setattr(Path, "read_text", _guarded_read_text)
        try:
            rc = run_import(
                store=_store(knowledge_root),
                cache_dir=tmp_path / "cache",
                provider="claude-cli",
                discovered=discovered,
                cli_projects=["proj-a"],
                auto_yes=True,
                max_files=20,
                max_calls=100,
                compile_fn=lambda *a, **k: 0,
            )
        finally:
            mp.undo()

        assert rc == 0
        assert (knowledge_root / "raw" / "auto-memory" / "proj-a" / "MEMORY.md").exists()
        assert not (knowledge_root / "raw" / "auto-memory" / "proj-b").exists()

    def test_confirmed_run_stages_and_marks_imported(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md", "topic.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        cache_dir = tmp_path / "cache"
        staged_during_compile: dict[str, str] = {}

        def _compile(knowledge_root: Path, **_: object) -> int:
            # Capture staging's effect WHILE the staged copy still exists,
            # then retire it -- exactly what a fully successful real
            # compile does by default, and what `run_import`'s post-compile
            # reconciliation now requires to mark a file imported.
            staged = knowledge_root / "raw" / "auto-memory" / "proj-a"
            for p in staged.glob("*.md"):
                staged_during_compile[p.name] = p.read_text(encoding="utf-8")
                p.unlink()
            return 0

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="api",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=_compile,
        )

        assert rc == 0
        assert staged_during_compile == {
            "MEMORY.md": "content of MEMORY.md",
            "topic.md": "content of topic.md",
        }
        staged = knowledge_root / "raw" / "auto-memory" / "proj-a"
        assert not (staged / "MEMORY.md").exists()
        assert not (staged / "topic.md").exists()

        state = json.loads((cache_dir / "import_memory_state.json").read_text())
        assert set(state["imported"]) == {"proj-a/MEMORY.md", "proj-a/topic.md"}

    def test_second_run_skips_already_imported_files(self, tmp_path: Path) -> None:
        """AC8: resuming does not re-select already-imported files."""
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        cache_dir = tmp_path / "cache"

        rc1 = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=_retire_everything,
        )
        assert rc1 == 0

        compile_calls = []
        rc2 = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discover_project_memories(discovered[0].memory_dir.parent.parent),
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=lambda *a, **k: compile_calls.append(k) or 0,
        )
        assert rc2 == 0
        assert compile_calls == []  # nothing pending -> compile never invoked again

    def test_run_cap_leaves_remainder_pending(self, tmp_path: Path) -> None:
        """AC3: the run cap leaves a valid store and reports what was left."""
        discovered = _discover(
            tmp_path, {"proj-a": ["a.md", "b.md", "c.md"]}
        )
        knowledge_root = self._knowledge_root(tmp_path)
        cache_dir = tmp_path / "cache"

        compile_calls = []
        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=2,
            max_calls=100,
            compile_fn=lambda *a, **k: compile_calls.append(k) or _retire_everything(*a, **k),
        )
        assert rc == 0
        assert compile_calls[0]["max_files"] == 2
        state = load_state(cache_dir)
        assert len(state["imported"]) == 2

        # Store stays valid: a plain re-run resumes the remaining file.
        rc2 = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discover_project_memories(discovered[0].memory_dir.parent.parent),
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=2,
            max_calls=100,
            compile_fn=lambda *a, **k: compile_calls.append(k) or _retire_everything(*a, **k),
        )
        assert rc2 == 0
        state2 = load_state(cache_dir)
        assert len(state2["imported"]) == 3

    def test_file_silently_skipped_by_intake_is_not_marked_imported(
        self, tmp_path: Path
    ) -> None:
        """Seer finding on athenaeum PR 2407: intake can silently drop a
        staged file (named ``MEMORY.md``, unrecognised name+frontmatter, or
        ``classify_ephemeral``-flagged) while the overall compile still
        exits 0 for the rest of the batch. A dropped file must stay
        on disk and PENDING -- never marked imported -- so the next run
        retries exactly it, never losing it permanently (AC3/AC8)."""
        discovered = _discover(tmp_path, {"proj-a": ["kept.md", "dropped.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        cache_dir = tmp_path / "cache"
        out = io.StringIO()

        def _compile(knowledge_root: Path, **_: object) -> int:
            # "kept.md" compiles and is retired; "dropped.md" is silently
            # skipped by intake (e.g. ephemeral) and stays on disk. Exit
            # code is 0 either way -- intake surfaces no signal of its own.
            (knowledge_root / "raw" / "auto-memory" / "proj-a" / "kept.md").unlink()
            return 0

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=_compile,
            out=out,
        )

        assert rc == 0
        state = load_state(cache_dir)
        assert set(state["imported"]) == {"proj-a/kept.md"}
        assert "1 file(s) were staged but not compiled" in out.getvalue()
        # The dropped file is untouched on disk -- still there to retry.
        assert (knowledge_root / "raw" / "auto-memory" / "proj-a" / "dropped.md").exists()

        # Rerun: only the skipped file is still pending, and compile is
        # invoked again for exactly it.
        compile_calls = []
        rc2 = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discover_project_memories(discovered[0].memory_dir.parent.parent),
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=lambda *a, **k: compile_calls.append(k) or 0,
        )
        assert rc2 == 0
        assert compile_calls == [{"max_files": 1, "max_api_calls": 100}]

    def test_staged_copy_preserves_source_mtime(self, tmp_path: Path) -> None:
        """Seer finding on athenaeum PR 2407: ``_stage_file`` must not reset
        the staged copy's mtime to "now" -- intake's provenance-recovery
        fallback (``session_recovery.written_at_from_frontmatter``'s own
        docstring) relies on the staged file's mtime matching the memory's
        real write time, a property every pre-existing symlink-bridged
        scope got for free and a real file copy does not."""
        root = tmp_path / "claude-projects"
        source = root / "proj-a" / "memory" / "topic.md"
        _write(source, "content of topic.md")
        old_time = time.time() - 7 * 86400  # a week old
        os.utime(source, (old_time, old_time))

        discovered = discover_project_memories(root)
        knowledge_root = self._knowledge_root(tmp_path)

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=lambda *a, **k: 0,  # leaves the staged copy in place
        )
        assert rc == 0
        staged = knowledge_root / "raw" / "auto-memory" / "proj-a" / "topic.md"
        assert staged.stat().st_mtime == pytest.approx(old_time, abs=1.0)

    def test_staging_through_a_bridged_scope_symlink_keeps_source_mtime(
        self, tmp_path: Path
    ) -> None:
        """The ``setup-symlinks.sh`` convention: the staged scope directory IS the
        project's memory directory. Staging writes through the link, keeps the real
        mtime and normalises CRLF text as the plain read it replaced did."""
        root = tmp_path / "claude-projects"
        source = root / "proj-a" / "memory" / "topic.md"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"line one\r\nline two\r\n")
        old_time = time.time() - 7 * 86400
        os.utime(source, (old_time, old_time))
        knowledge_root = self._knowledge_root(tmp_path)
        scope_dir = knowledge_root / "raw" / "auto-memory" / "proj-a"
        scope_dir.parent.mkdir(parents=True, exist_ok=True)
        scope_dir.symlink_to(source.parent)

        discovered = discover_project_memories(root)
        project = discovered[0]
        staged = _stage_file(knowledge_root, project, project.files[0])

        assert staged.read_text(encoding="utf-8") == "line one\nline two\n"
        assert staged.stat().st_mtime == pytest.approx(old_time, abs=1.0)
        assert scope_dir.is_symlink()

    def test_interrupted_run_reports_and_does_not_mark_imported(
        self, tmp_path: Path
    ) -> None:
        """AC8: a raising compile (e.g. a missing/expired login) is reported
        and nothing in the batch is marked imported — safely retryable."""
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        cache_dir = tmp_path / "cache"

        def _boom(*a: object, **k: object) -> int:
            raise RuntimeError("not logged in")

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=_boom,
        )
        assert rc == EXIT_INCOMPLETE
        state = load_state(cache_dir)
        assert state["imported"] == {}

    def test_nonzero_exit_does_not_mark_imported(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        cache_dir = tmp_path / "cache"

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=lambda *a, **k: 75,
        )
        assert rc == EXIT_INCOMPLETE
        state = load_state(cache_dir)
        assert state["imported"] == {}

    def test_lock_acquire_failure_short_circuits(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        compile_calls = []

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            acquire_lock=lambda: 75,
            compile_fn=lambda *a, **k: compile_calls.append(k) or 0,
        )
        assert rc == 75
        assert compile_calls == []

    def test_lock_is_released_after_success(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        lock = _FakeLock()

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            acquire_lock=lambda: lock,
            compile_fn=lambda *a, **k: 0,
        )
        assert rc == 0
        assert lock.released

    def test_unknown_project_name_errors_without_locking(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["MEMORY.md"]})
        knowledge_root = self._knowledge_root(tmp_path)
        lock_calls = []

        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["nope"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            acquire_lock=lambda: lock_calls.append(1) or _FakeLock(),
            compile_fn=lambda *a, **k: 0,
        )
        assert rc == EXIT_INCOMPLETE
        assert lock_calls == []


class TestRelevanceRefusalHandled:
    """athenaeum#2645: a relevance-gate refusal is recorded as handled."""

    def test_never_rule_file_is_staged_once_and_cap_not_consumed(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "claude-projects"
        _write(
            root / "proj-a" / "memory" / "refused.md",
            "---\nname: r\ntype: preference\ntags: [active]\n---\nbody\n",
        )
        _write(root / "proj-a" / "memory" / "zlater.md", "content of zlater")
        knowledge_root = tmp_path / "kb"
        schema = knowledge_root / "wiki" / "_schema"
        _write(
            schema / "relevance-policy.md",
            "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
            "| never | | active | |\n",
        )
        cache_dir = tmp_path / "cache"
        compiles: list[dict[str, object]] = []

        def _compile(kr: Path, **kw: object) -> int:
            compiles.append(kw)
            # real pipeline: compiles+retires everything except the refused file
            for p in (kr / "raw" / "auto-memory").rglob("*.md"):
                if p.name != "refused.md":
                    p.unlink()
            return 0

        def _run(max_files: int, out: io.StringIO) -> int:
            return run_import(
                store=_store(knowledge_root),
                cache_dir=cache_dir,
                provider="claude-cli",
                discovered=discover_project_memories(root),
                cli_projects=["proj-a"],
                auto_yes=True,
                max_files=max_files,
                max_calls=100,
                compile_fn=_compile,
                out=out,
            )

        out1 = io.StringIO()
        assert _run(1, out1) == 0  # cap of 1: the refused file takes it
        rec = load_state(cache_dir)["imported"]["proj-a/refused.md"]
        assert rec["refused"].startswith("relevance-policy:")
        assert "refused by the relevance policy" in out1.getvalue()
        staged = knowledge_root / "raw" / "auto-memory" / "proj-a" / "refused.md"
        assert staged.exists()  # never deleted

        # Second run: the refused file is not restaged and does not use the cap.
        staged.unlink()
        assert _run(1, io.StringIO()) == 0
        assert not staged.exists()  # not restaged
        assert compiles[1]["max_files"] == 1  # the cap went to the other file
        state = load_state(cache_dir)["imported"]
        assert set(state) == {"proj-a/refused.md", "proj-a/zlater.md"}
        assert "refused" not in state["proj-a/zlater.md"]


class TestDefaultCompileBatch:
    """Real calls to :func:`_default_compile_batch` (issue athenaeum#2582).

    ``_default_compile_batch`` used to call ``librarian.run(knowledge_root=...)``
    without ``raw_root``/``wiki_root``, so a real call fell back to
    ``librarian.run``'s own ``DEFAULT_RAW_ROOT``/``DEFAULT_WIKI_ROOT`` — the
    operator's home knowledge base — instead of the root named by
    ``knowledge_root``. Both tests below patch only
    :func:`athenaeum.librarian.run` itself (the deepest external dependency
    of the function under test); neither makes a real compile call.
    """

    def test_passes_raw_and_wiki_roots_derived_from_knowledge_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: a real call records ``raw_root``/``wiki_root`` under the
        NAMED root, never missing and never pointing outside it."""
        recorded: dict[str, object] = {}

        def _fake_run(**kwargs: object) -> int:
            recorded.update(kwargs)
            return 0

        monkeypatch.setattr("athenaeum.librarian.run", _fake_run)

        knowledge_root = tmp_path / "named-root"
        rc = _default_compile_batch(knowledge_root, max_files=7, max_api_calls=42)

        assert rc == 0
        # Fails loudly (KeyError) if either kwarg is missing, as the
        # pre-fix call left them. athenaeum#2582.
        raw_root = recorded["raw_root"]
        wiki_root = recorded["wiki_root"]
        assert raw_root == knowledge_root / "raw"
        assert wiki_root == knowledge_root / "wiki"
        assert knowledge_root in Path(raw_root).parents
        assert knowledge_root in Path(wiki_root).parents
        assert recorded["knowledge_root"] == knowledge_root
        assert recorded["max_files"] == 7
        assert recorded["max_api_calls"] == 42

    def test_default_roots_are_never_touched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC3 counter-example: with ``librarian.run``'s OWN defaults
        pointed at a sentinel directory (mirroring its real
        ``DEFAULT_RAW_ROOT``/``DEFAULT_WIKI_ROOT`` contract — a param used
        only when a caller omits the keyword), an import into a temp root
        leaves the sentinel directory untouched. Regressing to the pre-fix
        call (``knowledge_root=`` only) would make this stand-in fall back
        to its own sentinel defaults and write there — failing this test.
        """
        sentinel_raw = tmp_path / "sentinel-home" / "raw"
        sentinel_wiki = tmp_path / "sentinel-home" / "wiki"

        def _fake_run(
            *,
            raw_root: Path = sentinel_raw,
            wiki_root: Path = sentinel_wiki,
            **_: object,
        ) -> int:
            # Simulate a real compile touching both roots it was given —
            # exactly what the home-corpus pass athenaeum#2582 reported did.
            raw_root.mkdir(parents=True, exist_ok=True)
            wiki_root.mkdir(parents=True, exist_ok=True)
            (raw_root / "touched.marker").write_text("x", encoding="utf-8")
            return 0

        monkeypatch.setattr("athenaeum.librarian.run", _fake_run)

        knowledge_root = tmp_path / "named-root"
        rc = _default_compile_batch(knowledge_root, max_files=5, max_api_calls=10)

        assert rc == 0
        assert (knowledge_root / "raw" / "touched.marker").exists()
        assert not sentinel_raw.exists()
        assert not sentinel_wiki.exists()


def _stub_claude(bin_dir: Path, body: str = "exit 1") -> Path:
    """A stand-in ``claude`` on PATH (via *bin_dir*) running shell *body*."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "claude"
    stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    stub.chmod(0o755)
    return stub


class TestProviderUsable:
    """A missing login stops the run before any file is read (athenaeum#2735)."""

    @pytest.fixture(autouse=True)
    def _path_only_the_stub(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_CLAUDE_CLI_BIN", raising=False)
        monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "claude-cli")
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}/usr/bin:/bin")

    def test_logged_out_stub_gives_a_one_line_fix(self, tmp_path: Path) -> None:
        _stub_claude(tmp_path / "bin", "exit 1")
        message = check_provider_usable("claude-cli")
        assert message is not None
        assert "\n" not in message
        assert "claude auth login" in message

    def test_logged_out_json_status_is_caught(self, tmp_path: Path) -> None:
        _stub_claude(tmp_path / "bin", "echo '{\"loggedIn\": false}'")
        assert check_provider_usable("claude-cli") is not None

    def test_logged_in_stub_is_usable(self, tmp_path: Path) -> None:
        _stub_claude(tmp_path / "bin", "echo '{\"loggedIn\": true}'")
        assert check_provider_usable("claude-cli") is None

    def test_missing_binary_is_reported(self, tmp_path: Path) -> None:
        assert check_provider_usable("claude-cli") is not None

    def test_cli_entrypoint_stops_before_staging_or_state(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Wired through ``_cmd_import_memory``, not only the helper."""
        _stub_claude(tmp_path / "bin", "exit 1")
        projects_root = tmp_path / "claude-projects"
        _write(projects_root / "proj-a" / "memory" / "note.md", "a fact")
        knowledge_root = tmp_path / "knowledge"
        (knowledge_root / "raw" / "auto-memory").mkdir(parents=True)
        cache_dir = tmp_path / "cache"
        args = argparse.Namespace(
            path=knowledge_root,
            projects=["proj-a"],
            yes=True,
            max_files=20,
            max_calls=100,
            projects_root=projects_root,
            cache_dir=cache_dir,
        )
        rc = _cmd_import_memory(args)
        assert rc != 0
        err = capsys.readouterr().err
        assert "claude auth login" in err
        assert len(err.strip().splitlines()) == 1
        assert not (knowledge_root / "raw" / "auto-memory" / "proj-a").exists()
        assert load_state(cache_dir)["imported"] == {}

    def test_run_import_never_stages_when_check_fails(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": ["note.md"]})
        knowledge_root = tmp_path / "knowledge"
        (knowledge_root / "raw" / "auto-memory").mkdir(parents=True)
        compile_calls: list[object] = []
        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=lambda *a, **k: compile_calls.append(a) or 0,
            provider_check=lambda _p: "not logged in.",
        )
        assert rc == EXIT_INCOMPLETE
        assert compile_calls == []
        assert not (knowledge_root / "raw" / "auto-memory" / "proj-a").exists()


class TestAllClassifyCallsFailed:
    """Fail-open classify steps must not read as a clean import (athenaeum#2735)."""

    def _run(self, tmp_path: Path, compile_fn: object) -> tuple[int, Path, Path]:
        discovered = _discover(tmp_path, {"proj-a": ["one.md", "two.md"]})
        knowledge_root = tmp_path / "knowledge"
        (knowledge_root / "raw" / "auto-memory").mkdir(parents=True)
        cache_dir = tmp_path / "cache"
        rc = run_import(
            store=_store(knowledge_root),
            cache_dir=cache_dir,
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=compile_fn,  # type: ignore[arg-type]
        )
        return rc, knowledge_root, cache_dir

    def test_every_call_failing_exits_nonzero_and_marks_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def _compile(knowledge_root: Path, **_: object) -> int:
            for name in ("claim_kind", "decay_bucket"):
                logging.getLogger(f"athenaeum.{name}").warning(
                    "%s: classify call failed (%s); unclassified",
                    name,
                    "claude CLI exited 1: (no stderr)",
                )
            return _retire_everything(knowledge_root)

        rc, _root, cache_dir = self._run(tmp_path, _compile)
        assert rc == EXIT_INCOMPLETE
        assert load_state(cache_dir)["imported"] == {}
        err = capsys.readouterr().err
        assert "every classify call failed" in err

    def test_some_calls_succeeding_is_not_all_failed(self, tmp_path: Path) -> None:
        def _compile(knowledge_root: Path, **_: object) -> int:
            logging.getLogger("athenaeum.claim_kind").warning(
                "claim_kind: classify call failed (x); unclassified"
            )
            logging.getLogger("athenaeum.decay_bucket").info(
                "decay_bucket: stamped durable on one.md"
            )
            return _retire_everything(knowledge_root)

        rc, _root, cache_dir = self._run(tmp_path, _compile)
        assert rc == 0
        assert len(load_state(cache_dir)["imported"]) == 2

    def test_logger_levels_are_restored(self, tmp_path: Path) -> None:
        before = logging.getLogger("athenaeum.claim_kind").level
        self._run(tmp_path, _retire_everything)
        assert logging.getLogger("athenaeum.claim_kind").level == before


class TestHeldButCompiledFilesConverge:
    """A file held in a multi-member cluster is recorded, not restaged forever
    (athenaeum#2734)."""

    PAIR = ("pair-1.md", "pair-2.md")

    def _compile_factory(self, calls: list[list[str]]):  # type: ignore[no-untyped-def]
        """A fake compile that mimics the real pipeline: every staged file is
        compiled and retired EXCEPT the two-member cluster, which the retire
        pass holds (raw kept) while its merged page is written."""

        def _compile(knowledge_root: Path, **_: object) -> int:
            staged = sorted(
                (knowledge_root / "raw" / "auto-memory").rglob("*.md")
            )
            # The real pipeline classifies a staged file once and stamps the
            # result into it, so a leftover stamped file costs no call; a
            # restage overwrites the file and loses the stamp. Model that.
            unstamped = [
                p for p in staged if "classified-stamp" not in p.read_text("utf-8")
            ]
            calls.append([p.name for p in unstamped])
            for p in unstamped:
                p.write_text(p.read_text("utf-8") + "\nclassified-stamp\n", "utf-8")
            held = [p for p in staged if p.name in self.PAIR]
            if len(held) == len(self.PAIR):
                wiki = knowledge_root / "wiki"
                wiki.mkdir(parents=True, exist_ok=True)
                body = "\n\n".join(
                    f"## From `{p.parent.name}/{p.name}`\n\nfact {p.name}\n"
                    for p in held
                )
                (wiki / "auto-pair.md").write_text(
                    "---\nname: pair\n---\n\n" + body, encoding="utf-8"
                )
            for p in staged:
                if p not in held:
                    p.unlink()
            return 0

        return _compile

    def _run(
        self, tmp_path: Path, calls: list[list[str]], max_files: int
    ) -> tuple[int, str]:
        root = tmp_path / "claude-projects"
        if not root.exists():  # write the sources once so mtimes stay stable
            _discover(tmp_path, {"proj-a": [*self.PAIR, "solo-1.md", "solo-2.md"]})
        discovered = discover_project_memories(root)
        out = io.StringIO()
        rc = run_import(
            store=_store(tmp_path / "knowledge"),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=max_files,
            max_calls=100,
            compile_fn=self._compile_factory(calls),
            out=out,
        )
        return rc, out.getvalue()

    def test_two_file_cluster_after_cap_stop_is_never_restaged(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "knowledge" / "raw" / "auto-memory").mkdir(parents=True)
        calls: list[list[str]] = []

        # Run 1: cap stop with the cluster in the batch; both files held.
        rc, out = self._run(tmp_path, calls, max_files=2)
        assert rc == 0
        assert calls == [list(self.PAIR)]
        # AC3: one line naming the held count, not "Imported 0 file(s)".
        assert "Imported 0 file(s)" not in out
        assert "all 2 pending file(s) are held" in out
        assert "2 file(s) left for the next run" in out
        records = load_state(tmp_path / "cache")["imported"]
        assert set(records) == {f"proj-a/{n}" for n in self.PAIR}
        assert all("held" in r for r in records.values())

        # Run 2 finishes the rest; the held pair is not staged again.
        rc, out = self._run(tmp_path, calls, max_files=20)
        assert rc == 0
        assert len(calls) == 2
        assert not set(calls[1]) & set(self.PAIR)
        assert "2 already imported" in out
        assert "2 of those held for the comparator" in out

        # Runs 3 and 4: no staging, no compile (so no classify) calls at all,
        # and the pair is reported as already imported.
        for _ in range(2):
            rc, out = self._run(tmp_path, calls, max_files=20)
            assert rc == 0
            assert len(calls) == 2
            assert "4 already imported" in out
            assert "Nothing left to import" in out

    def test_changed_source_of_a_held_file_is_pending_again(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "knowledge" / "raw" / "auto-memory").mkdir(parents=True)
        calls: list[list[str]] = []
        self._run(tmp_path, calls, max_files=2)
        source = tmp_path / "claude-projects" / "proj-a" / "memory" / self.PAIR[0]
        source.write_text("edited content, now longer", encoding="utf-8")
        os.utime(source, (time.time() + 60, time.time() + 60))
        self._run(tmp_path, calls, max_files=2)
        assert self.PAIR[0] in calls[-1]

    def test_staged_file_no_page_cites_is_still_not_imported(
        self, tmp_path: Path
    ) -> None:
        """A file intake dropped (no page names it) must NOT be recorded as held."""
        discovered = _discover(tmp_path, {"proj-a": ["dropped.md"]})
        knowledge_root = tmp_path / "knowledge"
        (knowledge_root / "raw" / "auto-memory").mkdir(parents=True)
        (knowledge_root / "wiki").mkdir()
        (knowledge_root / "wiki" / "auto-other.md").write_text(
            "## From `proj-a/other.md`\n", encoding="utf-8"
        )
        run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=lambda *a, **k: 0,
            out=io.StringIO(),
        )
        assert load_state(tmp_path / "cache")["imported"] == {}


class TestHeldDetectionEdges:
    """Edges of "content reached a compiled page" (athenaeum#2734)."""

    def _import(
        self, tmp_path: Path, names: list[str], contents: dict[str, str], compile_fn
    ) -> None:  # type: ignore[no-untyped-def]
        root = tmp_path / "claude-projects"
        for name in names:
            _write(root / "proj-a" / "memory" / name, contents[name])
        knowledge_root = tmp_path / "knowledge"
        (knowledge_root / "raw" / "auto-memory").mkdir(parents=True)
        run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discover_project_memories(root),
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=100,
            compile_fn=compile_fn,
            out=io.StringIO(),
        )

    def test_stale_page_from_an_earlier_run_does_not_vouch(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "knowledge" / "wiki"
        wiki.mkdir(parents=True)
        stale = wiki / "auto-old.md"
        stale.write_text("## From `proj-a/note.md`\n\nold fact\n", encoding="utf-8")
        os.utime(stale, (time.time() - 3600, time.time() - 3600))
        self._import(
            tmp_path, ["note.md"], {"note.md": "new fact"}, lambda *a, **k: 0
        )
        assert load_state(tmp_path / "cache")["imported"] == {}

    def test_member_fully_deduplicated_into_a_sibling_is_still_held(
        self, tmp_path: Path
    ) -> None:
        """Two members with identical text: the merge writes ONE section (the
        second has no header) and stamps footnote markers on the survivor."""
        from athenaeum.footnote_markers import marker_label
        from athenaeum.merge import synthesize_body

        text = "The ledger rounds toward the vendor. It never rounds toward the buyer."

        def _compile(knowledge_root: Path, **_: object) -> int:
            wiki = knowledge_root / "wiki"
            wiki.mkdir(parents=True, exist_ok=True)
            body = synthesize_body(
                [("proj-a", "dup-1.md", text), ("proj-a", "dup-2.md", text)],
                [[marker_label(1)], [marker_label(2)]],
            )
            assert "dup-2.md" not in body  # the premise: no header for member 2
            (wiki / "auto-dup.md").write_text(
                "---\nname: dup\n---\n\n" + body, encoding="utf-8"
            )
            return 0  # both stay staged: the cluster is held

        self._import(
            tmp_path,
            ["dup-1.md", "dup-2.md"],
            {"dup-1.md": text, "dup-2.md": text},
            _compile,
        )
        records = load_state(tmp_path / "cache")["imported"]
        assert set(records) == {"proj-a/dup-1.md", "proj-a/dup-2.md"}
        assert all("held" in r for r in records.values())


#: Per-file figure the athenaeum#2323 real-login run measured: 28,086 tokens
#: over 10 files (docs/measurements/import-memory-real-login-run-2026-11-17.md).
MEASURED_TOKENS_PER_FILE = 28_086 / 10


class TestCostEstimateIsPerFileAndPerBatch:
    """The cost line follows file count and this run's batch (athenaeum#2733)."""

    def _prompt(
        self,
        tmp_path: Path,
        *,
        n_files: int,
        max_files: int,
        max_calls: int = 100,
        provider: str = "claude-cli",
    ) -> str:
        names = [f"note-{i:02d}.md" for i in range(n_files)]
        discovered = _discover(tmp_path, {"proj-a": names})
        out = io.StringIO()
        run_import(
            store=_store(tmp_path / "knowledge"),
            cache_dir=tmp_path / "cache",
            provider=provider,
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=False,
            max_files=max_files,
            max_calls=max_calls,
            confirm=lambda: False,  # decline: only the summary matters
            out=out,
        )
        return out.getvalue()

    @staticmethod
    def _tokens(text: str) -> int:
        match = re.search(r"Estimated cost for this run: ~([\d,]+) tokens", text)
        assert match, text
        return int(match.group(1).replace(",", ""))

    def test_capped_small_file_batch_is_within_2x_of_the_measured_figure(
        self, tmp_path: Path
    ) -> None:
        # The report's shape: 10 small files pending, --max-files 4.
        text = self._prompt(tmp_path, n_files=10, max_files=4)
        measured_for_batch = 4 * MEASURED_TOKENS_PER_FILE
        estimate = self._tokens(text)
        assert measured_for_batch / 2 <= estimate <= measured_for_batch * 2
        # The old figure (bytes / 4 over all ten files) was ~38x too low.
        assert estimate > 30 * (10 * len("content of note-00.md") // 4)

    def test_capped_batch_names_total_pending_and_call_count(
        self, tmp_path: Path
    ) -> None:
        text = self._prompt(tmp_path, n_files=10, max_files=4)
        assert "for 4 file(s), about 8 API calls" in text
        assert "covers 4 of 10 pending file(s)" in text

    def test_call_cap_bounds_the_batch(self, tmp_path: Path) -> None:
        text = self._prompt(tmp_path, n_files=10, max_files=20, max_calls=6)
        assert "for 3 file(s), about 6 API calls" in text
        assert "covers 3 of 10 pending file(s)" in text

    def test_uncapped_run_has_no_cap_line(self, tmp_path: Path) -> None:
        text = self._prompt(tmp_path, n_files=3, max_files=20)
        assert "for 3 file(s)" in text
        assert "pending file(s); the other" not in text

    def test_text_no_longer_claims_file_size_only(self, tmp_path: Path) -> None:
        text = self._prompt(tmp_path, n_files=2, max_files=20)
        assert "from file size only" not in text
        assert "per file" in text

    def test_api_provider_adds_dollars(self, tmp_path: Path) -> None:
        text = self._prompt(tmp_path, n_files=2, max_files=20, provider="api")
        assert "(~$" in text

    def test_run_stages_only_the_call_capped_batch(self, tmp_path: Path) -> None:
        discovered = _discover(tmp_path, {"proj-a": [f"n{i}.md" for i in range(6)]})
        knowledge_root = tmp_path / "knowledge"
        (knowledge_root / "raw" / "auto-memory").mkdir(parents=True)
        staged_counts: list[int] = []

        def _compile(root: Path, **_: object) -> int:
            staged_counts.append(len(list((root / "raw" / "auto-memory").rglob("*.md"))))
            return _retire_everything(root)

        run_import(
            store=_store(knowledge_root),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=["proj-a"],
            auto_yes=True,
            max_files=20,
            max_calls=4,
            compile_fn=_compile,
            out=io.StringIO(),
        )
        assert staged_counts == [2]


class TestPromptListsFileNames:
    """The confirmation summary names the files it will read (athenaeum#2737)."""

    def _prompt_at_confirm(
        self, tmp_path: Path, projects: dict[str, list[str]], *, max_files: int = 20
    ) -> str:
        discovered = _discover(tmp_path, projects)
        out = io.StringIO()
        seen: list[str] = []

        def _confirm() -> bool:
            seen.append(out.getvalue())  # what the user saw when asked
            return False

        run_import(
            store=_store(tmp_path / "knowledge"),
            cache_dir=tmp_path / "cache",
            provider="claude-cli",
            discovered=discovered,
            cli_projects=list(projects),
            auto_yes=False,
            max_files=max_files,
            max_calls=100,
            confirm=_confirm,
            out=out,
        )
        assert len(seen) == 1
        return seen[0]

    def test_file_names_appear_grouped_by_project_before_confirmation(
        self, tmp_path: Path
    ) -> None:
        text = self._prompt_at_confirm(
            tmp_path,
            {"proj-a": ["feedback_tabs.md", "user_role.md"], "proj-b": ["project_x.md"]},
        )
        assert "Files this run will read:" in text
        a = text.index("    proj-a:")
        b = text.index("    proj-b:")
        for name in ("feedback_tabs.md", "user_role.md"):
            assert a < text.index(f"      {name}") < b
        assert text.index("      project_x.md") > b
        assert "... and" not in text

    def test_long_list_shows_first_few_plus_a_count(self, tmp_path: Path) -> None:
        names = [f"note-{i:02d}.md" for i in range(8)]
        text = self._prompt_at_confirm(tmp_path, {"proj-a": names})
        for name in names[:5]:
            assert f"      {name}" in text
        for name in names[5:]:
            assert name not in text
        assert "... and 3 more" in text

    def test_lists_only_the_capped_batch(self, tmp_path: Path) -> None:
        names = [f"note-{i:02d}.md" for i in range(4)]
        text = self._prompt_at_confirm(tmp_path, {"proj-a": names}, max_files=2)
        assert "      note-00.md" in text and "      note-01.md" in text
        assert "note-02.md" not in text and "note-03.md" not in text
