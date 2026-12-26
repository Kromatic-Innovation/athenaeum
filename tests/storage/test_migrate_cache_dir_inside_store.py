# SPDX-License-Identifier: Apache-2.0
"""A cache dir inside the knowledge root is one config-error line, not a traceback (athenaeum#3680).

Both ``athenaeum storage migrate`` and ``athenaeum run`` (the migration check
before the run) used to let the storage layer's ``LocalRefusal`` escape.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import cli, layout_migrate
from athenaeum.init import init_knowledge_dir


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    return root


@pytest.fixture
def inside(knowledge: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = knowledge / ".cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    return cache


def _check(rc: int, capsys: pytest.CaptureFixture[str], knowledge: Path, cache: Path) -> None:
    captured = capsys.readouterr()
    assert rc == layout_migrate.EXIT_CONFIG_ERROR == 2
    assert "Traceback" not in captured.out + captured.err
    errors = [line for line in captured.err.splitlines() if line.strip()]
    assert len(errors) == 1
    assert str(cache) in errors[0] and str(knowledge) in errors[0]
    assert "must be outside the knowledge root" in errors[0]


def test_storage_migrate_names_both_paths(
    knowledge: Path, inside: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(["storage", "migrate", "--path", str(knowledge)])
    _check(rc, capsys, knowledge, inside)


def test_run_refuses_and_does_not_start(
    knowledge: Path,
    inside: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[object] = []
    monkeypatch.setattr("athenaeum.librarian.run", lambda *a, **kw: started.append(kw) or 0)
    rc = cli.main(["run", "--dry-run", "--knowledge-root", str(knowledge)])
    _check(rc, capsys, knowledge, inside)
    assert started == []


def test_cache_dir_outside_is_not_flagged(
    knowledge: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "elsewhere"))
    # The check runs before any store opens, so it takes the folder (athenaeum#3919).
    assert layout_migrate.cache_dir_inside_store_message(knowledge) is None
