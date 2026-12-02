# SPDX-License-Identifier: Apache-2.0
"""Frozen signatures (athenaeum#3241): what a wave lane may not change.

``frozen_signatures.txt`` lists every public function or class under
``src/athenaeum`` (outside ``storage/``) whose signature mentions ``Path`` and
which a module or test of a *different* lane imports. A lane migrating the
module that defines one keeps its exact signature until athenaeum#3225: a
``Path`` argument is a token, turned into a store reference with
``storage.ref_for_path``.

Line format: ``module.name(arguments) -> return``, or ``class module.Name(__init__
arguments)`` for a class (its ``__init__``, else its annotated fields). A name
moved by athenaeum#3233 is listed where it now lives.

``test_frozen_signatures_are_unchanged`` fails when a listed signature changes
or its function disappears. A wave lane never answers either failure by
regenerating the file: it is frozen until athenaeum#3225, and the lane scope
check rejects an edit to it (:data:`LANE_GUIDANCE` is the message). Only the
orchestrator regenerates it, from the repository root::

    PYTHONPATH=src:. python -m tests.storage_wave.test_frozen_signatures --write

The lane of a module is ``module_lanes.csv`` (``unclaimed`` when no wave issue
names it); the lane of a test file is ``owners.csv``.
"""

from __future__ import annotations

import ast
import re
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import pytest

from tests.storage_wave.test_storage_boundary import _load_script, modules

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FROZEN = HERE / "frozen_signatures.txt"
UNCLAIMED = "unclaimed"

_PATH = re.compile(r"\bPath\b")

#: What a wave lane does when a frozen-signature test fails. Shared by
#: ``scripts/storage_wave_check.py`` (its scope failure for this file says the same).
LANE_GUIDANCE = (
    "do not regenerate frozen_signatures.txt: it is frozen until athenaeum#3225 and a lane "
    "may not edit it. Keep the signature as it was (add new arguments to a private helper "
    "instead) and remove the new cross-lane import that made the function qualify."
)
_HEADER = """\
# Frozen signatures (athenaeum#3241): public functions and classes with a `Path`
# in their signature that a module or test of another lane imports. A lane keeps
# each of these exactly as written until athenaeum#3225. Format:
#   module.name(arguments) -> return        class module.Name(__init__ arguments)
# Regenerate: PYTHONPATH=src:. python -m tests.storage_wave.test_frozen_signatures --write
"""


def _function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    text = f"({ast.unparse(node.args)})"
    if node.returns is not None:
        text += f" -> {ast.unparse(node.returns)}"
    return text


def _class_signature(node: ast.ClassDef) -> str:
    for item in node.body:
        if isinstance(item, ast.FunctionDef) and item.name == "__init__":
            args = item.args
            if args.args and args.args[0].arg in ("self", "cls"):
                args = ast.arguments(
                    posonlyargs=args.posonlyargs,
                    args=args.args[1:],
                    vararg=args.vararg,
                    kwonlyargs=args.kwonlyargs,
                    kw_defaults=args.kw_defaults,
                    kwarg=args.kwarg,
                    defaults=args.defaults,
                )
            return f"({ast.unparse(args)})"
    fields = [
        ast.unparse(item).strip()
        for item in node.body
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
    ]
    return f"({', '.join(fields)})"


@lru_cache(maxsize=1)
def signature_index() -> dict[str, str]:
    """``module.name -> signature line`` for every public top-level function/class."""
    index: dict[str, str] = {}
    for module, path in modules().items():
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("_"):
                    index[f"{module}.{node.name}"] = (
                        f"{module}.{node.name}{_function_signature(node)}"
                    )
            elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                index[f"{module}.{node.name}"] = (
                    f"class {module}.{node.name}{_class_signature(node)}"
                )
    return index


def _path_bearing() -> dict[str, str]:
    return {key: line for key, line in signature_index().items() if _PATH.search(line)}


def _reexports() -> dict[str, dict[str, str]]:
    """``module -> {local name: 'source_module.original_name'}`` for athenaeum from-imports."""
    result: dict[str, dict[str, str]] = {}
    for module, path in modules().items():
        package = (
            f"athenaeum.{module}"
            if path.name == "__init__.py" and path.parent.name != "athenaeum"
            else "athenaeum"
        )
        found: dict[str, str] = {}
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ImportFrom):
                base = _absolute(node, package)
                if base.startswith("athenaeum."):
                    for alias in node.names:
                        found[alias.asname or alias.name] = f"{base[10:]}.{alias.name}"
        result[module] = found
    return result


def _absolute(node: ast.ImportFrom, package: str) -> str:
    if node.level == 0:
        return node.module or ""
    parts = package.split(".")
    base = parts[: len(parts) - (node.level - 1)]
    return ".".join([*base, *([node.module] if node.module else [])])


