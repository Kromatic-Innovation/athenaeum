# SPDX-License-Identifier: Apache-2.0
"""A changed file that may not be read does not stop the automatic commit (athenaeum#4534)."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import pytest

from athenaeum.storage.backends.git import _commit_all


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
@pytest.mark.parametrize("known", [False, True], ids=["new", "changed"])
def test_the_commit_takes_the_rest_and_names_the_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, known: bool
) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.name", "Ada Okonvar")
    _git(tmp_path, "config", "user.email", "ada@example.com")
    closed, page = tmp_path / "closed.md", tmp_path / "page.md"
    if known:
        closed.write_text("before\n")
        _git(tmp_path, "add", "closed.md")
        _git(tmp_path, "commit", "-q", "-m", "first")
    closed.write_text("after\n")
    page.write_text("A page.\n")
    closed.chmod(0)
    try:
        with caplog.at_level(logging.WARNING):
            assert _commit_all(tmp_path, "run") is not None
    finally:
        closed.chmod(0o644)

    assert _git(tmp_path, "show", "HEAD:page.md") == "A page.\n"
    assert "closed.md" in caplog.text
    assert "closed.md" in _git(tmp_path, "status", "--porcelain")  # still to be committed
    assert closed.read_text() == "after\n"

    assert _commit_all(tmp_path, "next run") is not None  # once it can be read
    assert _git(tmp_path, "show", "HEAD:closed.md") == "after\n"
