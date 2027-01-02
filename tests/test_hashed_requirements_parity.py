# SPDX-License-Identifier: Apache-2.0
"""The hash-locked files agree with the pins they are made from (athenaeum#4404).

`requirements-evals.txt`, `requirements-release.txt`, `requirements-uv.txt` and
`requirements-checkers.txt` (athenaeum#4512) are written by
`scripts/lock_hashed_requirements.py` from `requirements-ci.txt` and
`pyproject.toml`'s exact pins. A version changed in one place only would make
the paid eval jobs run something CI never tested.

`pip install --no-deps -e .` installs none of athenaeum's own requirements, so
the file must also hold every one that `pyproject.toml` declares.

Compares names, versions and declared ranges, never digests or their order:
Dependabot rewrites the hashes itself. Offline.
"""

from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "lock_hashed_requirements", REPO_ROOT / "scripts" / "lock_hashed_requirements.py"
)
assert _spec is not None and _spec.loader is not None
lock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lock)

CI_LOCK = (REPO_ROOT / "requirements-ci.txt").read_text(encoding="utf-8")
PYPROJECT = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
FILES = [lock.EVALS_FILE, lock.RELEASE_FILE, lock.UV_FILE, lock.CHECKERS_FILE]


def _text(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", FILES)
def test_committed_file_matches_its_pins(name: str) -> None:
    problems = lock.check(name, _text(name), lock.expected_pins(CI_LOCK, PYPROJECT)[name])
    assert problems == [], "\n".join([*problems, "Run: python scripts/lock_hashed_requirements.py"])


def test_check_mode_passes_on_the_committed_files(capsys: pytest.CaptureFixture[str]) -> None:
    assert lock.main(["--check"]) == 0
    assert "OK" in capsys.readouterr().out


def test_evals_file_holds_every_declared_requirement_in_range() -> None:
    data = tomllib.loads(PYPROJECT)
    extras = data["project"]["optional-dependencies"]
    declared = [
        *data["project"]["dependencies"],
        *extras["dev"],
        *extras["vector"],
        *data["build-system"]["requires"],
        "editables~=0.3",  # hatchling's requirement for an editable build
    ]
    entries = lock.parse_hashed(_text(lock.EVALS_FILE))
    for text in declared:
        requirement = Requirement(text)
        assert canonicalize_name(requirement.name) in entries, f"{text} is not in the file"
        version = entries[canonicalize_name(requirement.name)][0]
        assert requirement.specifier.contains(version, prereleases=True), f"{text}: {version}"


def test_release_file_holds_the_build_backend() -> None:
    entries = lock.parse_hashed(_text(lock.RELEASE_FILE))
    for text in ["build", *tomllib.loads(PYPROJECT)["build-system"]["requires"]]:
        assert canonicalize_name(Requirement(text).name) in entries


@pytest.mark.parametrize(
    ("name", "tools"), [(lock.UV_FILE, {"uv"}), (lock.CHECKERS_FILE, {"twine", "pyroma"})]
)
def test_tool_files_hold_their_tools(name: str, tools: set[str]) -> None:
    assert tools <= set(lock.parse_hashed(_text(name)))


@pytest.mark.parametrize("name", FILES)
def test_dependabot_can_read_and_update_the_file(name: str) -> None:
    # Limits read from dependabot-core's Python file fetcher and replacer: a
    # .txt file above 500,000 bytes is skipped without a message, a file with a
    # matching .in is treated as pip-compile output, and the first
    # `name==version` text wins, so a comment must not hold one.
    text = _text(name)
    assert re.fullmatch(r"requirements[\w-]*\.txt", name)
    assert len(text.encode()) < 450_000
    assert not (REPO_ROOT / name).with_suffix(".in").exists()
    assert not [ln for ln in text.splitlines() if ln.startswith("#") and "==" in ln]


# --- counter-examples -------------------------------------------------------

_H1, _H2 = "a" * 64, "b" * 64
_PINS = {"demo-pkg": ("Demo_Pkg", "1.0"), "other": ("other", "2.0")}
_GOOD = (
    f"# head\nDemo_Pkg==1.0 \\\n    --hash=sha256:{_H1}\nother==2.0 \\\n    --hash=sha256:{_H2}\n"
)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("Demo_Pkg==1.0", "Demo_Pkg==1.1", "demo-pkg is 1.1, but its pin is 1.0"),
        (f"other==2.0 \\\n    --hash=sha256:{_H2}\n", "", "other is missing"),
        ("other==2.0", "extra==3.0", "extra should not be listed"),
        (f" \\\n    --hash=sha256:{_H2}", "", "other has no sha256 hash"),
        (_H2, _H2[:-1], "unexpected text"),
        ("other==2.0", "other>=2.0", "unexpected text"),
        ("# head", f"other==2.0 --hash=sha256:{_H1}", "other is listed twice"),
    ],
)
def test_a_disagreement_is_reported(old: str, new: str, message: str) -> None:
    assert lock.check("f", _GOOD, _PINS) == []
    assert old in _GOOD
    problems = lock.check("f", _GOOD.replace(old, new), _PINS)
    assert any(message in problem for problem in problems), problems


def test_bumping_only_the_ci_lock_is_reported() -> None:
    # The shape of a version bump that missed the hashed file.
    bumped = re.sub(r"(?m)^numpy==\S+$", "numpy==999.0", CI_LOCK)
    assert bumped != CI_LOCK
    pins = lock.expected_pins(bumped, PYPROJECT)[lock.EVALS_FILE]
    (problem,) = lock.check(lock.EVALS_FILE, _text(lock.EVALS_FILE), pins)
    assert "numpy" in problem and "999.0" in problem


def test_a_stale_not_needed_entry_is_refused() -> None:
    without = re.sub(r"(?m)^zipp==\S+\n", "", CI_LOCK)
    with pytest.raises(ValueError, match="zipp"):
        lock.expected_pins(without, PYPROJECT)


# --- the writer, with PyPI replaced by a function ---------------------------


def _wheel(digest: str) -> dict:
    return {"packagetype": "bdist_wheel", "digests": {"sha256": digest}}


def test_render_lists_every_file_and_does_not_depend_on_order() -> None:
    files = [_wheel(_H2), {"packagetype": "sdist", "digests": {"sha256": _H1}}]
    text = lock.render(lock.EVALS_FILE, _PINS, lambda *_: files)
    assert text == lock.render(lock.EVALS_FILE, _PINS, lambda *_: files[::-1])
    assert lock.parse_hashed(text)["demo-pkg"] == ("1.0", frozenset({_H1, _H2}))
    assert lock.check(lock.EVALS_FILE, text, _PINS) == []


def test_render_refuses_a_release_without_a_wheel() -> None:
    sdist = [{"packagetype": "sdist", "digests": {"sha256": _H1}}]
    with pytest.raises(ValueError, match="no wheel"):
        lock.render(lock.EVALS_FILE, _PINS, lambda *_: sdist)
