# SPDX-License-Identifier: Apache-2.0
"""What an answer in words may say, and what a tick remembers (athenaeum#4242)."""
# ruff: noqa: F811 - imported pytest fixtures, taken as parameters

from __future__ import annotations

import itertools
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import _cmd_index, _cmd_pending, answer_ingest, storage
from athenaeum.answers import parse_pending_questions
from athenaeum.comparator_answers import (
    _DIRECTION_RE,
    _NO_CONFLICT_RE,
    _SUPERSEDES_RE,
    _opening_form,
    moot_reason,
)
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from tests.test_4242_answers_get_applied import _root
from tests.test_4242_ingest_applies_answers import _ingest, home  # noqa: F401
from tests.test_ingest_answers_pass_4184 import _block, _pending


def _read(said: str, *, direction: bool) -> tuple[str, str]:
    words = said.strip("*\"'` ").lower()
    return _opening_form(words, direction=direction)


@pytest.mark.parametrize(
    ("said", "means", "why"),
    [
        ("Side A", "side a", ""),
        ("side b.", "side b.", ""),
        ("Neither", "no conflict", ""),
        ("Neither side is more specific.", "no conflict", ""),
        ("No conflict", "no conflict", ""),
        ("Side B because it covers more", "side b", "it covers more"),
        ("Side A because it names the team.", "side a", "it names the team"),
        ("No conflict because one is older", "no conflict", "one is older"),
        ("Neither because they differ in scope", "no conflict", "they differ in scope"),
    ],
)
def test_a_bare_verdict_or_one_plain_because_is_read(said: str, means: str, why: str) -> None:
    assert _read(said, direction=True) == (means, why)


# Each of these is asked again: nothing about it may be applied.
ASKED_AGAIN = [
    "Neither more specific, delete both",
    "Neither, but merge them",
    "Neither, merge them",
    "Neither, delete both",
    "No conflict, remove the second",
    "No conflict, delete the second page",
    "No conflict - rename it to Acme Ltd",
    "No conflict, please archive the old one",
    "No conflict because they are the same, merge",
    "No conflict, set the title to CEO",
    "Side A, delete the other",
    "Side A, and retire the older page",
    "Side A, fold them",
    "Side A because it names the team. Update the date to March",
    "No conflict, keep both",
    "Side A: the general one",
    "Side A, the less specific",
    "Side A, that isn't right",
    "Side A, incorrect",
    "Side A, the reverse",
    "Side A, the opposite",
    "Side A, I guess",
    "Side A, unless it moved",
    "Side A, if the date is 2024",
    "Side A, wait, the second",
    "Side A, not sure",
    "Side A, unsure",
    "Side A, possibly",
    "Side A, it names the team",
    "Neither, they differ in scope",
    "No conflict, one is older",
    "No conflict, l\u00f6sche beide",
    "Side A, falsch",
    "Side A, ask Ana first",
    "No conflict yet",
    "no conflict: todo",
    "Neither, ignore this",
    "No conflict because we removed it",
    "No conflict because it is being renamed",
    "No conflict because l\u00f6schen",
    "Side A because it doesn't apply",
    "Side A because B is older",
    "Side A (wrong)",
    "Side A is wrong",
    "Side B?",
    "Not side A",
    "No conflict of interest",
    "Seite A",
    "Side a or side b",
]


@pytest.mark.parametrize("said", ASKED_AGAIN)
def test_anything_else_is_not_a_verdict(said: str) -> None:
    read, _why = _read(said, direction=True)

    assert not _NO_CONFLICT_RE.match(read)
    assert not _DIRECTION_RE.match(read)


@pytest.mark.parametrize(
    "said",
    [
        "A supersedes B, delete the loser",
        "A supersedes B, merge them",
        "A supersedes B, the reverse",
        "A supersedes B, incorrect",
        "A supersedes B, unless",
        "A supersedes B, newer",
        "A supersedes B because it is newer",
        "No conflict, but A supersedes B",
        "B supersedes A only for 2024",
    ],
)
def test_a_verdict_that_retires_a_page_is_read_bare_only(said: str) -> None:
    read, _why = _read(said, direction=False)

    assert not _SUPERSEDES_RE.match(read)
    assert not _NO_CONFLICT_RE.match(read)


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ("moot", "nothing to apply"),
        ("Moot.", "nothing to apply"),
        ("moot because both were rewritten", "both were rewritten"),
        ("moot: side A is right", None),
        ("Moot, use B", None),
        ("Moot? No", None),
        ("moot because side B is right", None),
        ("moot because the page moved, use the second", None),
        ("moot because delete both", None),
        ("moot\nbut wait", None),
    ],
)
def test_moot_stands_alone_or_gives_a_reason(said: str, why: str | None) -> None:
    assert moot_reason(said) == why


