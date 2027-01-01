# SPDX-License-Identifier: Apache-2.0
"""The steps after the last phase of a run say that they start and how long they took
(athenaeum#4592)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import _cmd_run, librarian
from athenaeum.cli import main

STEPS = ["search index", "status figures", "undo copies"]


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines of the steps, without their times."""
    said = [m for m in caplog.messages if m.startswith("step after the run/")]
    return [m.removeprefix("step after the run/").split(":")[0] for m in said]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(librarian, "run", lambda *a, **k: 0)
    (tmp_path / "k" / "wiki").mkdir(parents=True)
    (tmp_path / "k" / "raw").mkdir()
    return tmp_path / "k"


def test_each_step_has_a_start_and_a_done_line(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        assert main(["run", "--path", str(root)]) == 0
    assert _lines(caplog) == [f"{step} {what}" for step in STEPS for what in ("starts", "done")]
    done = [m for m in caplog.messages if "status figures done" in m]
    assert "wall=" in done[0] and "cpu=" in done[0]


def test_a_step_that_fails_still_says_how_long_it_took(
    root: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(_cmd_run, "refresh_index_after_run", broken)
    with caplog.at_level("INFO"), pytest.raises(RuntimeError, match="injected"):
        main(["run", "--path", str(root)])
    assert _lines(caplog) == ["search index starts", "search index done"]


def test_a_dry_run_has_no_such_steps(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        assert main(["run", "--dry-run", "--path", str(root)]) == 0
    assert _lines(caplog) == []
