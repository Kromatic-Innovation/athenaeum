# SPDX-License-Identifier: Apache-2.0
"""Jobs that can sign in install only hash-locked packages (athenaeum#4404).

A job that reads a repository secret or may request an identity token
(`id-token: write`) must not run a package whose exact files were not known in
advance. `find_unlocked_installs` reads each such job and reports every install
command that is neither

- `pip install --require-hashes --only-binary :all:` (without `--only-binary`,
  a source archive's build downloads its own requirements unchecked), nor
- `pip install --no-deps --no-build-isolation <folder in the checkout>`
  (athenaeum itself), with no other option than `-e` and `-q`.

It understands `pip`, `pip3`, `python -m pip`, `python -mpip`, `uv pip`, options before
`install`, backslash continuations, several commands on one line, commands
inside quotes (`bash -c "..."`), repository scripts named in a `run:` step and
the scripts those name, local composite actions, and local reusable workflows.
`python -m build` without `--no-isolation` counts, because it downloads the
build backend. `uv sync`, `uv run`, `uvx`, `pipx`, `poetry`, `pip-sync`, `hatch`,
`tox`, `nox`, `make install` and similar always count: allow one here, on
purpose, if a job ever needs it.

OUT OF REACH, because this reads text and runs nothing:

- a command name built at run time (`$PIP install x`, `eval "$cmd"`);
- a script reached through a variable (`"$DIR/setup.sh"`), after `cd`, or
  through a `defaults:` working directory (a step's own `working-directory:` is
  followed), a script with no `.sh`, `.bash` or `.py` ending, a Python script
  that assembles its command from variables, a downloaded script
  (`curl ... | sh`), or an install made by a Python module the job imports or
  runs with `python -m` or `pytest`;
- what an action from another repository does (those are pinned to a commit,
  which the last test here checks);
- a `make` target, other than one named `install`, that installs;
- pip settings outside the command (`PIP_NO_BINARY`, `pip.conf`);
- a command that follows, on the same line, a `#` inside a quoted string that
  began on an earlier line;
- installers for other languages (`npm`, `apt-get`);
- `${{ github.token }}`: only the `secrets` context and `id-token` select a job.

Offline: reads committed files only.
"""

from __future__ import annotations

import ast
import copy
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
EVALS_JOBS = {"embedding-suite", "eval", "calibration", "north-star"}

LOCKED_INSTALL = [
    "python -m pip install --require-hashes --only-binary :all: -r requirements-evals.txt",
    "python -m pip install --no-deps --no-build-isolation -e .",
]
RELEASE_INSTALL = [
    "python -m pip install --require-hashes --only-binary :all: -r requirements-release.txt"
]

# A command name: first, after a space or a folder, or as `python -m NAME`,
# which Python also accepts as `-mNAME`.
_NAME = r"(?:^|[\s/=]|\s-\w*m)"
_PIP = re.compile(_NAME + r"pip[\d.]*(?:\s+\S+)*?\s+(?:install|download|wheel|sync)(?=\s|$)")
_BUILD = re.compile(r"(?:\s-\w*m\s*build|(?:^|[\s/])pyproject-build)(?=\s|$)")
_OTHER = re.compile(
    _NAME + r"(?:uvx|pipx|pip-sync|pip-compile|easy_install|poetry|pdm|pipenv|conda|mamba"
    r"|hatch|tox|nox|make(?:\s+\S+)*?\s+install"
    r"|uv(?:\s+-\S+)*\s+(?:sync|run|tool|add|build|x))(?=\s|$)"
)
# A quoted string (kept) or a comment (dropped), whichever starts first.
_QUOTED_OR_COMMENT = re.compile(r"""("(?:\\.|[^"\\])*"|'[^']*')|(?:^|(?<=\s))#.*""")
_CHECKOUT_FOLDER = re.compile(r"\.(?:/[\w./-]*)?(?:\[[\w,-]*\])?")
_LOCAL_OPTIONS = {"--no-deps", "--no-build-isolation", "-e", "--editable", "-q", "--quiet"}
_SCRIPT = re.compile(r"[\w./-]*[\w-]\.(?:sh|bash|py)(?![\w.])")


def _commands(script: str) -> Iterator[str]:
    """Each simple command, without comments, quotes or list punctuation."""
    script = re.sub(r"\\\r?\n", " ", script)
    for line in script.splitlines():
        line = _QUOTED_OR_COMMENT.sub(lambda m: m[1] or "", line)
        # Dropping quotes, and commas between list items, also turns a Python
        # argument list, `["pip", "install", "x"]`, into the command it runs.
        line = re.sub(r"\s,|,\s", " ", re.sub(r"[\"']", " ", line))
        for command in re.split(r"&&|\|\||[;|&()`{}]", line):
            if command.strip():
                yield " ".join(command.split())


