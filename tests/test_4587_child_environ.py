# SPDX-License-Identifier: Apache-2.0
"""A spawn that raises prints no environment value (athenaeum#4587).

pytest prints the arguments of the functions in a traceback, and the ``env`` of
``subprocess.run`` is one. So tests build the environment of a child process with
``child_environ`` (tests/environ_support.py), which prints as its names. What athenaeum
builds for its own spawns is wrapped at ``Popen`` by tests/conftest.py. Not covered:
``--showlocals``, which prints the list that ``subprocess`` makes of it for the system call.

The check at the end reads the files under ``tests/``. It does not see a runner that is
called by another name (a stub, ``functools.partial``), an ``env`` that is passed inside
``**kwargs``, and the programs under ``tests/fixtures/``, which run outside pytest.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.environ_support import child_environ

TESTS = Path(__file__).resolve().parent
#: In two parts, so that the source line that pytest prints does not have it.
VALUE = "s3cr3t-" + "value"

#: The three ways a spawn raises, for an ``env`` that the head of the file builds.
RAISES = """
import os, subprocess, sys
import pytest
from tests.environ_support import child_environ

VALUE = "s3cr3t-" + "value"
SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]


@pytest.fixture
def env():
    return {build}


def test_exit(env):
    subprocess.run([sys.executable, "-c", "raise SystemExit(3)"], env=env, check=True)


def test_missing(env):
    subprocess.run(["/no/such"], env=env)


def test_timeout(env):
    subprocess.run(SLEEP, env=env, timeout=0.2)


def test_timeout_of_a_process(env):
    subprocess.Popen(SLEEP, env=env).wait(timeout=0.2)


def helper(env):
    done = subprocess.run([sys.executable, "-c", "raise SystemExit(3)"], env=env)
    assert done.returncode == 0


def test_in_a_helper(env):
    helper(env)
"""


def _pytest(tmp_path: Path, source: str, *args: str) -> str:
    (tmp_path / "test_raises.py").write_text(source, encoding="utf-8")
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", *args]
    return subprocess.run(
        [*argv, "--rootdir", str(tmp_path), str(tmp_path / "test_raises.py")],
        cwd=tmp_path,
        env=child_environ(os.environ, PYTHONPATH=str(TESTS.parent), COLUMNS="200"),
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout


@pytest.mark.parametrize("style", ["auto", "long"])
def test_a_spawn_that_raises_prints_no_value(tmp_path: Path, style: str) -> None:
    build = 'child_environ({"INVENTED_TOKEN": VALUE})'
    shown = _pytest(tmp_path, RAISES.replace("{build}", build), f"--tb={style}")

    assert "5 failed" in shown
    for error in ("CalledProcessError", "FileNotFoundError", "TimeoutExpired", "AssertionError"):
        assert error in shown
    assert VALUE not in shown
    assert "INVENTED_TOKEN" in shown


def test_a_plain_mapping_does_print_the_value(tmp_path: Path) -> None:
    """Else the test above would pass on a pytest that prints no arguments at all."""
    shown = _pytest(tmp_path, RAISES.replace("{build}", '{"INVENTED_TOKEN": VALUE}'))

    assert "5 failed" in shown and VALUE in shown


def test_an_environment_athenaeum_builds_is_hidden_at_the_spawn() -> None:
    """A plain mapping that reaches ``Popen`` from ``src/``, as with a ``git`` that is not there."""
    spawn = subprocess.Popen  # under a name the check below does not follow
    with pytest.raises(FileNotFoundError) as caught:
        spawn(["/no/such"], env={"INVENTED_TOKEN": VALUE})

    frames = [entry.frame.f_locals for entry in caught.traceback]
    held = [type(names["env"]).__name__ for names in frames if "env" in names]
    assert held and set(held) == {"ChildEnviron"}


def test_a_child_still_gets_its_environment() -> None:
    env = child_environ({"A": "1", "B": "2"}, B="3")
    code = "import os; print(os.environ['A'], os.environ['B'])"
    done = subprocess.run(
        [sys.executable, "-c", code], env=child_environ(env), capture_output=True, text=True
    )

    assert done.stdout.split() == ["1", "3"]


def test_no_base_is_the_environment_of_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVENTED_TOKEN", VALUE)
    env = child_environ(None, B="1")

    inherited = env["INVENTED_TOKEN"] == VALUE
    assert inherited and env["B"] == "1"


def test_what_is_made_from_one_prints_names_too() -> None:
    env = child_environ({"INVENTED_TOKEN": VALUE})
    made = [env, env.copy(), env | {"B": VALUE}, {"B": VALUE} | env, child_environ(env, B=VALUE)]

    assert not [n for n, e in enumerate(made) if VALUE in f"{e} {e!r}"]
    assert repr(made[0]) == "<environment of 1: INVENTED_TOKEN>"


# -- the check -----------------------------------------------------------------------

_RUNNERS = {"run", "Popen", "call", "check_call", "check_output"}
_SPAWNS = {"create_subprocess_exec", "create_subprocess_shell"}
#: Only a file that spells one of these is parsed.
_SPELLS = re.compile(r"\benv\s*=|environ")


def _made_well(node: ast.expr) -> bool:
    called = node.func if isinstance(node, ast.Call) else None
    return isinstance(called, ast.Name) and called.id == "child_environ"


def findings(source: str) -> list[int]:
    """The lines where a child environment, or a copy of this process's, is built otherwise."""
    if not _SPELLS.search(source):
        return []
    nodes = list(ast.walk(ast.parse(source)))
    modules, runners, environs = {"subprocess"}, set(_SPAWNS), {"os.environ"}
    for node in nodes:
        for name in node.names if isinstance(node, (ast.Import, ast.ImportFrom)) else ():
            known = name.asname or name.name
            if isinstance(node, ast.Import):
                modules |= {known} if name.name == "subprocess" else set()
                environs |= {f"{known}.environ"} if name.name == "os" else set()
            elif node.module == "subprocess" and name.name in _RUNNERS:
                runners.add(known)
            elif node.module == "os" and name.name == "environ":
                environs.add(known)

    def is_environ(node: ast.expr | None) -> bool:
        return isinstance(node, (ast.Name, ast.Attribute)) and ast.unparse(node) in environs

    def spawns(func: ast.expr) -> bool:
        if isinstance(func, ast.Name):
            return func.id in runners
        if not isinstance(func, ast.Attribute):
            return False
        owner = func.value
        last = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
        return func.attr in _SPAWNS or (func.attr in _RUNNERS and last in modules)

    def copies(node: ast.AST) -> bool:
        if isinstance(node, ast.Dict):
            return any(k is None and is_environ(v) for k, v in zip(node.keys, node.values))
        if isinstance(node, ast.DictComp):
            source = node.generators[0].iter
            return (
                isinstance(source, ast.Call)
                and isinstance(source.func, ast.Attribute)
                and source.func.attr == "items"
                and is_environ(source.func.value)
            )
        if isinstance(node, ast.BinOp):
            return is_environ(node.left) or is_environ(node.right)
        if not isinstance(node, ast.Call):
            return False
        if isinstance(node.func, ast.Attribute) and node.func.attr == "copy":
            return is_environ(node.func.value) or any(map(is_environ, node.args))
        named = isinstance(node.func, ast.Name) and node.func.id in ("dict", "copy", "deepcopy")
        given = [*node.args, *(k.value for k in node.keywords if k.arg is None)]
        return named and any(map(is_environ, given))

    wrapped = {id(a) for n in nodes if isinstance(n, ast.Call) and _made_well(n) for a in n.args}
    found = {n.lineno for n in nodes if copies(n) and id(n) not in wrapped}
    for node in nodes:
        if isinstance(node, ast.Call) and spawns(node.func):
            for keyword in node.keywords:
                value = keyword.value
                inherits = isinstance(value, ast.Constant) and value.value is None
                if keyword.arg == "env" and not inherits and not _made_well(value):
                    found.add(value.lineno)
    return sorted(found)


