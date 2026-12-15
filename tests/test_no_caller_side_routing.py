# SPDX-License-Identifier: Apache-2.0
"""No writer outside the storage package chooses an off-corpus location (athenaeum#3526).

Erasure-class content goes where the storage seam
(:mod:`athenaeum.storage.off_corpus_route`) sends it, or the write is refused. A writer
that built the off-corpus store itself, or appended to the off-corpus verdict shard
itself, would be a second routing decision that could disagree with the seam.

The scan is by call: a name is flagged where it is *called*, not where it appears in a
docstring. Reading the off-corpus root (``off_corpus_root``, the index and query
functions in :mod:`athenaeum.off_corpus`) is the read side and is not scanned.
Contact-surface writes belong to athenaeum#3526 step 4 and are not scanned here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "athenaeum"

#: Calls that pick the off-corpus location for a write: building the store (or its
#: adapter) a caller then puts to, and appending a verdict to the shard by hand.
_CHOOSERS = frozenset(
    {
        "off_corpus_store",
        "off_corpus_store_for",
        "off_corpus_adapter",
        "off_corpus_adapter_for",
        "off_corpus_root_for",
        "append_verdict_off_corpus",
    }
)

#: Where those names are defined or delegated: the storage package and the domain module
#: whose public wrappers (kept for compatibility) delegate to it.
_EXEMPT = ("storage/", "off_corpus.py")


def _called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _choosers_in(source: str) -> list[str]:
    return [
        name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and (name := _called_name(node)) in _CHOOSERS
    ]


def test_no_writer_outside_storage_chooses_an_off_corpus_location() -> None:
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith(_EXEMPT[0]) or rel == _EXEMPT[1]:
            continue
        for name in _choosers_in(path.read_text(encoding="utf-8")):
            offenders.append(f"{rel}: calls {name}")
    assert offenders == [], (
        "these call sites choose an off-corpus location themselves; route the write through "
        "athenaeum.storage.route_erasure_class_write / append_erasure_class_ledger / "
        f"append_erasure_class_verdict instead: {offenders}"
    )


@pytest.mark.parametrize(
    "planted",
    [
        "store = off_corpus_store(config, root)",
        "from athenaeum import off_corpus\noff_corpus.append_verdict_off_corpus(c, r, d, at=a)",
        "adapter = off_corpus.off_corpus_adapter(config)",
        "storage.off_corpus_store_for(config, root).put(key, data)",
    ],
)
def test_the_scan_catches_a_writer_that_chooses_the_location(planted: str) -> None:
    assert _choosers_in(planted) != []


def test_the_scan_ignores_the_read_side_and_prose() -> None:
    clean = (
        '"""Mentions off_corpus_store in prose."""\n'
        "root = off_corpus_root(config, kroot)\n"
        "hits = query_off_corpus(config, store, cache, q, backend_name='b', top_k=3)\n"
    )
    assert _choosers_in(clean) == []