def _is_locked(command: str) -> bool:
    if _OTHER.search(command):
        return False
    if build := _BUILD.search(command):
        return bool({"--no-isolation", "-n"} & set(command[build.end() :].split()))
    pip = _PIP.search(command)
    if pip is None:
        return True
    # Only what follows `install` counts as an option of it.
    args = command[pip.end() :].split()
    if "--require-hashes" in args:
        # A later `--no-binary` or second `--only-binary` would undo the first.
        only = re.findall(r"--only-binary[ =](\S+)", " ".join(args))
        return only == [":all:"] and not any(arg.startswith("--no-binary") for arg in args)
    options = {arg for arg in args if arg.startswith("-")}
    if not {"--no-deps", "--no-build-isolation"} <= options <= _LOCAL_OPTIONS:
        return False
    targets = [arg for arg in args if not arg.startswith("-")]
    return bool(targets) and all(
        _CHECKOUT_FOLDER.fullmatch(t) and not t.endswith((".whl", ".zip", ".gz")) for t in targets
    )


_RUNNERS = {"run", "Popen", "call", "check_call", "check_output", "system", "popen"}


def _python_commands(source: str) -> str:
    """The command lines a Python script holds, one per line.

    Lists and tuples of strings, and strings passed straight to a function such
    as `subprocess.run` or `os.system`. Not every string: docstrings and error
    messages in this repository tell people to run `pip install`.
    """
    lines: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.List | ast.Tuple):
            words = [e.value if isinstance(e, ast.Constant) else "_" for e in node.elts]
            lines.append(" ".join(str(word) for word in words))
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in _RUNNERS:
                lines += [str(a.value) for a in node.args if isinstance(a, ast.Constant)]
    return "\n".join(lines)


def _unlocked_in_script(script: str, seen: set[Path], folder: str = ".") -> list[str]:
    found: list[str] = []
    for command in _commands(script):
        if not _is_locked(command):
            found.append(command)
        for name in _SCRIPT.findall(command):
            places = [REPO_ROOT / folder / name, REPO_ROOT / name.lstrip("/")]
            path = next((p.resolve() for p in places if p.is_file()), REPO_ROOT)
            if path in seen or path == REPO_ROOT or not path.is_relative_to(REPO_ROOT.resolve()):
                continue
            seen.add(path)
            text = path.read_text(encoding="utf-8")
            if path.suffix == ".py":
                text = _python_commands(text)
            inner = _unlocked_in_script(text, seen, folder)
            found += [f"{name}: {command}" for command in inner]
    return found


def _unlocked_in_uses(uses: str, seen: set[Path]) -> list[str]:
    """Follow `uses: ./...`, a composite action or a reusable workflow."""
    if not uses.startswith("./"):
        return []
    target = REPO_ROOT / uses
    if target.is_dir():
        files = [target / "action.yml", target / "action.yaml"]
        target = next((path for path in files if path.exists()), target)
    if target in seen:
        return []
    seen.add(target)
    assert target.is_file(), f"`uses: {uses}` names no file"
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    parts = list(data.get("jobs", {}).values()) or [data.get("runs", {})]
    return [f"{uses}: {text}" for part in parts for text in _unlocked_in_job(part, seen)]


def _unlocked_in_job(job: dict[str, Any], seen: set[Path] | None = None) -> list[str]:
    seen = set() if seen is None else seen
    found = _unlocked_in_uses(job.get("uses", ""), seen)
    for step in job.get("steps", []):
        found += _unlocked_in_script(step.get("run", ""), seen, step.get("working-directory", "."))
        found += _unlocked_in_uses(step.get("uses", ""), seen)
    return found


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict | list):
        for item in node.values() if isinstance(node, dict) else node:
            yield from _strings(item)


def can_sign_in(workflow: dict[str, Any], job: dict[str, Any]) -> bool:
    """True when *job* reads the `secrets` context or may mint an identity token."""
    permissions = job.get("permissions", workflow.get("permissions"))
    if permissions == "write-all":
        return True
    if isinstance(permissions, dict) and permissions.get("id-token") == "write":
        return True
    # Context names are not case-sensitive, and an expression may contain `}`.
    # Reading on to the end of the string can only select a job too many.
    pattern = re.compile(r"\$\{\{.*\bsecrets\b", re.IGNORECASE | re.DOTALL)
    return "secrets" in job or any(map(pattern.search, _strings([job, workflow.get("env")])))


