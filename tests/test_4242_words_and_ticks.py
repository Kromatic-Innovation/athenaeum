# SPDX-License-Identifier: Apache-2.0
"""What an answer in words may say, and what a tick remembers (athenaeum#4242)."""
# ruff: noqa: F811 - imported pytest fixtures, taken as parameters

from __future__ import annotations

import itertools
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import _cmd_index, _cmd_pending, answers, storage
from athenaeum.answers import parse_pending_questions
from athenaeum.comparator_answers import _NO_CONFLICT_RE, _opening_form, moot_reason
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from tests.test_4242_answers_get_applied import _root
from tests.test_4242_ingest_applies_answers import _ingest, home  # noqa: F401
from tests.test_ingest_answers_pass_4184 import _block, _pending

SIDES = ["zulu-page", "alpha-page"]
FORMS = {"side a", "side b", "a", "b", "no conflict", "a supersedes b", "b supersedes a"}


def _read(said: str, *, direction: bool) -> str:
    words = said.strip("*\"'` ").lower()
    return _opening_form(words, direction=direction, contradiction=not direction, side_ids=SIDES)[0]


@pytest.mark.parametrize(
    ("said", "means"),
    [
        ("Side A", "a"),
        ("side b.", "b"),
        ("Side A, it names the team", "a"),
        ("Neither, because they differ", "no conflict"),
        ("Side B (alpha-page) is the more specific claim: it covers more.", "b"),
        ("Neither side is more specific: two things.", "no conflict"),
        ("No conflict", "no conflict"),
    ],
)
def test_an_unmistakable_opening_is_read(said: str, means: str) -> None:
    assert _read(said, direction=True) == means


@pytest.mark.parametrize(
    "said",
    [
        "Side A is wrong",
        "Side A (wrong)",
        "Side A (the general one)",
        "Side A: no, that is the general one",
        "Side A - or maybe B",
        "Side A, not specific",
        "Side A. Actually side B",
        "Side B?",
        "Not side A",
        "No conflict of interest",
        "No conflict?",
        "No conflict, but A is the more specific",
        "No conflict: except the date",
        "Side A is more specific? I doubt it",
        "Side A is the more specific one only in 2024",
        "Side A is more specific than nothing",
        "Seite A",
        "Side a or side b",
        "Side A \u2014 no",
    ],
)
def test_anything_that_could_turn_it_round_is_not_read(said: str) -> None:
    read = _read(said, direction=True)
    assert not _NO_CONFLICT_RE.match(read)
    assert read not in FORMS or said.strip().lower() in FORMS


@pytest.mark.parametrize(
    ("said", "means"),
    [
        ("A supersedes B", "a supersedes b"),
        ("A supersedes B, newer", "a supersedes b"),
        ("A supersedes B: no, the other way round", ""),
        ("A supersedes B (wrong)", ""),
        ("A supersedes B - not", ""),
        ("No conflict, but A supersedes B", ""),
        ("No conflict. B supersedes A", ""),
        ("Side A", ""),
        ("B supersedes A only for 2024", ""),
    ],
)
def test_a_contradiction_answer_in_words(said: str, means: str) -> None:
    read = _read(said, direction=False)
    assert (read if read in FORMS and read != "side a" else "") == means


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
    real = answers.ingest_answers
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

    monkeypatch.setattr(answers, "ingest_answers", answered_meanwhile)
    _ingest(root, capsys, "--if-triggered")
    monkeypatch.setattr(answers, "ingest_answers", real)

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
    clock = itertools.count(0, 10_000)
    fake = SimpleNamespace(monotonic=lambda: float(next(clock)))
    monkeypatch.setattr(_cmd_index, "time", fake)

    applied = [_ingest(root, capsys, "--if-triggered").get("answers") for _ in range(6)]

    assert sum((a or {}).get("applied", 0) for a in applied) == 1
