# SPDX-License-Identifier: Apache-2.0
"""``athenaeum import-memory`` stages under an open store (athenaeum#3848).

Drives the real ``_cmd_import_memory`` handler and asserts the staging write
(``_cmd_import_memory._stage_file``) is bound to an open store, never the unbound
branch of ``DirView._access``. The compile step is faked.
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path
from typing import Any

import pytest

import athenaeum._cmd_import_memory as mod
from athenaeum import storage
from tests.unbound_writes import record_unbound_writes


def _args(tmp_path: Path, knowledge_root: Path, projects_root: Path) -> argparse.Namespace:
    return argparse.Namespace(
        path=knowledge_root,
        projects=["proj-a"],
        yes=True,
        max_files=20,
        max_calls=100,
        projects_root=projects_root,
        cache_dir=tmp_path / "cache",
    )


@pytest.fixture(autouse=True)
def _usable_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "check_provider_usable", lambda provider: None)

    def _retire(store: Any, **_: object) -> int:
        for f in (store.directory() / "raw" / "auto-memory").rglob("*.md"):
            if not f.is_symlink() and f.parent.is_symlink() is False:
                f.unlink()
        return 0

    monkeypatch.setattr(mod, "_default_compile_batch", _retire)
    monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "claude-cli")


def test_stage_runs_under_an_open_store(tmp_path: Path) -> None:
    projects_root = tmp_path / "claude-projects"
    note = projects_root / "proj-a" / "memory" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("a fact\n", encoding="utf-8")
    knowledge_root = tmp_path / "knowledge"
    (knowledge_root / "raw" / "auto-memory").mkdir(parents=True)
    staged: list[Path] = []
    real = mod._stage_file

    def _spy(*a: object, **k: object) -> Path:
        out = real(*a, **k)  # type: ignore[arg-type]
        assert out.exists()
        staged.append(out)
        return out

    mod_stage = mod._stage_file
    try:
        mod._stage_file = _spy  # type: ignore[assignment]
        with record_unbound_writes() as writes:
            rc = mod._cmd_import_memory(_args(tmp_path, knowledge_root, projects_root))
    finally:
        mod._stage_file = mod_stage
    assert rc == 0
    assert staged, "the staging write was never reached"
    assert not writes.from_modules("_cmd_import_memory.py"), writes.describe()


def _bridge(tmp_path: Path, link_to: Path | None = None) -> tuple[Path, Path, Path, Path]:
    """A project note, a knowledge root, and the scope link; returns
    ``(projects_root, note, knowledge_root, scope)``."""
    projects_root = tmp_path / "claude-projects"
    note = projects_root / "proj-a" / "memory" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("a fact\n", encoding="utf-8")
    old = time.time() - 86400
    os.utime(note, (old, old))
    knowledge_root = tmp_path / "knowledge"
    scope = knowledge_root / "raw" / "auto-memory" / "proj-a"
    scope.parent.mkdir(parents=True)
    scope.symlink_to(link_to or note.parent)
    return projects_root, note, knowledge_root, scope


def _run(tmp_path: Path, knowledge_root: Path, projects_root: Path) -> tuple[int, list[Path]]:
    staged: list[Path] = []
    real = mod._stage_file

    def _spy(*a: object, **k: object) -> Path:
        out = real(*a, **k)  # type: ignore[arg-type]
        staged.append(out)
        return out

    mod._stage_file = _spy  # type: ignore[assignment]
    try:
        rc = mod._cmd_import_memory(_args(tmp_path, knowledge_root, projects_root))
    finally:
        mod._stage_file = real
    return rc, staged


def test_a_symlinked_scope_leading_outside_the_store_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A scope linked to a directory that is neither inside the store nor the
    source's own directory would be a real write outside the store: refused, per the
    operator ruling. Nothing is written, the file is not marked imported, and the
    operator is told why."""
    other = tmp_path / "elsewhere"
    other.mkdir()
    projects_root, note, knowledge_root, scope = _bridge(tmp_path, link_to=other)
    with record_unbound_writes() as writes:
        rc, staged = _run(tmp_path, knowledge_root, projects_root)
    assert staged == []
    assert rc == mod.EXIT_INCOMPLETE
    assert list(other.iterdir()) == []
    assert not writes.from_modules("_cmd_import_memory.py"), writes.describe()
    err = capsys.readouterr().err
    assert "proj-a" in err and "outside the knowledge store" in err
    assert str(other.resolve()) in err and "storage.intake_roots" in err
    assert mod.load_state(tmp_path / "cache")["imported"] == {}