def find_unlocked_installs(workflow: dict[str, Any]) -> dict[str, list[str]]:
    """{job: unlocked install commands} over the jobs that can sign in."""
    found = {
        name: _unlocked_in_job(job)
        for name, job in workflow["jobs"].items()
        if can_sign_in(workflow, job)
    }
    return {name: commands for name, commands in found.items() if commands}


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _workflow_names() -> list[str]:
    return sorted(p.name for p in WORKFLOWS.iterdir() if p.suffix in {".yml", ".yaml"})


# --- the committed workflows ------------------------------------------------


@pytest.mark.parametrize("name", _workflow_names())
def test_no_job_that_can_sign_in_runs_an_unlocked_install(name: str) -> None:
    assert find_unlocked_installs(_load(name)) == {}


def test_the_jobs_known_to_sign_in_are_selected() -> None:
    # Guards the guard: a selector that matched nothing would pass everything.
    evals, release = _load("evals.yml"), _load("release.yml")
    assert {n for n, j in evals["jobs"].items() if can_sign_in(evals, j)} == EVALS_JOBS - {
        "embedding-suite"
    }
    assert {n for n, j in release["jobs"].items() if can_sign_in(release, j)} == {
        "build",
        "publish",
    }


def _step(job: dict[str, Any], name: str) -> list[str]:
    (step,) = [s for s in job["steps"] if s.get("name") == name]
    return step["run"].strip().splitlines()


def test_the_tools_of_jobs_without_a_sign_in_are_hash_locked() -> None:
    # athenaeum#4512. The editable installs in these jobs keep the constraints
    # file: pip accepts no hash for a folder in the checkout.
    locked = "python -m pip install --require-hashes --only-binary :all: -r "
    jobs = _load("ci.yml")["jobs"]
    test_install = _step(jobs["test"], "Install dependencies (with vector extras)")
    assert test_install[-1] == locked + "requirements-uv.txt"
    # The pip that setup-python brings is enough, so nothing upgrades it unpinned.
    floors = _commands("\n".join(_step(jobs["floors"], "Install at the declared floors")))
    assert [c for c in floors if _PIP.search(c)] == [
        "pip install -e .[dev,mcp] -c /tmp/floor-constraints.txt"
    ]
    hygiene = _load("oss-readiness.yml")["jobs"]["pypi-hygiene"]
    assert _step(hygiene, "Install the checkers") == [locked + "requirements-checkers.txt"]


def test_every_evals_job_and_the_required_ci_job_run_the_same_locked_install() -> None:
    evals, ci = _load("evals.yml")["jobs"], _load("ci.yml")["jobs"]
    assert set(evals) == EVALS_JOBS
    for name, job in {**evals, "locked-install": ci["locked-install"]}.items():
        assert _step(job, "Install dependencies") == LOCKED_INSTALL, name
        (python,) = [s for s in job["steps"] if "setup-python" in s.get("uses", "")]
        assert python["with"]["python-version"] == "3.13", name
        assert job["runs-on"] == "ubuntu-latest", name


LOCKED_JOBS = {
    "locked-install": "LOCKED_INSTALL_RESULT",
    "locked-release-build": "LOCKED_RELEASE_BUILD_RESULT",
}


@pytest.mark.parametrize(("name", "variable"), LOCKED_JOBS.items())
def test_ci_required_and_the_attestation_gate_on_the_locked_jobs(name: str, variable: str) -> None:
    jobs = _load("ci.yml")["jobs"]
    assert name in jobs["ci-required"]["needs"]
    (step,) = jobs["ci-required"]["steps"]
    assert step["env"][variable] == f"${{{{ needs.{name}.result }}}}"
    pairs = next(ln for ln in step["run"].splitlines() if ln.strip().startswith("for pair in"))
    assert f'"{name}:${variable}"' in pairs
    assert name in jobs["publish_attestation"]["needs"]
    assert f"needs.{name}.result == 'success'" in jobs["publish_attestation"]["if"]


@pytest.mark.parametrize("name", LOCKED_JOBS)
def test_the_locked_jobs_always_run_and_can_fail(name: str) -> None:
    # `CI Required` accepts `skipped`, so any other condition would let a broken
    # file merge. The one allowed skip is a tree that already passed CI.
    job = _load("ci.yml")["jobs"][name]
    assert job["needs"] == ["check_duplicate"]
    assert job["if"] == "needs.check_duplicate.outputs.skip != 'true'"
    for part in [job, *job["steps"]]:
        assert "continue-on-error" not in part
    assert not [step for step in job["steps"] if "if" in step]


