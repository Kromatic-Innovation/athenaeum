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
from pathlib import Path
from typing import Any

import pytest

from athenaeum.models import TokenUsage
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
