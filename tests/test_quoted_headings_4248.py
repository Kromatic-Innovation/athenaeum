# SPDX-License-Identifier: Apache-2.0
"""A ``## `` heading of quoted page text is not a question header (athenaeum#4248)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from athenaeum import answers
from athenaeum.answers import (
    is_quoted_heading,
    join_question_blocks,
    parse_pending_questions,
    resolve_by_id,
)


def _question(name: str, box: str = " ", tail: str = "") -> str:
    return (
        f'## [2026-04-20] Entity: "{name}" (from sessions/{name}.md)\n'
        f"- [{box}] Is {name} right?\n"
        "**Conflict type**: ambiguous\n"
        f"**Description**: what the page says\n{tail}"
    )


#: Unfenced page text with headings of its own, as old writers left it.
TAIL = (
    "\n## Background\n\nsome page text\n\n## History\n\n**Fingerprint**: not-ours\n"
    "Members involved: quoted.md"
)
TEXT = "# Pending Questions\n\n" + "\n\n---\n\n".join(
    [_question("Acme", tail=TAIL), _question("Zeta")]
) + "\n"


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(answers, "_MALFORMED_BLOCK_WARNED", set())


@pytest.fixture
def pending(tmp_path: Path) -> Path:
    path = tmp_path / "wiki" / "_pending_questions.md"
    path.parent.mkdir()
    path.write_text(TEXT, encoding="utf-8")
    return path


def test_one_warning_with_a_count_and_the_file_is_not_touched(
    pending: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            parsed = parse_pending_questions(pending)
    assert [(q.entity, q.answer_lines, q.fingerprint) for q in parsed] == [
        ("Acme", [], ""),
        ("Zeta", [], ""),
    ]
    assert [r.getMessage() for r in caplog.records] == [
        "pending_questions: 2 heading(s) inside question text are not question headers; "
        "kept as written"
    ]
    assert "malformed" not in capsys.readouterr().err
    assert pending.read_text(encoding="utf-8") == TEXT


def test_a_rewrite_keeps_the_text_under_its_question(pending: Path) -> None:
    acme, zeta = parse_pending_questions(pending)
    assert resolve_by_id(pending, zeta.id, "yes")["ok"]
    written = pending.read_text(encoding="utf-8")
    assert written.split("\n\n---\n\n")[1] == _question("Acme", tail=TAIL)
    after = parse_pending_questions(pending)
    assert [(q.id, q.answered) for q in after] == [(acme.id, False), (zeta.id, True)]
    assert after[0].answer_lines == []


@pytest.mark.parametrize(
    "block",
    [
        "## [2026-04-20] Entity: broken\njust text",
        "## Entity: no date\njust text",
        "## A damaged header\n- [ ] still a question",
        "## A damaged header\n**Description**: still a question",
    ],
)
def test_what_may_be_a_question_is_not_taken_for_quoted_text(block: str) -> None:
    assert not is_quoted_heading(block)
    assert join_question_blocks(["# Pending Questions", block]).count("---") == 1
