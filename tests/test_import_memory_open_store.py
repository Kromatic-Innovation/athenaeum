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

import pytest

import athenaeum._cmd_import_memory as mod
from athenaeum.storage import local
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

    def _retire(knowledge_root: Path, **_: object) -> int:
        for f in (knowledge_root / "raw" / "auto-memory").rglob("*.md"):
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


def test_stage_through_a_symlinked_scope_resolves_outside_the_store(tmp_path: Path) -> None:
    """The ``setup-symlinks.sh`` layout: the scope directory links to the project's
    memory directory, which lies OUTSIDE every store location. Opening the store cannot
    bind that write (no store owns its resolved target), so it is the one case that
    stays on the unbound branch; the write still lands. The operator ruling on
    athenaeum#3848 ("accept targets inside the store, refuse only targets outside it")
    is left to the unbound-view refusal step of athenaeum#3646, not enforced here."""
    projects_root = tmp_path / "claude-projects"
    note = projects_root / "proj-a" / "memory" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("a fact\n", encoding="utf-8")
    old = time.time() - 86400
    os.utime(note, (old, old))
    knowledge_root = tmp_path / "knowledge"
    scope = knowledge_root / "raw" / "auto-memory" / "proj-a"
    scope.parent.mkdir(parents=True)
    scope.symlink_to(note.parent)
    assert local.probe(scope).resolved == note.parent.resolve()
    staged: list[Path] = []
    real = mod._stage_file

    def _spy(*a: object, **k: object) -> Path:
        out = real(*a, **k)  # type: ignore[arg-type]
        staged.append(out)
        return out

    mod_stage = mod._stage_file
    try:
        mod._stage_file = _spy  # type: ignore[assignment]
        with record_unbound_writes() as writes:
            mod._cmd_import_memory(_args(tmp_path, knowledge_root, projects_root))
    finally:
        mod._stage_file = mod_stage
    assert staged, "the staging write was never reached"
    assert note.read_text(encoding="utf-8") == "a fact\n"
    assert [w.name for w in writes.from_modules("_cmd_import_memory.py")] == [
        "auto-memory/proj-a/note.md"
    ]
