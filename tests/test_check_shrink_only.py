# SPDX-License-Identifier: Apache-2.0
"""``scripts/check_shrink_only.py``: a listed file may only lose lines (athenaeum#3355)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

_SPEC = importlib.util.spec_from_file_location(
    "check_shrink_only", REPO / "scripts" / "check_shrink_only.py"
)
assert _SPEC is not None and _SPEC.loader is not None
check_shrink_only = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_shrink_only)

LISTED = "tests/fixtures/listed.txt"
OTHER = "tests/fixtures/other.txt"
BASE = "# header\n[upward]\na -> b\nc -> d  # why\n\n[storage]\ne -> f\n"


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str | None]) -> str:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            path.unlink()
        else:
            path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "--quiet", "-b", "develop")
    _commit(tmp_path, {LISTED: BASE})
    return tmp_path


def _check(repo: Path, head: str, *files: str, allow: str = "false") -> int:
    args = ["--base-sha", "develop", "--head-sha", head, "--allow-additions", allow]
    return check_shrink_only.main([*args, *(files or (LISTED,))], repo=repo)


def _head(repo: Path, files: dict[str, str | None]) -> str:
    _git(repo, "checkout", "--quiet", "-b", "change")
    return _commit(repo, files)


def test_an_added_line_fails_without_the_label(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = _head(repo, {LISTED: BASE + "g -> h\n"})
    assert _check(repo, head) == 1
    out = capsys.readouterr().out
    assert "  [storage] g -> h\n" in out
    assert f"::error file={LISTED}::" in out
    assert "a -> b" not in out


def test_an_added_line_passes_with_the_label(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = _head(repo, {LISTED: BASE + "g -> h\n"})
    assert _check(repo, head, allow="true") == 0
    out = capsys.readouterr().out
    assert "  [storage] g -> h\n" in out
    assert "layering-exception label; the additions are allowed" in out


def test_a_removed_line_passes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    head = _head(repo, {LISTED: BASE.replace("a -> b\n", "")})
    assert _check(repo, head) == 0
    assert capsys.readouterr().out == f"{LISTED} adds no line.\n"


def test_unchanged_entries_pass_whatever_their_order_and_comments(repo: Path) -> None:
    head = _head(repo, {LISTED: "[storage]\ne -> f\n[upward]\n# new note\nc -> d\n  a -> b\n"})
    assert _check(repo, head) == 0


def test_a_line_moved_to_another_section_is_an_addition(repo: Path) -> None:
    head = _head(repo, {LISTED: BASE.replace("a -> b\n", "") + "a -> b\n"})
    assert _check(repo, head) == 1


def test_a_new_file_is_skipped_and_the_files_after_it_are_still_checked(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = _head(repo, {OTHER: "x -> y\n", LISTED: BASE + "g -> h\n"})
    assert _check(repo, head, OTHER) == 0
    assert _check(repo, head, OTHER, LISTED) == 1
    assert f"{OTHER} does not exist at the merge base" in capsys.readouterr().out


def test_a_line_the_base_branch_removed_later_is_not_an_addition(repo: Path) -> None:
    """The comparison is with the merge base, not with the tip of the base branch."""
    head = _head(repo, {OTHER: "x\n"})
    _git(repo, "checkout", "--quiet", "develop")
    _commit(repo, {LISTED: BASE.replace("a -> b\n", "")})
    assert _check(repo, head) == 0


def test_a_file_missing_at_the_head_is_an_error_not_a_pass(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = _head(repo, {LISTED: None})
    assert _check(repo, head, allow="true") == 2
    assert "::error::git show" in capsys.readouterr().out


def test_an_unknown_commit_is_an_error(repo: Path) -> None:
    assert _check(repo, "0" * 40) == 2


def test_ci_runs_the_script_for_every_layering_file() -> None:
    workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    step = workflow.split("- name: Layering baselines only shrink", 1)[1].split("\n\n", 1)[0]
    assert "scripts/check_shrink_only.py" in step
    assert '--allow-additions "$HAS_EXCEPTION_LABEL"' in step
    assert "contains(github.event.pull_request.labels.*.name, 'layering-exception')" in step
    for name in ("tier_exceptions", "seam_contract_baseline", "private_import_baseline"):
        path = f"tests/fixtures/{name}.txt"
        assert path in step
        assert (REPO / path).is_file()
