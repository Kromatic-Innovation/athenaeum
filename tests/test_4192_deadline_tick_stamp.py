# SPDX-License-Identifier: Apache-2.0
"""A triggered tick that stops at its deadline counts as a run (athenaeum#4192)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import librarian
from athenaeum.cli import main

_STAMP = "reasoning-trigger-stamp.json"
_CONFIG = "librarian:\n  reasoning_triggers:\n    backlog_files: 5\n"


def _root(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "knowledge"
    (root / "raw" / "sessions").mkdir(parents=True)
    (root / "wiki").mkdir()
    (root / "athenaeum.yaml").write_text(_CONFIG, encoding="utf-8")
    for n in range(3):
        (root / "raw" / "sessions" / f"2026010{n}T000000Z-aaaaaaa{n}.md").write_text(
            "a note\n", encoding="utf-8"
        )
    return root, tmp_path / "cache"


def _fake_run(root: Path, code: int, drains: int) -> Callable[..., int]:
    def _run(**_kwargs: Any) -> int:
        for path in sorted((root / "raw" / "sessions").glob("*.md"))[:drains]:
            path.unlink()
        return code

    return _run


def _tick(
    root: Path, cache: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    rc = main(
        ["ingest", "--if-triggered", "--path", str(root), "--cache-dir", str(cache)]
        + list(extra)
    )
    return rc, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_deadline_stop_after_work_advances_the_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setattr(librarian, "run", _fake_run(root, 75, 1))

    rc, _payload = _tick(root, cache, capsys)

    assert rc == 75
    assert (cache / _STAMP).exists()
    # Two files remain, below backlog_files=5: nothing fires at once.
    rc, payload = _tick(root, cache, capsys)
    assert (rc, payload["trigger"]) == (0, "none")


@pytest.mark.parametrize(
    ("code", "drains"),
    [
        (75, 0),  # nothing compiled: a batch in flight, or a failed poll
        (0, 0),  # nothing compiled, although the run was clean
        (1, 1),
        (3, 1),
    ],
)
def test_no_stamp_without_a_clean_or_productive_partial_run(
    code: int,
    drains: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setattr(librarian, "run", _fake_run(root, code, drains))

    rc, _payload = _tick(root, cache, capsys)

    assert rc == code
    assert not (cache / _STAMP).exists()


def test_dry_run_does_not_advance_the_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setattr(librarian, "run", _fake_run(root, 75, 1))

    _tick(root, cache, capsys, "--dry-run")

    assert not (cache / _STAMP).exists()
