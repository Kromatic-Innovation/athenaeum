# SPDX-License-Identifier: Apache-2.0
"""Two pages, a coordinate question about them, and an answer to it (athenaeum#4359)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from athenaeum.answers import PendingQuestion, parse_pending_questions
from athenaeum.comparator import page_from_path
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.verdict_effects import queue_coordinate_batch
from athenaeum.verdicts import make_pair_key

ID_A, ID_B = "page-a", "page-b"
UID_A, UID_B = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"
PAIR = make_pair_key(ID_A, ID_B)


def conflicting_client(relation: str = "conflicting") -> MagicMock:
    """A model that says how the two pages relate: by default, that they contradict."""
    client = MagicMock()
    text = json.dumps(
        {
            "content_relation": relation,
            "conflicting_passages": ["on Jan 1", "on July 4"] if relation == "conflicting" else [],
            "predicate_a": "launch-jan-1",
            "predicate_b": "launch-july-4",
            "claim_a": "The launch is on Jan 1.",
            "claim_b": "The launch is on July 4.",
            "why_incompatible": "One launch has one date.",
            "both_can_be_true": False,
            "rationale": "test",
        }
    )
    client.messages.create.return_value = MagicMock(content=[MagicMock(text=text)])
    return client


def write_page(path: Path, body: str, **meta: Any) -> None:
    head = {"name": path.stem, "type": "feedback", **meta}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_frontmatter(head) + body, encoding="utf-8")


def meta_of(path: Path) -> dict[str, Any]:
    return dict(parse_frontmatter(path.read_text(encoding="utf-8"))[0])


def edit(path: Path, **fields: Any) -> None:
    """Change frontmatter as a person would; ``None`` removes a field."""
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    for name, value in fields.items():
        if value is None:
            meta.pop(name, None)
        else:
            meta[name] = value
    path.write_text(render_frontmatter(meta) + body, encoding="utf-8")


def two_pages(
    store: Any, a: dict[str, Any] | None = None, b: dict[str, Any] | None = None
) -> tuple[Path, Path]:
    wiki = store.directory("wiki")
    path_a, path_b = wiki / f"{ID_A}.md", wiki / f"{ID_B}.md"
    write_page(path_a, "The launch is on Jan 1.\n", uid=UID_A, **(a or {}))
    write_page(path_b, "The launch is on July 4.\n", uid=UID_B, **(b or {}))
    return path_a, path_b


def questions(store: Any) -> list[PendingQuestion]:
    path = store.directory("wiki") / "_pending_questions.md"
    return list(parse_pending_questions(path)) if path.exists() else []


def open_questions(store: Any) -> list[PendingQuestion]:
    return [q for q in questions(store) if not q.answered]


def ask(store: Any, path_a: Path, path_b: Path) -> str:
    """Queue a coordinate question about the pair; returns its id."""
    before = {q.id for q in questions(store)}
    side = [page_from_path(p) for p in (path_a, path_b)]
    request = {
        "question": "Which part of the project is each about?",
        "dimensions": ["scope"],
        "sides": {k: {"id": p.id, "title": p.id} for k, p in zip(("a", "b"), side, strict=True)},
    }
    member = {"pair_key": make_pair_key(side[0].id, side[1].id), "request": request}
    queue_coordinate_batch([member], store=store, config=None)
    (new,) = [q.id for q in open_questions(store) if q.id not in before]
    return new


def give(store: Any, decision_id: str, dimensions: dict[str, Any], **kwargs: Any) -> Path:
    """Write an answer file for *decision_id* without applying it."""
    verdict = json.dumps({"answers": [{"pair": PAIR, "dimensions": dimensions}]})
    return write_decision_answer(
        store, decision_id=decision_id, decision_type="coordinate", verdict=verdict, **kwargs
    )


def answer(store: Any, lock: Any, dimensions: dict[str, Any], **kwargs: Any) -> str:
    """Ask about the two pages and answer; returns the answer's id."""
    wiki = store.directory("wiki")
    decision_id = ask(store, wiki / f"{ID_A}.md", wiki / f"{ID_B}.md")
    give(store, decision_id, dimensions, **kwargs)
    report = apply_decision_answers(store, lock=lock)
    outcome = next(
        o for o in report.outcomes if o.decision_id == decision_id and o.error_code != "superseded"
    )
    assert outcome.applied, outcome
    return decision_id


def scope(a: str, b: str) -> dict[str, Any]:
    return {"scope": {ID_A: a, ID_B: b}}


def rows(store: Any) -> list[dict[str, Any]]:
    path = store.directory("wiki") / "_resolution_claims.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
