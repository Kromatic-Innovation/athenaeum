# SPDX-License-Identifier: Apache-2.0
"""A pass over many held answers reads each page at most once (athenaeum#4242), and the files
of the queue it does not change not once more for each answer (athenaeum#4534)."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from athenaeum import answers, queue_file
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from tests.test_ingest_answers_pass_4184 import CONFIG, _block, _Counts, _pending, _seed

HELD = 300
PAGES = 2000


def test_300_held_answers_read_each_page_once_and_parse_each_block_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facade_io_counts: Any
) -> None:
    root = tmp_path / "knowledge"
    wiki = _seed(root, pages=PAGES)
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")
    # Superseded targets: each correction stays held and needs the index.
    for n in range(HELD):
        (wiki / f"gone-{n}-page.md").write_text(
            f"---\nuid: gone-{n}\ntype: person\nname: Gone {n}\nsuperseded_by: nobody\n---\nB.\n",
            encoding="utf-8",
        )
    path = _pending(wiki, [_block(n, {"uid": f"gone-{n}"}) for n in range(HELD)])
    for n, pq in enumerate(parse_pending_questions(path)):
        answer = root / "raw" / "answers" / f"20260101T{n:06d}Z-question-{pq.id}.md"
        answer.parent.mkdir(exist_ok=True)
        answer.write_text(
            f"---\ndecision_id: {pq.id}\ndecision_type: question\nverdict: ratify\n"
            "resolved_at: '2026-01-01T00:00:00Z'\n---\n",
            encoding="utf-8",
        )
    others = [name for name in queue_file.QUEUE_FILES if name != path.name]
    for name in others:
        (wiki / name).write_text("# Nothing here\n", encoding="utf-8")
    assert main(["ingest-answers", "--path", str(root)]) == 0  # stamps the held lines
    parsed: list[str] = []
    real = answers._parse_block_text
    monkeypatch.setattr(
        answers,
        "_parse_block_text",
        lambda text, **kw: parsed.append(text) or real(text, **kw),
    )
    queue_reads: Counter[str] = Counter()
    read_from = queue_file.read_from

    def counted(door: Any, name: str, **where: Any) -> str | None:
        queue_reads[name] += 1
        return read_from(door, name, **where)

    monkeypatch.setattr(queue_file, "read_from", counted)
    counts = _Counts(monkeypatch, facade_io_counts)

    assert main(["ingest-answers", "--path", str(root)]) == 0

    # Before the first answer is applied, each file of the queue is read once through the
    # store: an answer changes pages, and could not be archived if one were unreadable.
    assert counts.page_reads <= PAGES + HELD + len(queue_file.QUEUE_FILES)
    assert max(queue_reads[name] for name in others) < 10  # for the pass, not for an answer
    assert len(parsed) == len(set(parsed))