ADVICE = """\
When one of these spawns raises, pytest prints the values of its environment, tokens
included (athenaeum#4587). Build it with child_environ of tests/environ_support.py:
    env = child_environ(os.environ, NAME="value")
    subprocess.run(argv, env=child_environ(env))
"""


def test_tests_build_child_environments_in_one_way() -> None:
    bad = [
        f"{path.relative_to(TESTS.parent).as_posix()}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        if TESTS / "fixtures" not in path.parents
        for line in findings(path.read_text(encoding="utf-8"))
    ]
    if bad:
        pytest.fail(ADVICE + "\n".join(bad), pytrace=False)


BAD = {
    "a name": "subprocess.run(argv, env=env)",
    "a literal": 'subprocess.Popen(argv, env={"A": "1"})',
    "a builder": "subprocess.check_output(argv, env=_env())",
    "the environment itself": "subprocess.call(argv, env=os.environ)",
    "under another name": "import subprocess as sp\nsp.check_call(argv, env=env)",
    "imported": "from subprocess import run as go\ngo(argv, env=env)",
    "through a module": "mod.subprocess.run(argv, env=env)",
    "asyncio": "await asyncio.create_subprocess_exec(*argv, env=env)",
    "dict()": "env = dict(os.environ)",
    "dict() with more": 'env = dict(os.environ, A="1")',
    "copy()": "env = os.environ.copy()",
    "copy.copy()": "env = copy.copy(os.environ)",
    "merged": 'env = {**os.environ, "A": "1"}',
    "filtered": "env = {k: v for k, v in os.environ.items() if k}",
    "joined": 'env = os.environ | {"A": "1"}',
    "os under another name": "import os as _os\nenv = dict(_os.environ)",
    "imported environ": "from os import environ\nenv = dict(environ)",
}
GOOD = {
    "the helper": "subprocess.run(argv, env=child_environ(env))",
    "the helper on a literal": 'subprocess.run(argv, env=child_environ({"A": "1"}))',
    "the helper on a merge": 'env = child_environ({**os.environ, "A": "1"})',
    "the helper on a filter": "env = child_environ({k: v for k, v in os.environ.items() if k})",
    "inherited": "subprocess.run(argv, env=None)",
    "no environment": "subprocess.run(argv)",
    "one value": 'path = os.environ["PATH"]',
    "names": "names = [k for k in os.environ]",
    "another function's env": 'schedule.KeySource(kind="k", env={"A": "1"})',
}


@pytest.mark.parametrize("source", list(BAD.values()), ids=list(BAD))
def test_the_check_finds_another_way(source: str) -> None:
    assert findings(textwrap.dedent(source))


@pytest.mark.parametrize("source", list(GOOD.values()), ids=list(GOOD))
def test_the_check_passes_the_one_way(source: str) -> None:
    assert findings(source) == []
