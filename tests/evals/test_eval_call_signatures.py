# SPDX-License-Identifier: Apache-2.0
"""Offline checks that the live-API eval tests still call athenaeum correctly.

Unmarked, so it runs in the default suite with no credential. The ``-m eval``
tests are deselected there, so a removed or renamed parameter only showed up in
a paid dispatch (athenaeum#3919 removed ``tier3_merge(wiki_root=)``).

Two checks: the merge eval's own call runs against a fake client, and every
keyword an eval module passes to an athenaeum callable is one its signature
still accepts. The second sees names only (``store.x()``-style method calls and
a wrongly typed positional argument are invisible to it).
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum.models import TokenUsage
from athenaeum.storage import StorageFacade
from tests.conftest import FakeLLMClient
from tests.evals.test_merge_eval import _load_cases, run_merge_case
from tests.evals.type_guidance_eval import BENIGN_GUIDANCE

_EVALS = Path(__file__).parent
_APPENDED = "An offline fake appended this sentence."


@pytest.mark.parametrize("case", _load_cases(), ids=lambda c: c["id"])
def test_merge_eval_call_runs_offline(case: dict[str, Any], tmp_path: Path) -> None:
    reply = {
        "ops": [{"op": "append_section", "text": _APPENDED}],
        "adds_new_claim": True,
        "new_claims": [_APPENDED],
    }
    client = FakeLLMClient(text=json.dumps(reply))

    body, escalation = run_merge_case(case, client, tmp_path, usage=TokenUsage())

    assert escalation is None
    assert _APPENDED in (body or "")
    assert len(client.calls) == 1
    # The guidance arguments all default to None, so a call that lost its store
    # would still "run": pin that the fragment reaches the prompt exactly when
    # the case asks for it.
    prompt = client.calls[0]["messages"][0]["content"]
    fragment = BENIGN_GUIDANCE.splitlines()[0]
    assert (fragment in prompt) is (case.get("type_guidance") == "on")


def _is_eval_marked(module: Any) -> bool:
    marks = getattr(module, "pytestmark", [])
    holders = [marks if isinstance(marks, list) else [marks]]
    holders += [
        getattr(obj, "pytestmark", [])
        for name, obj in vars(module).items()
        if name.startswith("test_")
    ]
    return any(mark.name == "eval" for group in holders for mark in group)


def _eval_modules_and_helpers() -> dict[str, ast.Module]:
    """Every eval-marked module, plus the ``tests.evals`` helpers it imports."""
    pending = [
        name
        for path in sorted(_EVALS.glob("test_*.py"))
        if _is_eval_marked(importlib.import_module(name := f"tests.evals.{path.stem}"))
    ]
    trees: dict[str, ast.Module] = {}
    while pending:
        name = pending.pop()
        path = _EVALS / f"{name.removeprefix('tests.evals.')}.py"
        if name in trees or not path.is_file():
            continue
        trees[name] = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(trees[name]):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if node.module == "tests.evals":
                pending += [f"tests.evals.{alias.name}" for alias in node.names]
            elif node.module.startswith("tests.evals."):
                pending.append(node.module)
    return trees


def _namespace(name: str, tree: ast.Module) -> dict[str, Any]:
    """Module globals plus the function-local imports."""
    namespace = dict(vars(importlib.import_module(name)))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            source = importlib.import_module(node.module)
            for alias in node.names:
                value = getattr(source, alias.name, None)
                if value is None:
                    value = importlib.import_module(f"{node.module}.{alias.name}")
                namespace[alias.asname or alias.name] = value
    return namespace


def _resolve(node: ast.expr, namespace: dict[str, Any]) -> Any:
    if isinstance(node, ast.Name):
        return namespace.get(node.id)
    if isinstance(node, ast.Attribute):
        return getattr(_resolve(node.value, namespace), node.attr, None)
    return None


def _dict_keys(node: ast.expr | None) -> list[str] | None:
    """Keys of a ``{...}`` or ``dict(...)`` literal, else ``None``."""
    if isinstance(node, ast.Dict):
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
        return keys if len(keys) == len(node.keys) else None
    if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "dict":
        keys = [k.arg for k in node.keywords if k.arg]
        return keys if not node.args and len(keys) == len(node.keywords) else None
    return None


def _splat_keys(splat: ast.expr, tree: ast.Module) -> list[str] | None:
    """Keywords a ``**splat`` can carry: the union of the literals assigned to it."""
    if not isinstance(splat, ast.Name):
        return _dict_keys(splat)
    found: list[str] | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == splat.id for t in targets):
            keys = _dict_keys(node.value)
            if keys is not None:
                found = (found or []) + keys
    return found


def _signature_problems(
    name: str, tree: ast.Module, namespace: dict[str, Any]
) -> tuple[int, list[str]]:
    checked = 0
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _resolve(node.func, namespace)
        if not callable(target):
            continue
        if not str(getattr(target, "__module__", "")).startswith("athenaeum"):
            continue
        where = f"{name}:{node.lineno} {ast.unparse(node.func)}"
        keywords = [k.arg for k in node.keywords if k.arg]
        partial = any(isinstance(a, ast.Starred) for a in node.args)
        for keyword in node.keywords:
            if keyword.arg is None:
                keys = _splat_keys(keyword.value, tree)
                if keys is None:
                    problems.append(
                        f"{where}: cannot read **{ast.unparse(keyword.value)}"
                    )
                keywords += keys or []
                partial = True
        positional = [None for a in node.args if not isinstance(a, ast.Starred)]
        signature = inspect.signature(target)
        bind = signature.bind_partial if partial else signature.bind
        try:
            bind(*positional, **dict.fromkeys(keywords))
        except TypeError as exc:
            problems.append(f"{where}: {exc}")
        checked += 1
    return checked, problems


def test_eval_modules_pass_only_accepted_arguments() -> None:
    trees = _eval_modules_and_helpers()
    checked = 0
    problems: list[str] = []
    for name, tree in sorted(trees.items()):
        count, found = _signature_problems(name, tree, _namespace(name, tree))
        checked += count
        problems += found
    assert "tests.evals.test_merge_eval" in trees
    assert checked, "no athenaeum call sites found: the walk is broken"
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    "call",
    [
        "tier3_merge(a, b, c, d, wiki_root=1)",
        "extra = {}\nextra = {'wiki_root': 1}\ntier3_merge(a, b, c, d, **extra)",
    ],
)
def test_signature_check_catches_a_removed_keyword(call: str) -> None:
    from athenaeum.tiers import tier3_merge

    _, problems = _signature_problems(
        "sample", ast.parse(call), {"tier3_merge": tier3_merge}
    )

    assert any("wiki_root" in problem for problem in problems)


# athenaeum#4201: a store parameter takes a store, never a directory path.

_STORE_ANNOTATION = re.compile(r"StoreArg|StorageFacade")

#: Calls whose result is a store.
_STORE_OPENERS = frozenset(
    {
        "facade_for",
        "open_facade",
        "open_test_store",
        "root_store",
        "scratch_store",
        "wiki_store",
        # Eval-local helpers that yield an opened store.
        "_guidance_store",
        "_store_over",
        "store_at",
    }
)

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)

#: Names that are a store when they arrive as a function argument (pytest fixtures).
_STORE_FIXTURES = frozenset({"store", "knowledge_store"})


def _is_opener(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "store":
        # ``open_test_store.for_directory(wiki).store``
        inner = node.value
        return isinstance(inner, ast.Call) and "open_test_store" in ast.unparse(inner.func)
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    return name in _STORE_OPENERS


#: Stands for a binding whose annotation says it is a store.
_A_STORE = ast.Constant(value=None)


def _annotated_store(annotation: ast.expr | None) -> bool:
    return annotation is not None and "StorageFacade" in ast.unparse(annotation)


def _bound_values(tree: ast.AST, name: str) -> list[ast.expr | None]:
    """Every expression *name* is bound to; ``None`` for a binding that cannot be read."""
    found: list[ast.expr | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            pairs = [(node.target, node.value)]
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            pairs = [(node.optional_vars, node.context_expr)]
        elif isinstance(node, (ast.For, ast.comprehension)):
            pairs = [(node.target, None)]
        elif isinstance(node, ast.arg) and node.arg == name:
            if _annotated_store(node.annotation):
                found.append(_A_STORE)
            elif name not in _STORE_FIXTURES:
                found.append(None)
            continue
        else:
            continue
        if isinstance(node, ast.AnnAssign) and _annotated_store(node.annotation):
            pairs = [(node.target, _A_STORE)]
        for target, value in pairs:
            names = [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]
            if name in names:
                found.append(value if isinstance(target, ast.Name) else None)
    return found


def _is_store(
    node: ast.expr, scope: ast.AST, tree: ast.Module, seen: frozenset[str] = frozenset()
) -> bool:
    if isinstance(node, ast.Constant) and node.value is None:
        return True
    if not isinstance(node, ast.Name):
        return _is_opener(node)
    values = _bound_values(scope, node.id)
    if not values and scope is not tree:
        top_level = [s for s in tree.body if not isinstance(s, (*_FUNCTIONS, ast.ClassDef))]
        values = _bound_values(ast.Module(body=top_level, type_ignores=[]), node.id)
    if not values:
        return node.id in _STORE_FIXTURES
    if node.id in seen:
        return False
    # A plain alias (``t = s``) is followed to what it was bound to.
    return all(
        value is not None and _is_store(value, scope, tree, seen | {node.id})
        for value in values
    )


def _athenaeum_imports(tree: ast.Module) -> dict[str, Any]:
    """The athenaeum names a module imports, at any depth, without importing it."""
    namespace: dict[str, Any] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and not node.level:
            if str(node.module).split(".")[0] != "athenaeum":
                continue
            source = importlib.import_module(str(node.module))
            for alias in node.names:
                value = getattr(source, alias.name, None)
                if value is None:
                    value = importlib.import_module(f"{node.module}.{alias.name}")
                namespace[alias.asname or alias.name] = value
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "athenaeum":
                    module = importlib.import_module(alias.name)
                    top = alias.name.split(".")[0]
                    namespace[alias.asname or top] = (
                        module if alias.asname else importlib.import_module(top)
                    )
    return namespace


def _store_problems(
    name: str, tree: ast.Module, namespace: dict[str, Any]
) -> tuple[int, list[str]]:
    checked = 0
    problems: list[str] = []
    # The innermost function around each node: ``ast.walk`` reaches outer ones first.
    scopes: dict[int, ast.AST] = {}
    for function in ast.walk(tree):
        if isinstance(function, _FUNCTIONS):
            scopes.update((id(node), function) for node in ast.walk(function))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _resolve(node.func, namespace)
        if not callable(target):
            continue
        if not str(getattr(target, "__module__", "")).startswith("athenaeum"):
            continue
        parameters = inspect.signature(target).parameters.values()
        for index, parameter in enumerate(parameters):
            if not _STORE_ANNOTATION.search(str(parameter.annotation)):
                continue
            given = [k.value for k in node.keywords if k.arg == parameter.name]
            positional = parameter.kind in (
                parameter.POSITIONAL_ONLY,
                parameter.POSITIONAL_OR_KEYWORD,
            )
            before = node.args[: index + 1]
            if (
                positional
                and len(before) == index + 1
                and not any(isinstance(a, ast.Starred) for a in before)
            ):
                given.append(node.args[index])
            for value in given:
                checked += 1
                if not _is_store(value, scopes.get(id(node), tree), tree):
                    problems.append(
                        f"{name}:{node.lineno} {ast.unparse(node.func)}: "
                        f"{parameter.name}={ast.unparse(value)} is not an opened store"
                    )
    return checked, problems


def test_eval_tests_pass_a_store_where_one_is_expected() -> None:
    checked = 0
    problems: list[str] = []
    for path in sorted(_EVALS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        count, found = _store_problems(path.stem, tree, _athenaeum_imports(tree))
        checked += count
        problems += found
    assert checked, "no store arguments found: the walk is broken"
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("process_one(raw, index, wiki, client)", True),
        ("process_one(raw, index, store=tmp_path / 'wiki')", True),
        ("s = wiki_store(wiki)\ns = wiki\nprocess_one(raw, index, s, client)", True),
        ("def f(wiki_root):\n    process_one(raw, index, wiki_root)", True),
        ("process_one(raw, index, wiki_store(wiki), client)", False),
        ("s = open_test_store(root)\nprocess_one(raw, index, store=s)", False),
        ("def f(store):\n    process_one(raw, index, store)", False),
        ("s = wiki_store(w)\nt = s\nprocess_one(raw, index, t)", False),
        ("def f(kb: StorageFacade):\n    process_one(raw, index, kb)", False),
        ("kb: StorageFacade = make()\nprocess_one(raw, index, kb)", False),
        ("s = wiki\nt = s\nprocess_one(raw, index, t)", True),
        ("s = t\nt = s\nprocess_one(raw, index, t)", True),
        (
            "def g():\n    s = {}\n"
            "def f():\n    s = wiki_store(w)\n    process_one(raw, index, s)",
            False,
        ),
    ],
)
def test_store_check_tells_a_path_from_a_store(source: str, flagged: bool) -> None:
    from athenaeum.librarian import process_one

    checked, problems = _store_problems(
        "sample", ast.parse(source), {"process_one": process_one}
    )

    assert checked == 1
    assert bool(problems) is flagged


@pytest.mark.parametrize("layer", ["attachment", "person_hint"])
def test_intake_eval_runs_offline_with_an_opened_store(
    layer: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content_reader: Any,
) -> None:
    """The live case's own body, against a fake client (athenaeum#4201)."""
    module = importlib.import_module(f"tests.evals.test_{layer}_eval")
    real = module.process_one
    stores: list[Any] = []

    def process_one(raw: Any, index: Any, store: Any, *args: Any, **kwargs: Any) -> Any:
        stores.append(store)
        return real(raw, index, store, *args, **kwargs)

    monkeypatch.setattr(module, "process_one", process_one)
    monkeypatch.setattr(module, "build_live_client", lambda: FakeLLMClient(text="[]"))
    monkeypatch.delenv("ATHENAEUM_PERSON_HINT_OFFLINE_BASELINE", raising=False)
    cases = module._load_cases() if layer == "attachment" else module.load_cases()

    case_test = getattr(module, f"test_{layer}_case")
    case_test(cases[0], tmp_path, False, MagicMock(), None, content_reader)

    assert [type(s) for s in stores] == [StorageFacade]
