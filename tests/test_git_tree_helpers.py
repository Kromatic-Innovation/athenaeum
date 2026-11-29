# SPDX-License-Identifier: Apache-2.0
"""The shared git-tree test helpers in ``tests/conftest.py`` (athenaeum#3405)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.conftest import copy_git_tree, disable_git_background_work


def _config(repo: Path, key: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--get", key],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_disable_git_background_work_sets_both_keys(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    disable_git_background_work(tmp_path)
    assert _config(tmp_path, "maintenance.auto") == "false"
    assert _config(tmp_path, "gc.auto") == "0"


def test_copy_git_tree_skips_lock_files_under_git_only(tmp_path: Path) -> None:
    src = tmp_path / "src"
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    (src / "a.txt").write_text("a\n")
    (src / "keep.lock").write_text("working-tree lock-named file\n")
    (src / ".git" / "objects" / "maintenance.lock").write_text("")
    (src / ".git" / "index.lock").write_text("")
    dst = copy_git_tree(src, tmp_path / "dst")
    assert (dst / "a.txt").read_text() == "a\n"
    assert (dst / "keep.lock").exists()  # outside .git: copied
    assert not (dst / ".git" / "objects" / "maintenance.lock").exists()
    assert not (dst / ".git" / "index.lock").exists()
    assert (dst / ".git" / "HEAD").exists()
