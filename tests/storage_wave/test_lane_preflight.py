# SPDX-License-Identifier: Apache-2.0
"""``scripts/lane_preflight.py`` fails on each defect it names (athenaeum#3602).

Every test plants one defect in a throwaway git repository with a bare ``origin`` and asserts
the check exits non-zero; a clean repository is the positive control. The checks that need
the real tree (mypy, the merged-tree test run) are exercised on the real repository by CI
itself, not here.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.storage_wave.test_storage_boundary import REPO, _load_script

BRANCH = "lane/demo"
CYCLE_TEST = REPO / "tests" / "test_import_graph_acyclic.py"
LINT = REPO / "public-safe-lint.sh"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _commit(repo: Path, message: str = "change") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clean pushed lane branch cut from ``origin/develop``."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").write_text("")
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "develop", str(origin))
    _git(tmp_path, "init", "-q", "-b", "develop", str(repo))
    _git(repo, "remote", "add", "origin", str(origin))
    pkg = repo / "src" / "athenaeum"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "alpha.py").write_text('"""alpha."""\n\nVALUE = 1\n')
    (pkg / "beta.py").write_text('"""beta."""\n\nVALUE = 2\n')
    (repo / "tests").mkdir()
    shutil.copy(CYCLE_TEST, repo / "tests" / "test_import_graph_acyclic.py")
    shutil.copy(LINT, repo / "public-safe-lint.sh")
    (repo / "tests" / "storage_wave").mkdir()
    (repo / "tests" / "storage_wave" / "oserror_swallow_allowlist.txt").write_text("# none\n")
    (repo / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    _commit(repo, "base")
    _git(repo, "push", "-q", "origin", "develop")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    _git(repo, "push", "-q", "-u", "origin", BRANCH)
    return repo


def _preflight():
    return _load_script("lane_preflight")


def _run(repo: Path, check: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = _preflight().main(["--repo", str(repo), "--only", check, "--branch", BRANCH])
    return code, capsys.readouterr().out


def _push(repo: Path) -> None:
    _git(repo, "push", "-q", "origin", BRANCH)


@pytest.mark.parametrize("check", ["ruff", "lint", "cycles", "refusals", "frozen", "pushed"])
def test_a_clean_lane_passes(lane: Path, check: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run(lane, check, capsys)
    assert code == 0, out
    assert f"PASS {check}" in out


def test_e501_fails(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (lane / "src" / "athenaeum" / "alpha.py").write_text(f'X = "{"x" * 120}"\n')
    _commit(lane)
    _push(lane)
    code, out = _run(lane, "ruff", capsys)
    assert code != 0 and "E501" in out


def test_a_bare_issue_ref_fails(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (lane / "NOTES.md").write_text(
        "see " + "#" + "1234 for the reason\n"
    )  # built, so this file is clean
    _commit(lane)
    _push(lane)
    code, out = _run(lane, "lint", capsys)
    assert code != 0 and "FAIL lint" in out


def test_a_qualified_issue_ref_passes(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (lane / "NOTES.md").write_text("see athenaeum#1234 for the reason\n")
    _commit(lane)
    code, out = _run(lane, "lint", capsys)
    assert code == 0, out


def test_a_new_import_cycle_fails(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pkg = lane / "src" / "athenaeum"
    (pkg / "alpha.py").write_text("from athenaeum import beta\n\nVALUE = beta.VALUE\n")
    (pkg / "beta.py").write_text("from athenaeum import alpha\n\nVALUE = alpha.VALUE\n")
    _commit(lane)
    _push(lane)
    code, out = _run(lane, "cycles", capsys)
    assert code != 0 and "FAIL cycles" in out


def _finish_module(lane: Path, source: str, allowlist: str = "") -> None:
    wave = lane / "tests" / "storage_wave"
    (wave / "done").mkdir()
    (wave / "done" / "wx-demo.txt").write_text("alpha\n")
    (wave / "oserror_swallow_allowlist.txt").write_text(allowlist)
    (lane / "src" / "athenaeum" / "alpha.py").write_text(source)
    _commit(lane)
    _push(lane)


_SWALLOW = (
    "from athenaeum.storage import facade\n\n\n"
    "def load(p):\n    try:\n        return facade.read(p)\n"
    "    except OSError:\n        return None\n"
)


def test_a_swallowed_refusal_fails(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _finish_module(lane, _SWALLOW)
    code, out = _run(lane, "refusals", capsys)
    assert code != 0 and "alpha::load:1" in out


def test_a_reraised_refusal_passes(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fixed = _SWALLOW.replace(
        "    except OSError:",
        "    except (AccessDenied, LocalRefusal, BackendKeyError):\n        raise\n"
        "    except OSError:",
    )
    _finish_module(lane, fixed)
    code, out = _run(lane, "refusals", capsys)
    assert code == 0, out


def test_a_grown_allowlist_fails(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _finish_module(lane, _SWALLOW, allowlist="alpha::load:1\n")
    code, out = _run(lane, "refusals", capsys)
    assert code != 0 and "grew" in out


def test_an_unpushed_branch_fails(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (lane / "src" / "athenaeum" / "alpha.py").write_text("VALUE = 3\n")
    _commit(lane)  # committed, not pushed: origin/<branch> != HEAD
    code, out = _run(lane, "pushed", capsys)
    assert code != 0 and "push" in out


def test_a_branch_missing_on_origin_fails(lane: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(lane, "checkout", "-q", "-b", "lane/never-pushed")
    code = _preflight().main(
        ["--repo", str(lane), "--only", "pushed", "--branch", "lane/never-pushed"]
    )
    assert code != 0
    assert "does not exist" in capsys.readouterr().out


def test_a_branch_whose_name_only_suffixes_another_ref_is_missing(
    lane: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``origin/other/<name>`` exists; ``origin/<name>`` does not: still unpushed."""
    _git(lane, "checkout", "-q", "-b", "short")
    _git(lane, "push", "-q", "origin", "short:refs/heads/other/short")
    code = _preflight().main(["--repo", str(lane), "--only", "pushed", "--branch", "short"])
    assert code != 0
    assert "does not exist" in capsys.readouterr().out


def test_an_edit_to_the_frozen_file_fails_with_the_lane_message(
    lane: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    frozen = lane / "tests" / "storage_wave" / "frozen_signatures.txt"
    frozen.parent.mkdir(parents=True, exist_ok=True)
    frozen.write_text("m.f(p: Path) -> None\n")
    _commit(lane)
    _push(lane)
    code, out = _run(lane, "frozen", capsys)
    assert code != 0 and "do not regenerate" in out and "private helper" in out


def test_the_receipt_names_every_check_and_skip_is_not_a_pass(
    lane: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = _preflight().main(
        ["--repo", str(lane), "--branch", BRANCH, "--only", "frozen,pushed", "--skip", "pushed"]
    )
    out = capsys.readouterr().out
    assert code == 0 and "PASS frozen" in out and "SKIP pushed" in out
