# SPDX-License-Identifier: Apache-2.0
"""No assertion in the suite may hand pytest a whole environment (athenaeum#4559).

pytest explains a failed assertion by printing the values it was built from:
both sides of a comparison, a call's arguments, and the object a method was
looked up on (so ``env.get("X")`` prints all of ``env``). An environment holds
tokens. :data:`ADVICE` says what to write instead.

The check reads the syntax tree of the files under ``tests/``. It follows an
environment within one file: ``os.environ`` and its copies, ``["env"]`` and
``child_env``, the builders of a child environment, and what is assigned,
collected or returned from those.

What it does not see: an environment that arrives through a file, a
subprocess's output, a helper of another module or the ``kwargs`` of a stub
other than a ``subprocess`` one, or a lambda in place of one; one that a mock
recorded (``call_args``), that is kept on an attribute (``self.saved``), or
that is bound by unpacking, ``for`` or ``with``; one value read out of an environment
(``os.environ["NAME"]``), so compare a credential before the assert too; and
anything that is not an assertion. pytest prints a failing function's
arguments, so do not let a helper that can fail take a whole environment.
"""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent

#: Functions of athenaeum (and the usual test helpers) that return an environment.
_BUILDERS = re.compile(r"(child_env|hook_env|git_env|environ|environment)$")
#: Names and string keys that hold an environment wherever they appear.
_ENV_KEYS = {"env", "child_env"}
_ENV_PARAMS = {"env", "child_env", "environ"}
_COPIERS = {"dict", "copy", "deepcopy", "ChainMap", "MappingProxyType"}
_SEQUENCES = {"list", "tuple", "set", "frozenset", "sorted", "reversed"}
_FORMATTERS = {"str", "repr", "format", "dumps", "pformat", "join"}
_Function = (ast.FunctionDef, ast.AsyncFunctionDef)


def _name_of(func: ast.expr) -> str:
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _may_be_a_mapping(annotation: ast.expr | None) -> bool:
    """A parameter called ``env`` is often a test's own object, and says so."""
    return annotation is None or bool(
        re.search(r"dict|Dict|Mapping|environ|Any", ast.unparse(annotation))
    )


def _is_fixture(function: ast.AST) -> bool:
    return any("fixture" in ast.unparse(d) for d in function.decorator_list)


def _stands_in_for_subprocess(node: ast.AST) -> set[str]:
    """The function that ``monkeypatch.setattr`` puts in place of a spawn."""
    if not (isinstance(node, ast.Call) and _name_of(node.func) == "setattr" and node.args):
        return set()
    *target, stub = node.args
    spawn = ".".join(
        str(t.value) if isinstance(t, ast.Constant) else ast.unparse(t) for t in target
    )
    if isinstance(stub, ast.Name) and re.search(r"subprocess\.(run|Popen|check_output)$", spawn):
        return {stub.id}
    return set()