def test_pull_requests_run_the_release_build_commands() -> None:
    # The release job runs on a tag only, too late to learn the file is broken.
    release = _load("release.yml")["jobs"]["build"]
    required = _load("ci.yml")["jobs"]["locked-release-build"]
    hygiene = _load("oss-readiness.yml")["jobs"]["pypi-hygiene"]
    build = ["python -m build --no-isolation"]
    for job, build_step in [
        (release, "Build distributions"),
        (required, "Build distributions"),
        (hygiene, "Build sdist + wheel"),
    ]:
        assert _step(job, "Install build tooling") == RELEASE_INSTALL
        assert _step(job, build_step) == build
        (python,) = [s for s in job["steps"] if "setup-python" in s.get("uses", "")]
        assert python["with"]["python-version"] == "3.13"
    # A fresh runner with nothing else installed: another package set could
    # supply what requirements-release.txt is missing.
    assert [s["run"].split()[2] for s in required["steps"] if "run" in s] == ["pip", "build"]


# --- counter-examples: each must be reported when added to the `eval` job ----


def _eval_job_with(step: dict[str, Any]) -> dict[str, list[str]]:
    workflow = copy.deepcopy(_load("evals.yml"))
    workflow["jobs"]["eval"]["steps"].insert(2, step)
    return find_unlocked_installs(workflow)


@pytest.mark.parametrize(
    "run",
    [
        "pip install pyyaml",
        "pip3 install pyyaml",
        "pip3.13 install pyyaml",
        "python -m pip install --upgrade pip",
        "python3 -I -m pip --quiet install pyyaml",
        '"$PYTHON" -m pip install pyyaml',
        "/opt/venv/bin/pip install pyyaml",
        "PIP_NO_INPUT=1 pip install pyyaml",
        "pip --log out.txt install pyyaml",
        'pip install -e ".[dev,vector]"',
        'pip install -e ".[dev,vector]" -c requirements-ci.txt',
        "pip install -r requirements-ci.txt",
        "python -m \\\n  pip \\\n  install \\\n  pyyaml",
        "set -e; pip install pyyaml",
        "true && pip install pyyaml || exit 1",
        "if ! pip install pyyaml; then exit 1; fi",
        "echo $(pip install pyyaml)",
        "bash -c 'pip install pyyaml'",
        "pip download pyyaml",
        "uv pip install pyyaml",
        "uv pip sync requirements-ci.txt",
        "uv sync",
        "uv run pytest",
        "uvx ruff",
        "pipx install ruff",
        "python -m build",
        "python -mpip install pyyaml",
        "python -Impip install pyyaml",
        "python -mbuild",
        "pip-sync requirements-ci.txt",
        "hatch run test",
        "tox -e py313",
        "python -m nox",
        "make -C tools install",
        'echo "step #1" && pip install pyyaml',
        "echo 'step #1'; pip install pyyaml",
        # Flags that look right but are not enough, or belong to something else.
        "pip install pyyaml  # --require-hashes --only-binary :all:",
        "pip install pyyaml && echo --no-deps --no-build-isolation .",
        "pip install --no-deps --no-build-isolation pyyaml",
        "pip install --no-deps -e .",
        "pip install --no-deps --no-build-isolation -r ./requirements-ci.txt",
        "pip install --no-deps --no-build-isolation -r./requirements-ci.txt",
        "pip install --no-deps --no-build-isolation /tmp/pyyaml-6.0-py3-none-any.whl",
        "pip install --no-deps --no-build-isolation ./pyyaml-6.0-py3-none-any.whl",
        "pip install --require-hashes --only-binary :all: --no-binary :all: -r r.txt",
        "pip install --require-hashes --only-binary=:all: --only-binary=:none: -r r.txt",
        "pip install --require-hashes -r requirements-evals.txt",
        "import subprocess\nsubprocess.run(['pip', 'install', 'pyyaml'])",
        'subprocess.run([sys.executable, "-m", "pip", "install", "pyyaml"])',
    ],
)
def test_an_unlocked_install_added_to_the_eval_job_is_reported(run: str) -> None:
    assert list(_eval_job_with({"run": run})) == ["eval"]


