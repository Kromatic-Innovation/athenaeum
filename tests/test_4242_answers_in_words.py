# SPDX-License-Identifier: Apache-2.0
"""Answers given in words, and folds with nothing left to fold (athenaeum#4242)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.answers import parse_pending_questions
from athenaeum.comparator import CompareOutcome
from tests.test_4242_answers_get_applied import _later
from tests.test_comparator_question_answers import (  # noqa: F401
    _answer,
    _archive,
    _direction,
    _ingest,
    _meta,
    _pair,
    _pending,
    _raise,
    kb,
)


def _open(kb: Path) -> list:
    return [q for q in parse_pending_questions(_pending(kb)) if not q.answered]


@pytest.mark.parametrize(
    "said",
    [
        "Side B is the more specific claim because it covers more.",
        "side b because it covers more",
    ],
)
def test_a_sentence_opening_with_a_side_is_applied_with_its_reason(
    kb: Path, capsys: pytest.CaptureFixture[str], said: str
) -> None:
    a, b = _direction(kb)
    _answer(kb, said)

    _ingest(kb, capsys)

    # "Side B" says alpha-page is the specific claim: it is the one that refines.
    assert _meta(b)["refines"] == ["zulu-page"]
    assert "refines" not in _meta(a)
    assert "it covers more" in _archive(kb)


@pytest.mark.parametrize(
    "said", ["Neither side is more specific because they are two things.", "no conflict"]
)
def test_neither_records_no_refinement(
    kb: Path, capsys: pytest.CaptureFixture[str], said: str
) -> None:
    a, b = _direction(kb)
    _answer(kb, said)

    _ingest(kb, capsys)

    assert not _meta(a).get("refines") and not _meta(b).get("refines")
    assert _open(kb) == []
    assert "no conflict; recorded" in _archive(kb)


@pytest.mark.parametrize(
    "said", ["I think side B is right.", "Side B is not the more specific one."]
)
def test_anything_else_is_asked_again_once_then_held(
    kb: Path, capsys: pytest.CaptureFixture[str], said: str
) -> None:
    a, b = _direction(kb)
    _answer(kb, said)
    _ingest(kb, capsys)

    [again] = _open(kb)
    text = _pending(kb).read_text(encoding="utf-8")
    assert said in text
    assert 'answer "no conflict" or "A"' in text
    _answer(kb, said)
    _ingest(kb, capsys)

    assert _open(kb) == []
    assert "**Write-back**: held" in _pending(kb).read_text(encoding="utf-8")
    assert not _meta(a).get("refines") and not _meta(b).get("refines")


def test_moot_closes_the_question(kb: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _direction(kb)
    _answer(kb, "moot because both were rewritten")

    _ingest(kb, capsys)

    assert "**Write-back**: closed — answered moot: both were rewritten" in _archive(kb)


@pytest.mark.parametrize("said", ["approve", "moot because one page is gone", "whatever"])
def test_a_fold_with_a_page_gone_is_held_then_closed_whatever_it_says(
    kb: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    a, b = _pair(kb)
    _raise(kb, a, b, CompareOutcome(verdict="duplicate"))
    _answer(kb, said)
    b.unlink()

    _ingest(kb, capsys)
    assert "seen missing since" in _pending(kb).read_text(encoding="utf-8")
    _later(monkeypatch, 25)
    _ingest(kb, capsys)

    assert "has been missing since" in _archive(kb)
    assert _open(kb) == []


def test_a_fold_already_done_by_hand_says_so(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _pair(kb)
    _raise(kb, a, b, CompareOutcome(verdict="duplicate"))
    _answer(kb, "approve")
    b.write_text(
        b.read_text(encoding="utf-8").replace(
            "---\n", "---\nstatus: folded\nfolded_into: zulu-page\n", 1
        ),
        encoding="utf-8",
    )

    _ingest(kb, capsys)

    assert "was folded into 'zulu-page'" in _archive(kb)
