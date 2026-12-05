# SPDX-License-Identifier: Apache-2.0
"""A function body copied into three or more modules is a defect (athenaeum#3385).

``scripts/find_duplicate_bodies.py`` hashes every function body under
``src/athenaeum`` (docstring stripped, name and signature ignored). Two copies
are tolerated; a third means the helper should live in one place that every
user imports. ``KNOWN_TRIPLICATES`` lists the groups that predate this test and
sit in work owned elsewhere; each must name why it is exempt, and the test also
fails when an entry stops being a triplicate, so the list only ever shrinks.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "athenaeum"

_spec = importlib.util.spec_from_file_location(
    "find_duplicate_bodies", REPO / "scripts" / "find_duplicate_bodies.py"
)
assert _spec is not None and _spec.loader is not None
finder = importlib.util.module_from_spec(_spec)
sys.modules["find_duplicate_bodies"] = finder
_spec.loader.exec_module(finder)

#: group (frozenset of ``module:function``) -> why it is exempt.
KNOWN_TRIPLICATES: dict[frozenset[str], str] = {
    frozenset(
        {
            "memory_class_backfill.py:counts_by_reason",
            "page_description.py:counts_by_reason",
            "schema_migrate.py:counts_by_reason",
        }
    ): "one copy lives in a *_migrate.py module that another refactor owns",
    frozenset(
        {
            "bounce_divergence.py:_read_probe",
            "corrections.py:_read_text",
            "do_not_email_divergence.py:_read_probe",
        }
    ): "file-access helpers; owned by the storage work",
}


def test_no_function_body_in_three_or_more_modules() -> None:
    found = {
        frozenset(members): digest
        for digest, members in finder.find_duplicates(SRC, min_modules=3).items()
    }
    unexpected = {m: d for m, d in found.items() if m not in KNOWN_TRIPLICATES}
    assert not unexpected, (
        "the same function body now appears in three or more modules; move it "
        "to one shared module and import it:\n"
        + "\n".join(f"  {d}: {sorted(m)}" for m, d in unexpected.items())
    )
    stale = [sorted(m) for m in KNOWN_TRIPLICATES if m not in found]
    assert not stale, (
        f"remove these from KNOWN_TRIPLICATES, they are no longer triplicated: {stale}"
    )


def test_detector_flags_three_identical_bodies_and_ignores_docstrings(tmp_path: Path) -> None:
    body = (
        "    total = 0\n    for n in xs:\n        if n > 1:\n"
        "            total += n * (n - 1)\n    return total\n"
    )
    for i, doc in enumerate(('"""one."""\n', '"""two."""\n', "")):
        (tmp_path / f"m{i}.py").write_text(
            f"def f{i}(xs):\n" + (f"    {doc}" if doc else "") + body
        )
    assert len(finder.find_duplicates(tmp_path, min_modules=3, min_nodes=5)) == 1
    (tmp_path / "m2.py").write_text(
        "def f2(xs):\n    total = 1\n    for n in xs:\n        total += n\n    return total\n"
    )
    assert finder.find_duplicates(tmp_path, min_modules=3, min_nodes=5) == {}


def test_shared_timestamp_helpers_have_one_definition() -> None:
    names = {"_now_iso", "_parse_ts"}
    defs = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef) and node.name in names:
                defs.append(f"{path.name}:{node.name}")
    assert defs == [], f"timestamp helpers must come from athenaeum.clock, found {defs}"
