# SPDX-License-Identifier: Apache-2.0
"""``athenaeum decisions unfold`` takes back all of an "A supersedes B" answer.

The answer retires a page, lifts the contested flag from both and records a ruling. Unfold
used to undo only the first of the three. Invented pages; the queue, the answer files and
the commands are the real thing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.comparator import page_from_path, record_comparison
from athenaeum.decision_answers import write_decision_answer
from athenaeum.storage.runlock import RunLock
from athenaeum.verdict_effects import apply_verdict_effect
from athenaeum.verdicts import lookup_pair
from tests.coordinate_undo_support import PAIR, conflicting_client, open_questions, two_pages

SAME = {
    "subject": "launch",
    "memory_class": "decision",
    "valid_from": "2026-01-01",
    "claimed_scope": "launch",
}


def compare(store: Any, tmp_path: Path, a: Path, b: Path, config: Any = None) -> dict[str, Any]:
    """What a pass over the wiki does with a pair: compare, then act on the verdict."""
    page_a, page_b = page_from_path(a), page_from_path(b)
    with RunLock(tmp_path) as lock:
        result = record_comparison(store, page_a, page_b, client=conflicting_client(), lock=lock)
        if result["ok"] and not result["skipped"]:
            apply_verdict_effect(
                page_a, page_b, result["outcome"], store=store, path_a=a, path_b=b, config=config
            )
    return result


def ingest(tmp_path: Path) -> None:
    assert main(["ingest-answers", "--path", str(tmp_path)]) == 0


def rule(store: Any, tmp_path: Path, verdict: str = "A supersedes B") -> str:
    """Answer the one open question; returns its id."""
    (question,) = open_questions(store)
    write_decision_answer(
        store, decision_id=question.id, decision_type="question", verdict=verdict
    )
    ingest(tmp_path)
    return str(question.id)


def unfold(tmp_path: Path, page: str = "page-b", *extra: str) -> int:
    return main(["decisions", "unfold", page, "--path", str(tmp_path), "--apply", *extra])


def texts(*paths: Path) -> list[str]:
    return [p.read_text("utf-8") for p in paths]


def test_every_page_is_as_it_was_and_the_ruling_does_not_stand(store: Any, tmp_path: Path) -> None:
    a, b = two_pages(store, SAME, SAME)
    compare(store, tmp_path, a, b)
    before = texts(a, b)
    rule(store, tmp_path)
    assert "superseded_by: page-a" in b.read_text("utf-8")
    assert unfold(tmp_path) == 0
    assert texts(a, b) == before
    entry = lookup_pair(store, PAIR)
    assert entry is not None and entry.stale
