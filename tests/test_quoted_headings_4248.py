# SPDX-License-Identifier: Apache-2.0
"""A ``## `` heading of quoted page text is not a question header (athenaeum#4248)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from athenaeum import answer_ingest, answers, queue_tombstones, storage, tiers
from athenaeum.answer_ingest import ingest_answers
from athenaeum.answers import (
    is_quoted_heading,
    join_question_blocks,
    parse_pending_questions,
    resolve_by_id,
)
from tests.store_support import open_test_store, queue_store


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
        "kept as written: '## Background', '## History'"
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


#: A notice whose source is gone and which carries no text: closed as moot.
MOOT = (
    '## [2026-04-20] Entity: "Box" (from drive/gone.md)\n'
    "- [ ] Page is big\n"
    "**Conflict type**: oversize_page\n"
    "**Description**: Page is big, the observation follows so it is not lost:"
)


def _with_third(pending: Path, third: str) -> None:
    pending.write_text(TEXT.rstrip("\n") + f"\n\n---\n\n{third}\n", encoding="utf-8")


def _sweep_site(pending: Path) -> None:
    def decide(pq):
        if pq.entity != "Zeta":
            return None, None
        return queue_tombstones.QueueItemRetirement(pq.id, "question", "gone"), None

    queue_tombstones._sweep(
        storage.dir_view(pending.parent), decide, apply=True, now=None
    )


def _conflict_site(pending: Path) -> None:
    zeta = parse_pending_questions(pending)[1].raw_block
    answer_ingest._rewrite_primary_after_conflict(pending, {zeta}, {})


def _ingest_site(pending: Path) -> None:
    zeta = parse_pending_questions(pending)[1]
    assert resolve_by_id(pending, zeta.id, "yes")["ok"]
    store = open_test_store(pending.parent.parent)
    ingest_answers(pending, store, config={})


def _archive_site(pending: Path) -> None:
    zeta = parse_pending_questions(pending)[1].raw_block
    assert tiers.archive_pending_blocks(pending, [], {zeta}, reason="gone") == 1


def _reresolve_site(pending: Path) -> None:
    _with_third(pending, MOOT)
    assert tiers.reresolve_open_questions(pending, store=queue_store(pending), client=None) == 1


@pytest.mark.parametrize(
    "rewrite",
    [_sweep_site, _conflict_site, _ingest_site, _archive_site, _reresolve_site],
)
def test_every_rewrite_keeps_the_text_under_its_question(pending: Path, rewrite) -> None:
    rewrite(pending)
    written = pending.read_text(encoding="utf-8")
    assert written.split("\n\n---\n\n")[1].rstrip("\n") == _question("Acme", tail=TAIL)


@pytest.mark.parametrize(
    "block",
    [
        "## [2026-04-20] Entity: broken\njust text",
        "## Entity: no date\njust text",
        "## A damaged header\n- [ ] still a question",
        "## A damaged header\n**Description**: still a question",
        "## A damaged header\n**Conflict type**: ambiguous",
        "## A damaged header (from sessions/x.md)\njust text",
    ],
)
def test_what_may_be_a_question_is_not_taken_for_quoted_text(block: str) -> None:
    assert not is_quoted_heading(block)
    assert join_question_blocks(["# Pending Questions", block]).count("---") == 1


def test_an_answer_below_a_quoted_heading_holds_the_question(pending: Path) -> None:
    text = "# Pending Questions\n\n" + _question("Acme", box="x", tail=TAIL) + "\n\nyes\n"
    pending.write_text(text, encoding="utf-8")
    store = open_test_store(pending.parent.parent)

    assert ingest_answers(pending, store, config={}) == 0

    held = pending.read_text(encoding="utf-8")
    assert "**Write-back**: held — no answer stands above a heading" in held
    assert held.rstrip("\n").endswith("quoted.md\n\nyes")
    assert not (pending.parent / "_pending_questions_archive.md").exists()
    assert ingest_answers(pending, store, config={}) == 0
    assert pending.read_text(encoding="utf-8") == held

    pending.write_text(held.replace("held", "waived", 1), encoding="utf-8")
    assert ingest_answers(pending, store, config={}) == 1
