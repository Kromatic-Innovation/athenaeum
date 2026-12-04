# SPDX-License-Identifier: Apache-2.0
"""athenaeum uses only the ``athenaeum_witness`` public API (issues
athenaeum#3307, athenaeum#3308).

The witness ledger is the separate ``athenaeum-witness`` distribution. Its
``__all__`` is its public API; every other name in its submodules may change
without notice. So the modules that call it may name nothing else: no
submodule import, no private helper, no ``python -m athenaeum_witness.<x>``
command line. Checked two ways, because either alone has a blind spot:

- the TEXT check reads every ``athenaeum_witness.<name>`` in the source,
  docstrings and string literals included (a command line or a cross
  reference to a submodule is a dependency on it too);
- the AST check reads every ``import``/``from ... import`` and every
  attribute read off the imported module, so an aliased import
  (``import athenaeum_witness as w``) cannot slip past the text check.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

athenaeum_witness = pytest.importorskip("athenaeum_witness")

SRC = Path(__file__).resolve().parents[1] / "src"

#: The modules that call the witness package.
WITNESS_CALLERS = (
    "witness_attestation.py",
    "witness_readout.py",
    "witness_anchor.py",
    "trust_graph.py",
    "claude_code_adapter.py",
    "receipt_sealers.py",
)

PUBLIC = frozenset(athenaeum_witness.__all__) | {"__all__"}

_QUALIFIED = re.compile(r"\bathenaeum_witness\.([A-Za-z_][A-Za-z0-9_]*)")


def _source(name: str) -> str:
    return (SRC / "athenaeum" / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", WITNESS_CALLERS)
def test_qualified_names_are_public(name: str) -> None:
    text = _source(name)
    private = sorted(
        {
            f"{lineno}: athenaeum_witness.{match.group(1)}"
            for lineno, line in enumerate(text.splitlines(), start=1)
            for match in _QUALIFIED.finditer(line)
            if match.group(1) not in PUBLIC
        }
    )
    assert not private, f"{name} names athenaeum_witness internals: {private}"


@pytest.mark.parametrize("name", WITNESS_CALLERS)
def test_imports_and_attribute_reads_are_public(name: str) -> None:
    tree = ast.parse(_source(name))
    aliases: set[str] = set()
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "athenaeum_witness":
                    aliases.add(alias.asname or alias.name)
                elif alias.name.startswith("athenaeum_witness."):
                    problems.append(f"{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            if node.module.startswith("athenaeum_witness."):
                problems.append(f"{node.lineno}: from {node.module} import ...")
            elif node.module == "athenaeum_witness":
                for alias in node.names:
                    if alias.name not in PUBLIC:
                        problems.append(
                            f"{node.lineno}: from athenaeum_witness import {alias.name}"
                        )
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in aliases
            and node.attr not in PUBLIC
        ):
            problems.append(f"{node.lineno}: {node.value.id}.{node.attr}")
    assert not problems, f"{name} reaches past athenaeum_witness.__all__: {problems}"


def test_checks_catch_a_private_name() -> None:
    """Positive control: both checks flag a submodule reach."""
    sample = "import athenaeum_witness as w\nw.ledger\n# athenaeum_witness.cli\n"
    assert [m.group(1) for m in _QUALIFIED.finditer(sample)] == ["cli"]
    tree = ast.parse(sample)
    reads = [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
    assert reads == ["ledger"] and "ledger" not in PUBLIC


def test_no_old_package_name_in_src() -> None:
    """The in-tree package is gone (athenaeum#3307): nothing in ``src``
    imports or names it."""
    hits = [
        str(path.relative_to(SRC))
        for path in sorted(SRC.rglob("*.py"))
        if "promptwitness" in path.read_text(encoding="utf-8").lower()
    ]
    assert not hits, f"src still names the removed in-tree package: {hits}"


def test_no_rfc3161_in_src() -> None:
    """RFC 3161 timestamping was removed with the move to the published
    package (athenaeum#3307): no source file names it."""
    hits = [
        str(path.relative_to(SRC))
        for path in sorted(SRC.rglob("*"))
        if path.is_file()
        and path.suffix in {".py", ".md", ".yaml", ".yml", ".txt", ".json"}
        and "rfc3161" in path.read_text(encoding="utf-8", errors="replace").lower()
    ]
    assert not hits, f"src still names rfc3161: {hits}"
