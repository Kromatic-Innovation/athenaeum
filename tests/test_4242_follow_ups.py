# SPDX-License-Identifier: Apache-2.0
"""A question asked again says why, and doubtful records keep it held (athenaeum#4242)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum.answers import list_unanswered, parse_pending_questions
from athenaeum.cli import main
from athenaeum.queue_text import mark_question_items
from tests.test_4242_answers_get_applied import _later, _root
from tests.test_4242_gone_needs_proof import _closed_fold, _fold_block, _page
from tests.test_comparator_question_answers import (  # noqa: F401
    _answer,
    _direction,
    _ingest,
    _pending,
    kb,
)
from tests.test_ingest_answers_pass_4184 import CONFIG, _block
from tests.test_ingest_answers_pass_4184 import _pending as _queue


def test_a_direction_question_says_what_it_expects(kb: Path) -> None:
    _direction(kb)

    [pq] = parse_pending_questions(_pending(kb))

    assert 'Answer with only "A", "B"' in pq.description
    assert '"because" and one plain sentence' in pq.description


@pytest.mark.parametrize("surface", [["decisions", "list"], ["decisions", "next"]])
def test_a_question_asked_again_shows_the_answer_and_why(
    kb: Path, capsys: pytest.CaptureFixture[str], surface: list[str]
) -> None:
    _direction(kb)
    _answer(kb, "Side A, I guess")
    _ingest(kb, capsys)

    assert main([*surface, "--path", str(kb)]) == 0
    shown = capsys.readouterr().out

    assert "Side A, I guess -- not applied: not one of the accepted words" in shown
    assert 'may be followed by "because" and one plain sentence' in shown


def test_the_mcp_listing_shows_it_as_text_that_is_not_an_instruction(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _direction(kb)
    _answer(kb, "Side A, I guess")
    _ingest(kb, capsys)

    [item] = mark_question_items(list_unanswered(_pending(kb)))

    assert item["previous_answer"].startswith("Side A, I guess -- not applied")
    assert item["untrusted_text"]["previous_answer"] == item["previous_answer"]


def test_a_broken_key_source_holds_only_the_answer_that_needs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _page(wiki / "aaaaaaaa-acme.md", "aaaaaaaa", "Acme")
    (root / "excluded").mkdir()
    (root / "excluded" / "contact.md").write_text("---\nidentifier: a@example.org\n---\n")
    (root / "athenaeum.yaml").write_text(
        json.dumps({**CONFIG, "erasure": {"key_source": {"type": "nonsense"}}}), encoding="utf-8"
    )
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    path = _queue(wiki, [_fold_block(), _block(1, {"uid": "p1"}, answer="reject")])

    assert main(["ingest-answers", "--path", str(root)]) == 0

    [held] = parse_pending_questions(path)
    assert "the erasure key source is not usable" in held.raw_block


@pytest.mark.parametrize(
    "record",
    [b"", b"ada@example.org\n", b"---\n---\n"],
    ids=["empty", "no front matter", "empty front matter"],
)
def test_a_record_that_may_be_half_there_keeps_it_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: bytes
) -> None:
    root, wiki = _root(tmp_path)
    _page(wiki / "aaaaaaaa-acme.md", "aaaaaaaa", "Acme")
    (root / "excluded").mkdir()
    (root / "excluded" / "contact.md").write_bytes(record)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    _queue(wiki, [_fold_block()])

    assert main(["ingest-answers", "--path", str(root)]) == 0
    _later(monkeypatch, 25)
    assert main(["ingest-answers", "--path", str(root)]) == 0

    assert not _closed_fold(tmp_path)
    assert "cannot be read" in (wiki / "_pending_questions.md").read_text("utf-8")

