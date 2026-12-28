# SPDX-License-Identifier: Apache-2.0
"""Bind ``docs/design/privacy-seam-inventory.md`` to the source by membership (athenaeum#3526).

The inventory names every function outside the storage package that detects,
redacts, scrubs or routes a private value. This test checks the direction the
issue's acceptance criterion asks for: each symbol the document cites as
``src/athenaeum/<path>.py:<symbol>`` exists in that file, as a top-level
function, class or module-level name. A rename or deletion that leaves the
inventory stale fails here.

It deliberately does NOT require every privacy call site in ``src/`` to be
cited. Parallel storage-wave lanes add and move call sites, and a reverse
tripwire would go red on their PRs; the step 3 source scan
(``tests/test_no_caller_side_routing.py``) is where new writers are caught.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "athenaeum"
DOC = REPO_ROOT / "docs" / "design" / "privacy-seam-inventory.md"

#: The number of distinct citations in the inventory when it was written. A drop
#: below it means rows were lost; adding rows does not need this raised. Lowered from
#: 185 when athenaeum#3523 removed the legacy screen: its nine symbols no longer exist,
#: so their rows record them by name and cite the two storage entry points instead.
CITATION_FLOOR = 178

_CITATION = re.compile(r"src/athenaeum/([\w/]+)\.py:(\w+)")

#: Symbols the issue body names; the inventory must cite each one.
ISSUE_NAMED = frozenset(
    {
        ("pending_merges_pii", "scrub_pending_merges"),
        ("pii_attribution", "scrub_compiled_contact_tokens"),
        ("tiers", "_scrub_prose_compile_body"),
        ("_cmd_storage", "_scrub_merge_sidecar"),
        ("storage_migrate", "INLINE_REDACTION_MARKER"),
        ("erasure", "classify_inference_taint"),
        ("merge", "_route_merged_entry_write"),
        ("answer_ingest", "ingest_answers"),
        ("decay_sweep", "_apply_off_corpus_routing"),
        ("pii", "contacts_surface_root"),
    }
)


def cited_symbols(doc_text: str) -> set[tuple[str, str]]:
    """``(module path, symbol)`` pairs cited as ``src/athenaeum/<path>.py:<symbol>``."""
    return {(m.group(1), m.group(2)) for m in _CITATION.finditer(doc_text)}


def top_level_names(path: Path) -> set[str]:
    """Top-level ``def``/``async def``/``class`` names and module-level assignment targets."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def missing_citations(src_root: Path, doc_text: str) -> list[tuple[str, str]]:
    """Cited symbols whose file or name does not exist under *src_root*."""
    cache: dict[str, set[str] | None] = {}
    missing = []
    for module, symbol in sorted(cited_symbols(doc_text)):
        if module not in cache:
            path = src_root / f"{module}.py"
            cache[module] = top_level_names(path) if path.is_file() else None
        names = cache[module]
        if names is None or symbol not in names:
            missing.append((module, symbol))
    return missing


def test_every_cited_symbol_exists() -> None:
    missing = missing_citations(SRC, DOC.read_text(encoding="utf-8"))
    assert not missing, (
        "docs/design/privacy-seam-inventory.md cites symbols that do not exist; "
        f"update the inventory: {missing}"
    )


def test_the_doc_cites_a_real_inventory() -> None:
    """Guard against the regex silently matching nothing."""
    assert len(cited_symbols(DOC.read_text(encoding="utf-8"))) >= CITATION_FLOOR


def test_the_symbols_the_issue_names_are_inventoried() -> None:
    cited = cited_symbols(DOC.read_text(encoding="utf-8"))
    assert ISSUE_NAMED <= cited, sorted(ISSUE_NAMED - cited)


def test_each_of_the_four_groups_has_a_section() -> None:
    text = DOC.read_text(encoding="utf-8")
    for heading in (
        "Group A: marker vocabulary",
        "Group B: scrubbers",
        "Group C: caller-side routing",
        "Group D: contact fields",
    ):
        assert re.search(rf"^## \d+\. {re.escape(heading)}$", text, re.M), heading


def test_counter_example_a_stale_citation_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "athenaeum"
    (root / "sub").mkdir(parents=True)
    (root / "m.py").write_text(
        "MARKER = 'x'\n\n"
        "def present():\n    def nested():\n        pass\n\n"
        "class K:\n    def meth(self):\n        pass\n",
        encoding="utf-8",
    )
    (root / "sub" / "n.py").write_text("LIMIT: int = 3\n", encoding="utf-8")
    doc = (
        "`src/athenaeum/m.py:present` `src/athenaeum/m.py:MARKER` `src/athenaeum/m.py:K` "
        "`src/athenaeum/sub/n.py:LIMIT` `src/athenaeum/m.py:gone` "
        "`src/athenaeum/m.py:nested` `src/athenaeum/m.py:meth` `src/athenaeum/absent.py:f`"
    )
    assert missing_citations(root, doc) == [
        ("absent", "f"),
        ("m", "gone"),
        ("m", "meth"),
        ("m", "nested"),
    ]
