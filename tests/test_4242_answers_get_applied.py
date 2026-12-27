# SPDX-License-Identifier: Apache-2.0
"""Answers that no pass could apply are re-submitted once or closed (athenaeum#4242)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from athenaeum import answer_ingest, answers, storage
from athenaeum.answer_ingest import IngestAnswersReport
from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from athenaeum.decision_digest import queue_digest
from athenaeum.decision_notify import NotifySettings, maybe_notify
from tests.test_ingest_answers_pass_4184 import _block, _pending, _run, _seed, _title

PASSAGES = "Passage 1: Acme sells anvils.\nPassage 2: Acme sells rockets.\n"


def _note_block(answer: str, *, body: str = PASSAGES, extra: str = "") -> str:
    return (
        '## [2026-04-20] Entity: "Acme" (from sessions/gone.md)\n'
        "- [x] Which of these is right?\n"
        "**Conflict type**: factual\n"
        "**Description**: the two statements differ.\n"
        f"{body}{extra}"
        f"\n{answer}\n"
    )


def _later(monkeypatch: pytest.MonkeyPatch, hours: float) -> None:
    """From here on the passes read a clock *hours* ahead."""
    at = datetime.now(timezone.utc) + timedelta(hours=hours)
    stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    for module in (answers, answer_ingest):
        monkeypatch.setattr(module, "now_iso", lambda *_a, **_k: stamp)


def _seen_twice(root: Path, monkeypatch: pytest.MonkeyPatch) -> IngestAnswersReport:
    """Two passes a day and more apart: what is missing both times is gone."""
    first = _run(root)
    assert (first.reingested, first.closed) == (0, [])
    _later(monkeypatch, 25)
    return _run(root)


def _root(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "knowledge"
    wiki = _seed(root, pages=3)
    (root / "raw" / "sessions").mkdir()
    (root / "raw" / "sessions" / "other.md").write_text("x\n", encoding="utf-8")
    return root, wiki


def _queue_text(wiki: Path) -> str:
    return (wiki / "_pending_questions.md").read_text(encoding="utf-8")


def _archive(wiki: Path) -> str:
    return (wiki / "_pending_questions_archive.md").read_text(encoding="utf-8")


def _resubmitted(root: Path) -> list[Path]:
    return sorted((root / "raw" / "question-answers").glob("*.md"))


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)
    }


def _again(root: Path) -> None:
    before = _snapshot(root)
    report = _run(root)
    assert (report.reingested, report.closed) == (0, [])
    assert _snapshot(root) == before


def test_a_lost_note_is_resubmitted_once_with_the_stored_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block("The rockets one is current.")])

    report = _seen_twice(root, monkeypatch)

    [note] = _resubmitted(root)
    text = note.read_text(encoding="utf-8")
    assert "Acme sells rockets." in text
    assert "The rockets one is current." in text
    assert "A human answered it" in text
    assert report.reingested == 1
    assert "held" not in _queue_text(wiki) + _archive(wiki)
    _again(root)


@pytest.mark.parametrize(
    ("kind", "says"),
    [
        ("agent", "An agent, not a person"),
        ("unknown", "An unidentified answerer"),
        ("human", "A human answered"),
    ],
)
def test_the_resubmitted_note_says_who_answered(
    tmp_path: Path, kind: str, says: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    path = _pending(wiki, [_note_block("").replace("- [x]", "- [ ]")])
    [pq] = parse_pending_questions(path)
    argv = ["decisions", "answer", "--id", pq.id, "--type", "question", "--path", str(root)]
    argv += ["--answer", json.dumps({"verdict": "The rockets one."})]
    assert main([*argv, "--answerer-id", "bot", "--answerer-kind", kind]) == 0
    assert main(["ingest-answers", "--path", str(root)]) == 0
    _later(monkeypatch, 25)
    assert main(["ingest-answers", "--path", str(root)]) == 0

    [note] = _resubmitted(root)

    assert says in note.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("answer", "body", "why"),
    [
        ("The rockets one.", "", "stored no text"),
        ("keep_a", PASSAGES, "means nothing without it"),
    ],
)
def test_a_lost_note_with_nothing_to_apply_is_closed_and_listed(
    tmp_path: Path, answer: str, body: str, why: str
, monkeypatch: pytest.MonkeyPatch) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block(answer, body=body)])

    report = _seen_twice(root, monkeypatch)

    assert _resubmitted(root) == []
    [closed] = report.closed
    assert why in closed
    assert "**Write-back**: closed" in _archive(wiki)
    assert "Which of these" not in _queue_text(wiki)
    digest = queue_digest(storage.facade_for(root))
    assert [why in row["reason"] for row in digest["not_applied"]] == [True]
    assert digest["headline"].endswith("1 answer could not be applied")
    _again(root)


def test_a_note_that_cannot_be_read_stays_held(tmp_path: Path) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block("The rockets one.")])
    sessions = root / "raw" / "sessions"
    sessions.chmod(0)

    try:
        report = _run(root)
    finally:
        sessions.chmod(0o755)

    assert (report.held, report.closed, report.reingested) == (1, [], 0)


def test_a_legacy_held_block_is_settled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, wiki = _root(tmp_path)
    held = "\n**Write-back**: held — no source ref resolved (sessions/gone.md) as of 2026-04-21\n"
    _pending(wiki, [_note_block("The rockets one.") + held])

    report = _seen_twice(root, monkeypatch)

    assert report.reingested == 1
    assert "held —" not in _archive(wiki)
    _again(root)


def test_a_correction_to_a_deleted_page_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    (wiki / "p1-person-1.md").unlink()
    _pending(wiki, [_block(1, {"uid": "p1"})])

    report = _seen_twice(root, monkeypatch)

    [closed] = report.closed
    assert "no longer exists: the page p1 has been missing since" in closed
    _again(root)


def test_a_correction_follows_a_fold(tmp_path: Path) -> None:
    root, wiki = _root(tmp_path)
    page = wiki / "p1-person-1.md"
    page.write_text(
        page.read_text(encoding="utf-8").replace("---\n", "---\nfolded_into: p2-person-2\n", 1),
        encoding="utf-8",
    )
    _pending(wiki, [_block(1, {"uid": "p1"})])

    report = _run(root)

    assert (report.corrections_applied, report.closed) == (1, [])
    assert _title(wiki, 2) == "VP"


def test_a_correction_to_a_renamed_page_is_applied(tmp_path: Path) -> None:
    root, wiki = _root(tmp_path)
    (wiki / "p1-person-1.md").rename(wiki / "p1-new-name.md")
    _pending(wiki, [_block(1, {"uid": "p1"})])

    report = _run(root)

    assert (report.corrections_applied, report.closed) == (1, [])


def test_a_correction_stays_held_while_a_page_cannot_be_read(tmp_path: Path) -> None:
    root, wiki = _root(tmp_path)
    (wiki / "p1-person-1.md").write_bytes(b"---\nuid: p1\n\xff\n---\n")
    _pending(wiki, [_block(1, {"uid": "p1"})])

    report = _run(root)

    assert report.closed == []
    assert report.held == 1


def test_a_closed_answer_is_announced_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block("yes")])
    _seen_twice(root, monkeypatch)
    sent = tmp_path / "sent.json"
    settings = NotifySettings(
        attention="push",
        commands=(("sh", "-c", f"cat >> {sent}; echo >> {sent}"),),
        min_interval_minutes=0,
    )
    store = storage.facade_for(root)
    now = datetime.now(timezone.utc)

    first = maybe_notify(store, settings=settings, now=now)
    second = maybe_notify(store, settings=settings, now=now)

    assert first.status == "sent"
    assert second.status in ("deduped", "nothing-to-send")
    assert len(sent.read_text(encoding="utf-8").splitlines()) == 1