def test_an_answer_given_while_a_pass_runs_is_applied_by_the_next(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    two = _block(2, {"uid": "p2"}, answer="").replace("- [x]", "- [ ]")
    path = _pending(wiki, [_block(1, {"uid": "p1"}, answer="perhaps"), two])
    [open_one] = [q for q in parse_pending_questions(path) if not q.answered]
    real = answer_ingest.ingest_answers
    done: list[int] = []

    def answered_meanwhile(*args: Any, **kwargs: Any) -> int:
        if not done:
            done.append(1)
            write_decision_answer(
                storage.facade_for(root),
                decision_id=open_one.id,
                decision_type="question",
                verdict="reject",
            )
        return real(*args, **kwargs)

    monkeypatch.setattr(answer_ingest, "ingest_answers", answered_meanwhile)
    _ingest(root, capsys, "--if-triggered")
    monkeypatch.setattr(answer_ingest, "ingest_answers", real)

    second = _ingest(root, capsys, "--if-triggered")

    assert second["trigger"] == "answers"
    assert second["answers"]["applied"] == 1


def test_a_failed_pass_is_tried_again_after_a_wait_that_grows(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="reject")])
    real = _cmd_pending.run_answer_pass

    def broken(*_args: object, **_kwargs: object) -> object:
        raise OSError("volume away")

    def waited() -> str:
        stamp = home / "cache" / "answer-pass-stamp.json"
        return json.loads(stamp.read_text(encoding="utf-8"))["next_try"]

    monkeypatch.setattr(_cmd_pending, "run_answer_pass", broken)
    _ingest(root, capsys, "--if-triggered")
    first_wait = waited()
    stamp = home / "cache" / "answer-pass-stamp.json"
    data = json.loads(stamp.read_text(encoding="utf-8"))
    stamp.write_text(json.dumps({**data, "next_try": "2000-01-01T00:00:00Z"}), encoding="utf-8")
    _ingest(root, capsys, "--if-triggered")
    second_wait = waited()
    monkeypatch.setattr(_cmd_pending, "run_answer_pass", real)
    data = json.loads(stamp.read_text(encoding="utf-8"))
    stamp.write_text(json.dumps({**data, "next_try": "2000-01-01T00:00:00Z"}), encoding="utf-8")

    healed = _ingest(root, capsys, "--if-triggered")

    assert second_wait > first_wait
    assert healed["answers"]["applied"] == 1


def test_a_limited_pass_goes_on_from_where_the_last_one_stopped(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    held = [_block(n, {"uid": "p0"}, answer="perhaps") for n in range(3)]
    _pending(wiki, [*held, _block(9, {"uid": "p1"}, answer="reject")])
    real = _cmd_pending.run_answer_pass

    def two_blocks(*args: Any, **kwargs: Any) -> Any:
        asked = iter([False, False, False])
        kwargs["should_stop"] = lambda: next(asked, True)
        return real(*args, **kwargs)

    monkeypatch.setattr(_cmd_pending, "run_answer_pass", two_blocks)

    applied = [_ingest(root, capsys, "--if-triggered").get("answers") for _ in range(3)]

    assert sum((a or {}).get("applied", 0) for a in applied) == 1


def test_answer_files_already_dealt_with_are_passed_over(tmp_path: Path) -> None:
    root, wiki = _root(tmp_path)
    path = _pending(wiki, [_block(1, {"uid": "p1"}, answer="").replace("- [x]", "- [ ]")])
    [pq] = parse_pending_questions(path)
    written = write_decision_answer(
        storage.facade_for(root), decision_id=pq.id, decision_type="question", verdict="reject"
    )

    passed = apply_decision_answers(storage.facade_for(root), skip=frozenset({written.name}))
    applied = apply_decision_answers(storage.facade_for(root))

    assert (passed.applied, applied.applied) == (0, 1)


def test_a_pass_that_starts_late_still_gets_further_each_time(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    held = [_block(n, {"uid": "p0"}, answer="perhaps") for n in range(3)]
    _pending(wiki, [*held, _block(9, {"uid": "p1"}, answer="reject")])
    clock = itertools.count(int(time.monotonic()), 10_000)
    fake = SimpleNamespace(monotonic=lambda: float(next(clock)))
    monkeypatch.setattr(_cmd_index, "time", fake)

    applied = [_ingest(root, capsys, "--if-triggered").get("answers") for _ in range(6)]

    assert sum((a or {}).get("applied", 0) for a in applied) == 1


def _decision_file(folder: Path, stamp: str, decision_id: str) -> None:
    (folder / f"{stamp}-question-{decision_id}.md").write_text(
        f"---\ndecision_id: '{decision_id}'\ndecision_type: question\nverdict: reject\n"
        "resolved_at: '2026-12-26T00:00:00Z'\n---\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("mode", [["--if-triggered"], []])
def test_a_slow_pass_reaches_a_new_file_after_the_used_ones(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    mode: list[str],
) -> None:
    root, wiki = _root(home)
    path = _pending(wiki, [_block(9, {"uid": "p1"}, answer="").replace("- [x]", "- [ ]")])
    [pq] = parse_pending_questions(path)
    answers_dir = root / "raw" / "answers"
    answers_dir.mkdir()
    for n in range(5):
        _decision_file(answers_dir, f"2026010{n + 1}T000000Z", f"{n:012x}")
    _decision_file(answers_dir, "20261226T000000Z", pq.id)
    clock = itertools.count(int(time.monotonic()), 10_000)
    fake = SimpleNamespace(monotonic=lambda: float(next(clock)))
    monkeypatch.setattr(_cmd_index, "time", fake)

    done = [_ingest(root, capsys, *mode).get("answers") or {} for _ in range(9)]

    assert sum(a.get("decision_files_applied", 0) for a in done) == 1


def test_a_slow_plain_ingest_reaches_the_last_question(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(home)
    held = [_block(n, {"uid": "p0"}, answer="perhaps") for n in range(4)]
    _pending(wiki, [*held, _block(9, {"uid": "p1"}, answer="reject")])
    clock = itertools.count(int(time.monotonic()), 10_000)
    fake = SimpleNamespace(monotonic=lambda: float(next(clock)))
    monkeypatch.setattr(_cmd_index, "time", fake)

    done = [_ingest(root, capsys).get("answers") or {} for _ in range(8)]

    assert sum(a.get("applied", 0) for a in done) == 1
