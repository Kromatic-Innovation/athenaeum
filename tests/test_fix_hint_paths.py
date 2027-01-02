# SPDX-License-Identifier: Apache-2.0
"""Fix hints name places a package user actually has (athenaeum#3393).

``athenaeum doctor`` and ``athenaeum init`` print fix hints. A user who
installed the wheel has no repository checkout, so a hint that says
``examples/claude-code/README.md`` or ``docs/guides/sidecar.md`` points at
nothing. Hints now name a shipped example at its installed location and a
document that is not in the wheel by URL.

The acceptance bar is the installed package, not this checkout: the test
builds the wheel, unpacks it into a temporary directory (a pure-Python
wheel's install is its unpacked contents), and runs the hints from that
copy in a subprocess, with this environment supplying only the runtime
dependencies. Every absolute path a hint prints must exist, and no hint may
print a repository-relative ``examples/`` or ``docs/`` path.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from tests.environ_support import child_environ

_REPO_ROOT = Path(__file__).parent.parent

#: An absolute path inside a hint: starts with ``/`` not preceded by a word
#: character, ``:`` or ``/`` (so a URL's ``https://host/...`` is not one) or
#: by a backtick (a quoted slash command such as Claude Code's login command).
_ABS_PATH = re.compile(r"(?<![\w:/.`])(/[^\s'\"(),;`]+)")

#: A repository-relative path a package user does not have.
_REPO_RELATIVE = re.compile(r"(?<![\w/:.-])(?:examples|docs)/")

#: Run from the unpacked wheel: prints a JSON list of every hint string.
_PROBE = r"""
import json, os, sys
from pathlib import Path

target, work = sys.argv[1], Path(sys.argv[2])
sys.path.insert(0, target)

import athenaeum
from athenaeum import doctor
from athenaeum.request_context import RequestContext, acting_as

assert Path(athenaeum.__file__).is_relative_to(target), athenaeum.__file__

hints = []
claude_dir = work / "claude"
claude_dir.mkdir()
with acting_as(RequestContext.system("cli")):
    # No settings.json at all.
    hints.append(doctor.check_hooks_present(claude_dir).fix)
    # A registered hook whose script is gone.
    (claude_dir / "settings.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"matcher": "", "hooks": [{"type": "command",
         "command": str(work / "gone" / "athenaeum" / "user-prompt-recall.sh")}]}]}}))
    hints.append(doctor.check_hooks_present(claude_dir).fix)
    hints.append(doctor._api_key_fix())
    hints.append(doctor._hooks_fix(claude_dir / "settings.json"))

# `athenaeum init` with no key and no `claude` binary prints doctor's key-mode fix.
import contextlib, io
from athenaeum.cli import main
err = io.StringIO()
with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
    rc = main(["init", "--path", str(work / "knowledge")])
assert rc == 0, rc
fix_lines = [line for line in err.getvalue().splitlines() if line.strip().startswith("fix:")]
assert fix_lines, err.getvalue()
hints.extend(fix_lines)
print(json.dumps(hints))
"""


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The athenaeum wheel built from this checkout, unpacked as an install."""
    pytest.importorskip("build", reason="`build` not installed; `pip install athenaeum[dev]`")
    outdir = tmp_path_factory.mktemp("dist")
    built = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(outdir),
            str(_REPO_ROOT),
        ],
        capture_output=True,
        text=True,
    )
    assert built.returncode == 0, f"wheel build failed:\n{built.stdout}\n{built.stderr}"
    wheels = list(outdir.glob("*.whl"))
    assert len(wheels) == 1, wheels
    target = tmp_path_factory.mktemp("site")
    with zipfile.ZipFile(wheels[0]) as wheel:
        wheel.extractall(target)
    return target


def _hints(installed_wheel: Path, tmp_path: Path) -> list[str]:
    env = child_environ(
        {k: v for k, v in os.environ.items() if k not in {"ANTHROPIC_API_KEY", "PYTHONPATH"}}
    )
    env["ATHENAEUM_CACHE_DIR"] = str(tmp_path / "cache")
    env["ATHENAEUM_CLAUDE_CLI_BIN"] = str(tmp_path / "no-such-claude")
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir()
    probe = subprocess.run(
        [sys.executable, "-c", _PROBE, str(installed_wheel), str(tmp_path)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=child_environ(env),
    )
    assert probe.returncode == 0, f"probe failed:\n{probe.stdout}\n{probe.stderr}"
    return json.loads(probe.stdout.strip().splitlines()[-1])


def test_every_path_a_hint_prints_exists_in_an_installed_package(
    installed_wheel: Path, tmp_path: Path
) -> None:
    hints = _hints(installed_wheel, tmp_path)
    printed = [(hint, match.rstrip(".")) for hint in hints for match in _ABS_PATH.findall(hint)]
    # Not vacuous: the hints name shipped examples, and they resolve inside
    # the installed copy rather than this checkout.
    assert printed, hints
    assert any(Path(path).is_relative_to(installed_wheel) for _, path in printed), printed
    missing = [(path, hint) for hint, path in printed if not Path(path).exists()]
    assert not missing, missing


def test_no_hint_prints_a_repository_relative_path(installed_wheel: Path, tmp_path: Path) -> None:
    relative = [hint for hint in _hints(installed_wheel, tmp_path) if _REPO_RELATIVE.search(hint)]
    assert not relative, relative


def test_path_patterns_catch_what_they_are_for() -> None:
    """Negative controls for the two patterns above."""
    hint = "merge /x/y/settings-snippet.json into /h/s.json — see https://e.org/a/b"
    assert _ABS_PATH.findall(hint) == [
        "/x/y/settings-snippet.json",
        "/h/s.json",
    ]
    assert _ABS_PATH.findall("then run `claude` and `/login`") == []
    assert _REPO_RELATIVE.search("see examples/claude-code/README.md")
    assert _REPO_RELATIVE.search("see docs/guides/sidecar.md")
    assert not _REPO_RELATIVE.search("see https://e.org/blob/main/docs/guides/sidecar.md")
    assert not _REPO_RELATIVE.search("see /site/athenaeum/examples/claude-code/README.md")
