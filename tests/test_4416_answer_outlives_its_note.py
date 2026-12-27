# SPDX-License-Identifier: Apache-2.0
"""An answer that says something by itself outlives the note it was about (athenaeum#4416)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.provenance import parse_source
from tests.test_4242_answers_get_applied import (
    PASSAGES,
    _again,
    _archive,
    _later,
    _note_block,
    _queue_text,
    _resubmitted,
    _root,
    _seen_twice,
)
from tests.test_ingest_answers_pass_4184 import _pending, _run

MERGE = "Same person: page p1 is p2. Fold the first into the second."


def test_a_complete_instruction_goes_into_intake_as_the_persons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    [pq] = parse_pending_questions(_pending(wiki, [_note_block(MERGE, body="")]))

    report = _seen_twice(root, monkeypatch)

    [note] = _resubmitted(root)
    meta, body = parse_frontmatter(note.read_text(encoding="utf-8"))
    source = parse_source(meta["source"])
    assert source is not None
    assert (source.type, source.ref) == ("user", f"pending-question:{pq.id}")
    assert MERGE in body
    assert "Which of these is right?" in body
    assert "A human answered it" in body
    [carried] = report.carried_over
    assert pq.id in carried and "Acme" in carried and note.name in carried
    assert (report.closed, report.reingested, report.held) == ([], 0, 0)
    assert "**Write-back**: carried-over" in _archive(wiki)
    assert "held —" not in _archive(wiki)
    assert "Which of these" not in _queue_text(wiki)


def test_it_is_carried_over_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, wiki = _root(tmp_path)
    block = _note_block(MERGE, body="")
    _pending(wiki, [block])
    _seen_twice(root, monkeypatch)
    _again(root)

    # The note is compiled and gone, and the same answered question is back.
    [note] = _resubmitted(root)
    note.unlink()
    _pending(wiki, [block])
    _run(root)
    _later(monkeypatch, 50)
    report = _run(root)

    assert _resubmitted(root) == []
    assert report.carried_over == []


def test_a_pass_that_stopped_after_the_note_writes_no_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    queue = _pending(wiki, [_note_block(MERGE, body="")])
    _run(root)
    held = queue.read_text(encoding="utf-8")
    _later(monkeypatch, 25)
    _run(root)
    [note] = _resubmitted(root)
    queue.write_text(held, encoding="utf-8")
    (wiki / "_pending_questions_archive.md").unlink()

    _run(root)

    assert _resubmitted(root) == [note]
    assert "**Write-back**: carried-over" in _archive(wiki)


@pytest.mark.parametrize("body", ["", PASSAGES], ids=["no-text", "stored-text"])
@pytest.mark.parametrize(
    "answer",
    [
        "dismiss",
        "Dismissed.",
        "dismiss: out of date",
        "moot because the project ended",
        "not_a_conflict",
        "not_a_conflict:",
        "skip",
        "yes",
    ],
)
def test_an_answer_that_asks_for_nothing_creates_nothing(
    tmp_path: Path, answer: str, body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block(answer, body=body)])

    report = _seen_twice(root, monkeypatch)

    assert _resubmitted(root) == []
    assert (report.carried_over, report.reingested, len(report.closed)) == ([], 0, 1)
    assert "**Write-back**: closed" in _archive(wiki)


@pytest.mark.parametrize(
    "answer",
    [
        "not_a_conflict: her name is spelled Jo Doe, not Joe Doe.",
        "Drop the second title; his title is Editor.",
        "Ignore Joe Doe, her name is Jo Doe.",
        "dismiss: spam\n\nHer name is Jo Doe.",
    ],
)
def test_a_dismissing_word_that_opens_an_instruction_does_not_drop_it(
    tmp_path: Path, answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block(answer, body="")])

    report = _seen_twice(root, monkeypatch)

    [note] = _resubmitted(root)
    assert answer in note.read_text(encoding="utf-8")
    assert len(report.carried_over) == 1


@pytest.mark.parametrize(
    ("kind", "source_type", "says"),
    [
        ("agent", "agent-observed", "An agent, not a person"),
        ("unknown", "user", "An unidentified answerer"),
    ],
)
def test_the_note_never_says_a_person_answered_when_none_is_known_to_have(
    tmp_path: Path,
    kind: str,
    source_type: str,
    says: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, wiki = _root(tmp_path)
    path = _pending(wiki, [_note_block("", body="").replace("- [x]", "- [ ]")])
    [pq] = parse_pending_questions(path)
    argv = ["decisions", "answer", "--id", pq.id, "--type", "question", "--path", str(root)]
    argv += ["--answer", json.dumps({"verdict": MERGE})]
    assert main([*argv, "--answerer-id", "bot", "--answerer-kind", kind]) == 0
    assert main(["ingest-answers", "--path", str(root)]) == 0
    _later(monkeypatch, 25)
    assert main(["ingest-answers", "--path", str(root)]) == 0

    [note] = _resubmitted(root)
    text = note.read_text(encoding="utf-8")
    meta, _ = parse_frontmatter(text)
    source = parse_source(meta["source"])
    assert source is not None and source.type == source_type
    assert says in text
    assert "A human answered" not in text
    assert "Operator ruling" not in text
    if kind == "agent":
        assert source.ref.endswith(":agent:bot")
        assert meta["answered_by"] == "agent:bot"
    else:
        assert source.ref.endswith(":answerer-unknown")


def test_a_waived_answer_creates_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, wiki = _root(tmp_path)
    queue = _pending(wiki, [_note_block(MERGE, body="")])
    _run(root)
    text = queue.read_text(encoding="utf-8")
    assert "**Write-back**: held" in text
    queue.write_text(
        text.replace("**Write-back**: held", "**Write-back**: waived"), encoding="utf-8"
    )
    _later(monkeypatch, 25)

    report = _run(root)

    assert _resubmitted(root) == []
    assert (report.waived, report.carried_over) == (1, [])


def test_the_command_counts_and_names_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    keep = _note_block(MERGE, body="")
    drop = _note_block("dismiss", body="").replace('"Acme"', '"Initech"')
    ids = [pq.id for pq in parse_pending_questions(_pending(wiki, [keep, drop]))]
    assert main(["ingest-answers", "--path", str(root)]) == 0
    assert "carried over" not in capsys.readouterr().out
    _later(monkeypatch, 25)

    assert main(["ingest-answers", "--path", str(root)]) == 0

    out = capsys.readouterr().out
    assert "1 answer(s) carried over into intake" in out
    assert f"\n  - {ids[0]} (Acme): " in out
    assert "1 answer(s) could not be applied and were closed:" in out
    assert f"\n  - {ids[1]} (Initech): " in out