class _Module:
    """One file. Each node is visited once up front: the check has a time limit."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.children: dict[ast.AST, list[ast.AST]] = {}
        nodes: list[ast.AST] = [tree]
        for node in nodes:  # grows while it is read
            self.children[node] = list(ast.iter_child_nodes(node))
            nodes.extend(self.children[node])
        self.scoped: dict[ast.AST, list[ast.AST]] = {}
        self.scopes: dict[tuple[ast.AST, frozenset[str], int], set[str]] = {}
        self.os_names = {"os"}
        self.environ_names: set[str] = set()
        #: Stand-ins for ``subprocess``: their ``**kwargs`` is handed the ``env``.
        self.stubs: set[str] = set()
        for node in nodes:
            if isinstance(node, ast.Import):
                self.os_names |= {a.asname for a in node.names if a.name == "os" and a.asname}
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                self.environ_names |= {
                    a.asname or a.name for a in node.names if a.name in ("environ", "environb")
                }
            elif isinstance(node, ast.Call):
                self.stubs |= _stands_in_for_subprocess(node)
        self.functions = [n for n in nodes if isinstance(n, _Function)]
        self.fixtures = {f.name for f in self.functions if _is_fixture(f)}
        #: The nodes under which something can put an environment in a name, and
        #: the names each calls or takes: a helper's may turn out to be one too.
        self.sourced: set[ast.AST] = set()
        self.uses: dict[ast.AST, set[str]] = {}
        for node in reversed(nodes):  # children before parents
            used: set[str] = set()
            if isinstance(node, ast.Call):
                used.add(_name_of(node.func))
            elif isinstance(node, ast.arg):
                used.add(node.arg)
            sourced = self._is_a_source(node)
            for child in self.children[node]:
                used |= self.uses.get(child, set())
                sourced = sourced or child in self.sourced
            if sourced:
                self.sourced.add(node)
            if used:
                self.uses[node] = used
        #: Functions of this module (fixtures too) whose result is an environment.
        self.returning: set[str] = set()
        results = {
            f: [
                n.value
                for n in self.walk_scope(f)
                if isinstance(n, (ast.Return, ast.Yield)) and n.value is not None
            ]
            for f in self.functions
        }
        while True:
            outer = self.scope(tree, set())
            found = {
                f.name
                for f, values in results.items()
                if values and any(self.holds(v, self.scope(f, outer)) for v in values)
            }
            if found <= self.returning:
                return
            self.returning |= found

    def walk_scope(self, node: ast.AST) -> list[ast.AST]:
        """Every node of one scope, not entering the functions defined in it."""
        if node not in self.scoped:
            found: list[ast.AST] = []
            todo = self.children[node][::-1]
            while todo:
                child = todo.pop()
                if not isinstance(child, _Function):
                    found.append(child)
                    todo.extend(self.children[child][::-1])
            self.scoped[node] = found
        return self.scoped[node]

    def holds(self, node: ast.expr, names: set[str]) -> bool:
        """Whether printing the value of *node* would print environment values."""
        holds = lambda n: self.holds(n, names)  # noqa: E731
        if isinstance(node, ast.Name):
            return node.id in names or node.id in self.environ_names or node.id == "child_env"
        if isinstance(node, ast.Attribute):
            if node.attr in ("environ", "environb"):
                return isinstance(node.value, ast.Name) and node.value.id in self.os_names
            return node.attr in ("child_env", "__dict__") and (
                node.attr == "child_env" or holds(node.value)
            )
        if isinstance(node, ast.Subscript):
            key = node.slice
            return isinstance(key, ast.Constant) and key.value in _ENV_KEYS
        if isinstance(node, ast.Call):
            called = _name_of(node.func)
            args = [*node.args, *(k.value for k in node.keywords)]
            if _BUILDERS.search(called) or called in self.returning:
                # Built on a literal of the test's own, it holds only that.
                return not (args and isinstance(args[0], ast.Dict) and not holds(args[0]))
            if isinstance(node.func, ast.Attribute):
                base = node.func.value
                if called in ("copy", "items", "values", "keys") and holds(base):
                    return True
                if called == "get" and node.args:
                    first = node.args[0]
                    return isinstance(first, ast.Constant) and first.value in _ENV_KEYS
            if called in _COPIERS:
                return any(map(holds, args))
            if called in _SEQUENCES:
                # A list of the NAMES is fine; a list of pairs or values is not.
                return any(
                    isinstance(a, ast.Call) and _name_of(a.func) in ("items", "values") and holds(a)
                    for a in args
                )
            return False
        if isinstance(node, ast.Dict):
            return any(map(holds, node.values))
        if isinstance(node, (ast.DictComp, ast.ListComp, ast.SetComp)):
            kept = [node.value] if isinstance(node, ast.DictComp) else [node.elt]
            used = {n.id for e in kept for n in ast.walk(e) if isinstance(n, ast.Name)}
            for comp in node.generators:
                source = comp.iter
                if isinstance(source, ast.Call) and _name_of(source.func) == "items":
                    target = comp.target
                    pair = target.elts if isinstance(target, ast.Tuple) else []
                    value = pair[-1] if pair else None
                    if holds(source) and isinstance(value, ast.Name) and value.id in used:
                        return True
            return False
        if isinstance(node, ast.BinOp):
            return holds(node.left) or holds(node.right)
        if isinstance(node, ast.BoolOp):
            return any(map(holds, node.values))
        if isinstance(node, ast.IfExp):
            return holds(node.body) or holds(node.orelse)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return any(map(holds, node.elts))
        if isinstance(node, (ast.NamedExpr, ast.Starred, ast.Await)):
            return holds(node.value)
        return False

    def filled_by(self, node: ast.AST, names: set[str]) -> set[str]:
        """The container that *node* puts an environment into, if any."""
        if isinstance(node, ast.Assign) and self.holds(node.value, names):
            targets = [t.value for t in node.targets if isinstance(t, ast.Subscript)]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            args = [*node.args, *(k.value for k in node.keywords)]
            adds = node.func.attr in ("append", "update", "add", "setdefault")
            if not adds or not any(self.holds(a, names) for a in args):
                return set()
            targets = [node.func.value]
        else:
            return set()
        return {t.id for t in targets if isinstance(t, ast.Name)}

    def scope(self, node: ast.AST, outer: set[str]) -> set[str]:
        """The names that hold an environment inside *node*."""
        key = (node, frozenset(outer), len(self.returning))
        if key not in self.scopes:
            self.scopes[key] = self._scope(node, outer)
        return self.scopes[key]

    def _is_a_source(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr in ("environ", "environb", "child_env")
        if isinstance(node, ast.Name):
            return node.id == "child_env" or node.id in self.environ_names
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str) and node.value in _ENV_KEYS
        if isinstance(node, ast.arg):
            return node.arg in _ENV_PARAMS
        if isinstance(node, ast.Call):
            return bool(_BUILDERS.search(_name_of(node.func)))
        return isinstance(node, _Function) and node.name in self.stubs

    def _scope(self, node: ast.AST, outer: set[str]) -> set[str]:
        names = set(outer)
        if not (names or node in self.sourced or self.uses.get(node, set()) & self.returning):
            return names  # most functions: nothing to follow
        if isinstance(node, _Function):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                names.discard(arg.arg)
                if arg.arg in self.returning or (
                    arg.arg in _ENV_PARAMS
                    and arg.arg not in self.fixtures
                    and _may_be_a_mapping(arg.annotation)
                ):
                    names.add(arg.arg)
            if node.name in self.stubs and args.kwarg:
                names.add(args.kwarg.arg)
        # What a stub defined in here puts into a container of this scope.
        stored: set[str] = set()
        for stub in self.children[node]:
            if isinstance(stub, _Function):
                args = stub.args
                own = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
                own |= {
                    n.id
                    for n in self.walk_scope(stub)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                }
                inner = self.scope(stub, names)
                for n in self.walk_scope(stub):
                    stored |= self.filled_by(n, inner) - own
        names |= stored
        while True:
            before = len(names)
            for child in self.walk_scope(node):
                if isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                    value = child.value
                    if value is None or not self.holds(value, names):
                        continue
                    targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                    for target in targets:
                        while isinstance(target, ast.Subscript):
                            target = target.value
                        if isinstance(target, ast.Name):
                            names.add(target.id)
                names |= self.filled_by(child, names)
            if len(names) == before:
                return names

    def printed_by_rewrite(self, node: ast.expr, names: set[str]) -> bool:
        """Whether pytest's explanation of ``assert node`` can print an environment.

        Mirrors what its rewriter takes apart; anything else (a subscript, a
        generator) is shown only as its own result.
        """
        if self.holds(node, names):
            return True
        parts: list[ast.expr] = []
        if isinstance(node, ast.BoolOp):
            parts = node.values
        elif isinstance(node, ast.UnaryOp):
            parts = [node.operand]
        elif isinstance(node, ast.BinOp):
            parts = [node.left, node.right]
        elif isinstance(node, ast.Compare):
            parts = [node.left, *node.comparators]
        elif isinstance(node, ast.Call):
            parts = [node.func, *node.args, *(k.value for k in node.keywords)]
        elif isinstance(node, (ast.Attribute, ast.Starred, ast.NamedExpr)):
            parts = [node.value]
        return any(self.printed_by_rewrite(p, names) for p in parts)

    def printed_by_message(self, node: ast.expr, names: set[str]) -> bool:
        """Whether the text of a failure message can contain an environment."""
        if self.holds(node, names):
            return True
        parts: list[ast.expr] = []
        if isinstance(node, ast.JoinedStr):
            parts = node.values
        elif isinstance(node, ast.FormattedValue):
            parts = [node.value]
        elif isinstance(node, ast.BinOp):
            parts = [node.left, node.right]
        elif isinstance(node, ast.Call) and _name_of(node.func) in _FORMATTERS:
            parts = [*node.args, *(k.value for k in node.keywords)]
        return any(self.printed_by_message(p, names) for p in parts)

    def findings(self) -> list[tuple[int, str]]:
        found: list[tuple[int, str]] = []
        module_names = self.scope(self.tree, set())

        def visit(node: ast.AST, names: set[str]) -> None:
            for child in self.children[node]:
                if isinstance(child, _Function):
                    inner = self.scope(child, names)
                    visit(child, inner)
                    continue
                if isinstance(child, ast.Assert):
                    if self.printed_by_rewrite(child.test, names):
                        found.append((child.lineno, "assert"))
                    elif child.msg is not None and self.printed_by_message(child.msg, names):
                        found.append((child.lineno, "message"))
                elif isinstance(child, ast.Call):
                    called = _name_of(child.func)
                    method = isinstance(child.func, ast.Attribute) and re.match(
                        r"assert(_|[A-Z])", called
                    )
                    if method or called in ("fail", "AssertionError"):
                        args = [*child.args, *(k.value for k in child.keywords)]
                        if any(self.printed_by_message(a, names) for a in args):
                            found.append((child.lineno, called))
                visit(child, names)

        visit(self.tree, module_names)
        return found


#: Only a file that spells one of these is parsed: parsing all of ``tests/``
#: alone would take longer than the check may.
_SPELLS_A_SOURCE = re.compile(
    r"""environ|child_env|hook_env\b|git_env\b|\[["']env["']\]|\.get\(["']env["']"""
    r"""|setattr\([^()]{0,80}subprocess\W+(run|Popen|check_output)\b"""
)


def findings(source: str) -> list[tuple[int, str]]:
    if not _SPELLS_A_SOURCE.search(source):
        return []
    return _Module(ast.parse(source)).findings()


ADVICE = """\
These assertions would print environment values, tokens included, when they fail
(athenaeum#4559). Compute the answer first and assert on a bool or on names:
    present = "NAME" in os.environ;               assert not present
    matches = env.get("NAME") == "value";         assert matches
    changed = changed_names(before, os.environ);  assert changed == []
    names = sorted(env);                          assert names == []
(changed_names is in tests/environ_support.py)
"""


def test_no_assertion_can_print_the_environment():
    bad = [
        f"{path.relative_to(TESTS.parent).as_posix()}:{line} ({what})"
        for path in sorted(TESTS.rglob("*.py"))
        for line, what in findings(path.read_text(encoding="utf-8"))
    ]
    if bad:
        pytest.fail(ADVICE + "\n".join(bad), pytrace=False)


BAD = {
    "membership": 'assert "X" not in os.environ',
    "whole comparison": "before = dict(os.environ)\nassert os.environ == before",
    "copy() compared": "before = os.environ.copy()\nassert before == {}",
    "get on os.environ": 'assert os.environ.get("X") is None',
    "get on a copy": 'env = dict(os.environ)\nassert env.get("X") == "1"',
    "imported environ": 'from os import environ\nassert "X" in environ',
    "os under another name": 'import os as _os\nassert "X" in _os.environ',
    "argument of a call": "assert len(os.environ) == 0",
    "set of the whole": "assert set(os.environ) == set()",
    "keys view": 'assert "X" in os.environ.keys()',
    "pairs": "assert sorted(os.environ.items()) == []",
    "merged": 'env = {**os.environ, "A": "1"}\nassert "A" in env',
    "filtered": "env = {k: v for k, v in os.environ.items() if k}\nassert not env",
    "captured from a call": 'assert "X" not in mock.call_args.kwargs["env"]',
    "child_env": 'child_env = build()\nassert "X" not in child_env',
    "from a builder": 'built = adapter._build_child_env(None)\nassert "X" not in built',
    "collected": "seen = []\nseen.append(dict(os.environ))\nassert seen == []",
    "helper of the module": ("def _made():\n    return dict(os.environ)\n\nassert _made() == {}"),
    "fixture": (
        "@pytest.fixture\ndef made():\n    yield dict(os.environ)\n\n"
        "def test_a(made):\n    assert made == {}"
    ),
    "message": 'assert ok, f"{os.environ}"',
    "message through repr": "assert ok, repr(dict(os.environ))",
    "pytest.fail": "pytest.fail(str(os.environ))",
    "mock": "run.assert_called_once_with(env=os.environ)",
    "stored by a stub": (
        "def test_a():\n"
        "    seen = {}\n"
        "    def fake(cmd, **kwargs):\n"
        "        seen['env'] = kwargs.get('env')\n"
        "    assert seen == {}"
    ),
    "appended by a stub": (
        "def test_a():\n"
        "    inside = []\n"
        "    def run():\n"
        "        inside.append(dict(os.environ))\n"
        "    assert inside"
    ),
    "the kwargs of a subprocess stub": (
        "def test_a(monkeypatch):\n"
        "    calls = []\n"
        "    def fake_run(argv, **kwargs):\n"
        "        calls.append({'argv': argv, **kwargs})\n"
        "    monkeypatch.setattr(mod.subprocess, 'run', fake_run)\n"
        "    assert len(calls) == 2"
    ),
}

GOOD = {
    "a bool": 'present = "X" in os.environ\nassert not present',
    "names that differ": (
        "before = dict(os.environ)\n"
        "changed = sorted(k for k in before.keys() | os.environ.keys()\n"
        "                 if before.get(k) != os.environ.get(k))\n"
        "assert changed == []"
    ),
    "a list of names": "names = sorted(os.environ)\nassert names == []",
    "names from pairs": "names = [k for k, v in os.environ.items() if v]\nassert not names",
    "one value by subscript": 'assert os.environ["X"] == "1"',
    "one value taken first": 'value = os.environ.get("X")\nassert value == "1"',
    "a generator": 'assert not any(k.startswith("X") for k in os.environ)',
    "names in a message": 'assert ok, f"{sorted(os.environ)}"',
    "a mapping of the test's own": 'settings = {"X": "1"}\nassert "X" in settings',
    "built on a literal": 'built = build_child_env({}, d=1)\nassert "X" not in built',
    "setting it": 'os.environ["X"] = "1"\nassert ok',
    "an env that is the test's own object": "def test_a(env: Env):\n    assert env.pages() == []",
    "a fixture called env": (
        "@pytest.fixture\ndef env(tmp_path):\n    return tmp_path\n\n"
        "def test_a(env):\n    assert env.exists()"
    ),
    "a helper named like an assertion": "env = dict(os.environ)\nassert_complete(env)",
}


@pytest.mark.parametrize("source", list(BAD.values()), ids=list(BAD))
def test_the_check_finds_the_bad_form(source):
    assert findings(textwrap.dedent(source))


@pytest.mark.parametrize("source", list(GOOD.values()), ids=list(GOOD))
def test_the_check_passes_the_good_form(source):
    assert findings(source) == []