def _imports_of(tree: ast.AST, package: str, known: set[str]) -> set[str]:
    """``module.name`` references a parsed file makes to athenaeum modules."""
    refs: set[str] = set()
    module_aliases: dict[str, str] = {}  # local name -> athenaeum module
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = _absolute(node, package)
            parts = base.split(".")
            if parts[0] != "athenaeum":
                continue
            for alias in node.names:
                if len(parts) == 1 and alias.name in known:
                    module_aliases[alias.asname or alias.name] = alias.name
                elif len(parts) >= 2:
                    refs.add(f"{'.'.join(parts[1:])}.{alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "athenaeum" and len(parts) > 1 and alias.asname:
                    module_aliases[alias.asname] = parts[1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            base = node.value
            if isinstance(base, ast.Name) and base.id in module_aliases:
                refs.add(f"{module_aliases[base.id]}.{node.attr}")
            elif (
                isinstance(base, ast.Attribute)
                and isinstance(base.value, ast.Name)
                and base.value.id == "athenaeum"
                and base.attr in known
            ):
                refs.add(f"{base.attr}.{node.attr}")
    return refs


def _resolve(ref: str, defined: set[str], reexports: dict[str, dict[str, str]]) -> str | None:
    """Follow re-exports until *ref* names a definition in *defined*."""
    for _ in range(8):
        if ref in defined:
            return ref
        module, _, name = ref.rpartition(".")
        target = reexports.get(module, {}).get(name)
        if target is None:
            return None
        ref = target
    return None


def frozen_lines() -> list[str]:
    """The lines ``frozen_signatures.txt`` should hold, from the code now."""
    owners = _load_script("storage_wave_owners")
    module_lane = owners.read_module_lanes()
    test_lane = owners.read_owners()
    known = set(modules())
    index = signature_index()
    bearing = _path_bearing()
    reexports = _reexports()
    importers: dict[str, set[str]] = defaultdict(set)

    def record(importer_lane: str, tree: ast.AST, package: str) -> None:
        for ref in _imports_of(tree, package, known):
            target = _resolve(ref, set(bearing), reexports)
            if target is not None:
                importers[target].add(importer_lane)

    for module, path in modules().items():
        package = (
            f"athenaeum.{module}"
            if path.name == "__init__.py" and path.parent.name != "athenaeum"
            else "athenaeum"
        )
        record(
            module_lane.get(module, UNCLAIMED), ast.parse(path.read_text(encoding="utf-8")), package
        )
    for test_file, lane in test_lane.items():
        record(lane, ast.parse((REPO / test_file).read_text(encoding="utf-8")), "athenaeum")

    lines = []
    for key in sorted(bearing):
        defining_lane = module_lane.get(key.rpartition(".")[0], UNCLAIMED)
        if importers.get(key, set()) - {defining_lane}:
            lines.append(index[key])
    return lines


def read_frozen(path: Path = FROZEN) -> list[str]:
    return [
        line.rstrip("\n")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _key(line: str) -> str:
    return line.removeprefix("class ").split("(", 1)[0]


def changed(frozen: list[str], index: dict[str, str]) -> list[str]:
    """One message per frozen line whose function is gone or whose signature differs."""
    problems = []
    for line in frozen:
        now = index.get(_key(line))
        if now is None:
            problems.append(f"removed or moved: {line}")
        elif now != line:
            problems.append(f"changed:\n    was {line}\n    now {now}")
    return problems


def test_frozen_signatures_are_unchanged() -> None:
    problems = changed(read_frozen(), signature_index())
    assert not problems, f"a frozen signature changed: {LANE_GUIDANCE}\n" + "\n".join(problems)


def test_the_check_notices_a_changed_or_missing_signature() -> None:
    """Control: the comparison must be able to fail."""
    index = {"m.f": "m.f(p: Path) -> None"}
    assert changed(["m.f(p: Path) -> None"], index) == []
    assert len(changed(["m.f(p: Path, q: int) -> None"], index)) == 1
    assert len(changed(["m.g(p: Path) -> None"], index)) == 1
    assert changed(["class m.C(p: Path)"], {"m.C": "class m.C(p: Path)"}) == []


def test_a_changed_frozen_signature_tells_a_lane_not_to_regenerate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """athenaeum#3602: the failure names the way out, not ``--write``."""
    key = next(iter(signature_index()))
    monkeypatch.setattr(sys.modules[__name__], "read_frozen", lambda: [f"{key}(extra: Path) -> X"])
    with pytest.raises(AssertionError) as caught:
        test_frozen_signatures_are_unchanged()
    message = str(caught.value)
    assert "do not regenerate" in message and "athenaeum#3225" in message
    assert "private helper" in message and "cross-lane import" in message
    assert "--write" not in message


def test_the_lane_scope_check_gives_the_same_guidance_for_the_frozen_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _load_script("storage_wave_check")
    monkeypatch.setattr(check, "changed_files", lambda: [check.FROZEN_FILE])
    lane = next(iter(sorted(check.known_lanes(check.owners.read_module_lanes(), {}))))
    assert check.main([lane]) == 1
    err = capsys.readouterr().err
    assert f"outside lane {lane}: {check.FROZEN_FILE}" in err
    assert "do not regenerate" in err and "private helper" in err


def test_every_frozen_line_is_well_formed_sorted_and_unique() -> None:
    lines = read_frozen()
    assert lines, "frozen_signatures.txt is empty"
    keys = [_key(line) for line in lines]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    assert all(_PATH.search(line) for line in lines)


def test_the_file_matches_a_fresh_generation() -> None:
    """Every function that qualifies today is frozen: regenerate when this fails."""
    missing = sorted(set(frozen_lines()) - set(read_frozen()))
    assert not missing, (
        "functions with a Path in their signature are now imported by another lane: "
        f"{LANE_GUIDANCE}\n" + "\n".join(missing[:20])
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        FROZEN.write_text(_HEADER + "\n".join(frozen_lines()) + "\n", encoding="utf-8")
        print(f"wrote {len(frozen_lines())} signatures to {FROZEN.relative_to(REPO)}")
    else:
        print("usage: python -m tests.storage_wave.test_frozen_signatures --write", file=sys.stderr)
        sys.exit(2)