def test_an_undeclared_bridged_scope_is_not_refused_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``setup-symlinks.sh`` layout: the scope links to the source's own
    directory, so the destination is the source file. No write, no refusal; the file
    is compiled (retired by the compile, as intake does) and marked imported."""
    projects_root, note, knowledge_root, scope = _bridge(tmp_path)
    before = (note.read_bytes(), note.stat().st_mtime_ns)
    seen: list[tuple[bytes, int]] = []
    calls: list[int] = []

    def _compile(root: Path, **k: object) -> int:
        calls.append(1)
        seen.append((note.read_bytes(), note.stat().st_mtime_ns))
        note.unlink()
        return 0

    monkeypatch.setattr(mod, "_default_compile_batch", _compile)
    with record_unbound_writes() as writes:
        rc, staged = _run(tmp_path, knowledge_root, projects_root)
    assert rc == 0
    assert calls == [1] and seen == [before]
    assert len(staged) == 1
    assert not writes.from_modules("_cmd_import_memory.py"), writes.describe()
    assert len(mod.load_state(tmp_path / "cache")["imported"]) == 1


def test_a_symlinked_scope_leading_inside_the_store_is_bound_and_written(
    tmp_path: Path,
) -> None:
    knowledge_root = tmp_path / "knowledge"
    inside = knowledge_root / "raw" / "elsewhere"
    inside.mkdir(parents=True)
    projects_root, _note, knowledge_root, scope = _bridge(tmp_path, link_to=inside)
    with record_unbound_writes() as writes:
        rc, staged = _run(tmp_path, knowledge_root, projects_root)
    assert rc == 0
    assert len(staged) == 1
    assert (inside / "note.md").read_text(encoding="utf-8") == "a fact\n"
    assert not writes.from_modules("_cmd_import_memory.py"), writes.describe()


def test_a_declared_intake_root_bridged_scope_writes_nothing(tmp_path: Path) -> None:
    """A bridged scope declared under ``storage.intake_roots`` is the same file as its
    source: nothing is written, so nothing is recorded on the unbound branch."""
    projects_root, note, knowledge_root, scope = _bridge(tmp_path)
    (knowledge_root / "athenaeum.yaml").write_text(
        "storage:\n  intake_roots:\n"
        f"    - link: raw/auto-memory/proj-a\n      target: {note.parent.resolve()}\n",
        encoding="utf-8",
    )
    before = (note.read_bytes(), note.stat().st_mtime_ns)
    with record_unbound_writes() as writes:
        rc, staged = _run(tmp_path, knowledge_root, projects_root)
    assert rc == 0
    assert len(staged) == 1
    assert (note.read_bytes(), note.stat().st_mtime_ns) == before
    assert not writes.from_modules("_cmd_import_memory.py"), writes.describe()


def test_a_refused_scope_does_not_starve_a_healthy_one_under_the_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused scope whose files sort first and fill the file cap must not eat
    every batch: the healthy scope still stages, compiles and is marked imported
    in the same run, the refused files are reported, and the exit is incomplete."""
    projects_root = tmp_path / "claude-projects"
    for scope, count in (("a-refused", 3), ("b-healthy", 2)):
        mem = projects_root / scope / "memory"
        mem.mkdir(parents=True)
        for i in range(count):
            (mem / f"n{i}.md").write_text(f"fact {scope} {i}\n", encoding="utf-8")
    knowledge_root = tmp_path / "knowledge"
    am = knowledge_root / "raw" / "auto-memory"
    am.mkdir(parents=True)
    other = tmp_path / "elsewhere"
    other.mkdir()
    (am / "a-refused").symlink_to(other)
    args = _args(tmp_path, knowledge_root, projects_root)
    args.projects = ["a-refused", "b-healthy"]
    args.max_files = 2
    rc = mod._cmd_import_memory(args)
    assert rc == mod.EXIT_INCOMPLETE
    assert list(other.iterdir()) == []
    imported = mod.load_state(tmp_path / "cache")["imported"]
    assert len(imported) == 2 and all("b-healthy" in k for k in imported)
    assert not list((am / "b-healthy").glob("*.md"))  # compiled (retired by the fake)
    err = capsys.readouterr().err
    assert "a-refused" in err and "outside the knowledge store" in err


def test_a_storeless_call_keeps_the_source_directory_as_the_external_root(
    tmp_path: Path,
) -> None:
    """With no open store the view trusts only the source's own directory: a scope
    linked to an unrelated directory is not followed."""
    from athenaeum.memory_discovery import discover_project_memories
    from athenaeum.storage import BackendKeyError

    other = tmp_path / "elsewhere"
    other.mkdir()
    projects_root, note, knowledge_root, scope = _bridge(tmp_path, link_to=other)
    (project,) = discover_project_memories(projects_root)
    with pytest.raises(BackendKeyError):
        mod._stage_file(storage.as_store(knowledge_root), project, project.files[0])
    assert list(other.iterdir()) == []