@pytest.mark.parametrize(
    "run",
    [
        "\n".join(LOCKED_INSTALL),
        "uv pip install --require-hashes --only-binary :all: -r requirements-evals.txt",
        "pip install --require-hashes \\\n  --only-binary=:all: \\\n  -r requirements-evals.txt",
        "python -m build --no-isolation",
        "# pip install pyyaml",
        "echo ready  # don't pip install pyyaml",
        'pip install --no-deps --no-build-isolation -q -e ".[dev,vector]"',
        "pip check",
        "pip freeze",
        "pytest tests/ -m embedding",
    ],
)
def test_a_locked_install_or_no_install_is_not_reported(run: str) -> None:
    job = {"permissions": {"id-token": "write"}, "steps": [{"run": run}]}
    assert find_unlocked_installs({"jobs": {"eval": job}}) == {}


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setitem(globals(), "REPO_ROOT", tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "inner.sh").write_text("python -m pip install pyyaml\n")
    (tmp_path / "scripts" / "outer.sh").write_text("set -e\nbash scripts/inner.sh\n")
    (tmp_path / "scripts" / "setup.py").write_text(
        "import subprocess, sys\n"
        'subprocess.run([sys.executable, "-m", "pip", "install", "pyyaml"], check=True)\n'
    )
    (tmp_path / "scripts" / "message.py").write_text('print("pip install pyyaml first")\n')
    (tmp_path / "scripts" / "clean.sh").write_text("echo ready\n")
    action = tmp_path / ".github" / "actions" / "setup"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: pip install pyyaml\n"
    )
    return tmp_path


@pytest.mark.parametrize(
    "step",
    [
        {"run": "bash scripts/inner.sh"},
        {"run": "./scripts/outer.sh --fast"},
        {"run": "python scripts/setup.py"},
        {"run": "./inner.sh", "working-directory": "scripts"},
        {"run": "./outer.sh", "working-directory": "./scripts"},
        {"uses": "./.github/actions/setup"},
    ],
)
def test_an_install_behind_a_script_or_local_action_is_reported(
    fake_repo: Path, step: dict[str, Any]
) -> None:
    workflow = {"jobs": {"eval": {"permissions": {"id-token": "write"}, "steps": [step]}}}
    assert list(find_unlocked_installs(workflow)) == ["eval"]


@pytest.mark.parametrize("run", ["bash scripts/clean.sh", "python scripts/message.py"])
def test_a_script_that_installs_nothing_is_not_reported(fake_repo: Path, run: str) -> None:
    job = {"permissions": {"id-token": "write"}, "steps": [{"run": run}]}
    assert find_unlocked_installs({"jobs": {"eval": job}}) == {}


_INSTALL = [{"run": "pip install pyyaml"}]


@pytest.mark.parametrize(
    ("top", "job", "selected"),
    [
        ({}, {"permissions": {"id-token": "write"}}, True),
        ({"permissions": {"id-token": "write"}}, {}, True),
        ({"permissions": "write-all"}, {}, True),
        ({"env": {"K": "${{ secrets.K }}"}}, {}, True),
        ({}, {"env": {"K": "${{ secrets['K'] }}"}}, True),
        ({}, {"env": {"K": "${{ toJSON(secrets) }}"}}, True),
        ({}, {"env": {"K": "${{ format('{0}', secrets.K) }}"}}, True),
        ({}, {"env": {"K": "${{ format('{{{0}}}', secrets.K) }}"}}, True),
        ({}, {"env": {"K": "${{ SECRETS.K }}"}}, True),
        ({}, {"env": {"K": "${{\n  secrets.K\n}}"}}, True),
        ({}, {"env": {"K": "no secrets here"}}, False),
        ({}, {"secrets": "inherit"}, True),
        # A job's own permissions replace the workflow's.
        ({"permissions": {"id-token": "write"}}, {"permissions": {"contents": "read"}}, False),
        ({"permissions": {"contents": "read"}}, {}, False),
    ],
)
def test_which_jobs_can_sign_in(top: dict[str, Any], job: dict[str, Any], selected: bool) -> None:
    workflow = {**top, "jobs": {"j": {**job, "steps": _INSTALL}}}
    assert bool(find_unlocked_installs(workflow)) is selected


# --- actions ----------------------------------------------------------------


def _uses(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                yield value
            else:
                yield from _uses(value)
    elif isinstance(node, list):
        for item in node:
            yield from _uses(item)


def test_every_action_is_pinned_to_a_full_commit() -> None:
    uses = {(name, ref) for name in _workflow_names() for ref in _uses(_load(name)["jobs"])}
    assert len(uses) > 10
    loose = [u for u in sorted(uses) if not re.search(r"^\./|@[0-9a-f]{40}$", u[1])]
    assert loose == []
