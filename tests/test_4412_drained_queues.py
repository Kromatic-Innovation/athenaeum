# SPDX-License-Identifier: Apache-2.0
"""Files the engine took out of raw/ or an intake folder are not missing (athenaeum#4412)."""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import answer_targets
from athenaeum.answer_targets import KEPT_SHARE, SHRUNK_AFTER, _Queue
from athenaeum.config_core import resolve_cache_dir
from athenaeum.librarian import _remove_raw_with_undo
from athenaeum.storage import facade_for, write_file
from tests import test_4304_half_synced_places as half_synced
from tests.test_4242_answers_get_applied import _later, _note_block, _resubmitted, _root
from tests.test_4304_half_synced_places import DAY, ONE, _kept, _queue, _run
from tests.test_ingest_answers_pass_4184 import CONFIG, _pending

INTAKE: dict[str, Any] = {**CONFIG, "recall": {"extra_intake_roots": ["raw/mail"]}}


@pytest.fixture(autouse=True)
def _with_an_intake_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    """The passes of the shared ``_run`` see ``raw/mail`` as an intake folder."""
    monkeypatch.setattr(half_synced, "CONFIG", INTAKE)


def _mail(root: Path, numbers: range) -> list[Path]:
    paths = [root / "raw" / "mail" / f"m{n}.md" for n in numbers]
    for path in paths:
        path.parent.mkdir(exist_ok=True)
        path.write_text("x", encoding="utf-8")
    return paths


def _compiled(root: Path, paths: list[Path]) -> None:
    """Remove *paths* as a compile does."""
    for path in paths:
        _remove_raw_with_undo(facade_for(root, INTAKE), path, None)


def _lost(paths: list[Path]) -> None:
    for path in paths:
        path.unlink()


def _seen_once(tmp_path: Path) -> tuple[Path, Path, list[Path]]:
    """Twenty mails, and an answer about a missing note that was seen missing once."""
    root, wiki = _root(tmp_path)
    mails = _mail(root, range(20))
    _pending(wiki, [_note_block(ONE)])
    assert _run(root).reingested == 0
    return root, wiki, mails


def test_an_answer_closes_after_a_day_in_which_an_intake_folder_was_compiled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    _compiled(root, mails[:12])
    _later(monkeypatch, 25)

    report = _run(root)

    assert (report.held, report.reingested) == (0, 1)
    assert len(_resubmitted(root)) == 1


def test_an_answer_is_held_when_the_files_went_without_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki, mails = _seen_once(tmp_path)
    _lost(mails[:12])
    _later(monkeypatch, 25)

    assert _run(root).held == 1
    assert "raw holds less than 90% of the 21 files expected there (12 missing)" in _queue(wiki)


def test_an_answer_is_held_when_some_were_compiled_and_some_went_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki, mails = _seen_once(tmp_path)
    _compiled(root, mails[:12])
    _lost(mails[12:15])

    for hours in (25, 60):
        _later(monkeypatch, hours)
        assert _run(root).held == 1

    # 21 less the 12 compiled; three of those nine are not there.
    assert "raw holds less than 90% of the 9 files expected there (3 missing)" in _queue(wiki)


def test_the_held_line_names_the_intake_folder_that_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    for n in range(100):  # so that raw/ as a whole is not short
        (root / "raw" / "sessions" / f"n{n}.md").write_text("x", encoding="utf-8")
    mails = _mail(root, range(10))
    _pending(wiki, [_note_block(ONE)])
    _run(root)
    _lost(mails[:4])
    _later(monkeypatch, 25)

    assert _run(root).held == 1
    assert (
        "intake0 (the folder mail) holds less than 90% of the 10 files expected there (4 missing)"
    ) in _queue(wiki)


def test_a_queue_once_much_fuller_holds_nothing_for_thirty_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    mails = _mail(root, range(60))
    _pending(wiki, [_note_block("").replace("- [x]", "- [ ]")])
    for day in range(3):  # drained over some nights, a little arriving meanwhile
        _later(monkeypatch, day * DAY)
        _run(root)
        _compiled(root, mails[day * 19 : (day + 1) * 19])
        _mail(root, range(100 + day, 101 + day))
    _pending(wiki, [_note_block(ONE)])

    done = []
    for hours in (3 * DAY, 4 * DAY + 1):
        _later(monkeypatch, hours)
        done.append(_run(root).reingested)

    assert done == [0, 1]


def test_a_raw_folder_compiled_to_the_last_file_is_not_half_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    _compiled(root, [*mails, root / "raw" / "sessions" / "other.md"])
    _later(monkeypatch, 25)

    assert _run(root).reingested == 1


def test_a_raw_folder_that_lost_its_last_files_is_held_as_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki, mails = _seen_once(tmp_path)
    _compiled(root, mails)
    _lost([root / "raw" / "sessions" / "other.md"])

    for hours in (25, 60, 40 * DAY, 80 * DAY):
        _later(monkeypatch, hours)
        assert _run(root).held == 1

    assert "raw is empty" in _queue(wiki)


def test_a_file_written_again_and_then_lost_was_not_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    facade_for(root, INTAKE)
    for mail in mails[:12]:
        write_file(mail, b"new text")
    assert list((resolve_cache_dir() / "undo").glob("*.undo"))
    _lost(mails[:12])
    _later(monkeypatch, 25)

    assert _run(root).held == 1


@pytest.mark.parametrize("without", ["names", "undo"])
def test_what_is_not_known_to_be_taken_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, without: str
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    _compiled(root, mails[:12])
    if without == "names":  # the counts of an older version
        kept = json.loads(_kept().read_text(encoding="utf-8"))
        old = {place: {"largest": record["largest"]} for place, record in kept.items()}
        _kept().write_text(json.dumps(old), encoding="utf-8")
    else:  # another machine compiled them, or the undo window is over
        for entry in (resolve_cache_dir() / "undo").glob("*.undo"):
            entry.unlink()
    _later(monkeypatch, 25)

    assert _run(root).held == 1


# --- files that arrive do not stand in for files that are missing -------------


@pytest.mark.parametrize("seen_between", ["never", "at arrival", "after the loss"])
def test_files_that_arrived_later_do_not_hide_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen_between: str
) -> None:
    """Twenty files at the sighting; fifteen arrive and are compiled; five of the twenty vanish."""
    root, wiki, mails = _seen_once(tmp_path)
    arrived = _mail(root, range(100, 115))
    if seen_between == "after the loss":
        _lost(mails[:5])
    if seen_between != "never":
        _later(monkeypatch, 5)
        assert _run(root).held == 1
    if seen_between != "after the loss":
        _lost(mails[:5])
    _compiled(root, arrived)

    for hours in (25, 50, 75, 29 * DAY):  # not after a second wait either
        _later(monkeypatch, hours)
        assert (_run(root).held, _resubmitted(root)) == (1, [])

    assert "raw holds less than 90% of the 21 files expected there (5 missing)" in _queue(wiki)


def test_a_loss_after_the_sighting_starts_the_wait_again_however_many_arrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki, mails = _seen_once(tmp_path)
    _lost(mails[:5])
    _mail(root, range(100, 200))
    _later(monkeypatch, 25)

    assert _run(root).held == 1
    assert (
        "the wait began again: raw holds 16 of the 21 files expected there since then (5 missing)"
    ) in _queue(wiki)


def test_a_loss_before_the_sighting_is_not_hidden_by_what_arrived_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    mails = _mail(root, range(20))
    _pending(wiki, [_note_block("").replace("- [x]", "- [ ]")])
    _run(root)
    _lost(mails[:5])
    arrived = _mail(root, range(100, 115))
    _pending(wiki, [_note_block(ONE)])
    _later(monkeypatch, 1)
    _run(root)
    _compiled(root, arrived)

    for hours in (26, 51, 76):
        _later(monkeypatch, hours)
        assert _run(root).held == 1


def test_a_queue_that_fills_and_drains_every_few_hours_closes_after_one_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    waiting = mails
    for hours in range(4, 25, 4):
        _compiled(root, waiting)
        waiting = _mail(root, range(hours * 100, hours * 100 + 15))
        _later(monkeypatch, hours - 0.5)
        assert _run(root).held == 1
    _compiled(root, waiting)
    _later(monkeypatch, 25)

    assert _run(root).reingested == 1


def test_files_that_come_back_are_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    _lost(mails[:12])
    _later(monkeypatch, 5)
    _run(root)
    _mail(root, range(12))
    _later(monkeypatch, 25)

    assert _run(root).reingested == 1


def test_a_removal_is_known_after_its_undo_copy_is_purged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    _compiled(root, mails[:12])
    _later(monkeypatch, 5)
    _run(root)
    for entry in (resolve_cache_dir() / "undo").glob("*.undo"):
        entry.unlink()
    _later(monkeypatch, 25)

    assert _run(root).reingested == 1


def test_a_name_used_again_after_a_compile_and_then_lost_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki, mails = _seen_once(tmp_path)
    _compiled(root, mails[:12])
    _mail(root, range(12))
    _later(monkeypatch, 5)
    _run(root)
    _lost(mails[:12])
    _later(monkeypatch, 25)

    assert _run(root).held == 1


@pytest.mark.parametrize("taken", [True, False])
def test_a_record_saved_by_an_overlapping_run_is_made_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: bool
) -> None:
    """A run that listed the files earlier saves last: the next pass finds the same again."""
    root, _wiki, mails = _seen_once(tmp_path)
    older = _kept().read_text(encoding="utf-8")
    (_compiled(root, mails[:12]) if taken else _lost(mails[:12]))
    _later(monkeypatch, 5)
    _run(root)
    _kept().write_text(older, encoding="utf-8")
    _later(monkeypatch, 25)

    assert _run(root).reingested == int(taken)


# --- the record of a queue ----------------------------------------------------

START = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _at(days: float) -> str:
    return (START + timedelta(days=days)).isoformat()


def _stored(queue: _Queue) -> _Queue:
    """*queue* as the next pass reads it."""
    again = _Queue.of(json.loads(json.dumps(queue.record())))
    assert again is not None
    return again


@pytest.mark.parametrize("seed", range(40))
def test_no_history_hides_a_missing_file(seed: int) -> None:
    """Whatever arrives, is taken, vanishes or returns, the record agrees with the truth."""
    rng = random.Random(seed)
    there = {f"f{n}" for n in range(20)}
    lost: set[str] = set()
    queue = _Queue.begun(set(there), 0, _at(0), _at(0))
    then, taken_since = set(there), set[str]()
    for step in range(1, 25):  # within the 30 days
        taken = {f for f in there if rng.random() < rng.choice([0, 0.4])}
        vanished = {f for f in there - taken if rng.random() < rng.choice([0, 0.2])}
        back = {f for f in lost if rng.random() < 0.1}
        there = (there - taken - vanished) | back
        there |= {f"f{step}-{n}" for n in range(rng.randrange(12))}
        lost = (lost - back) | vanished
        taken_since |= taken
        queue.take_in(set(there), taken, _at(step))
        queue = _stored(queue)

        assert queue.missing == len(lost)
        assert queue.since(_at(0)) == (len(then & there), len(then & taken_since))
        assert not queue.held_at(20, _at(0))  # that sighting tells nothing new


def test_one_file_lost_for_good_does_not_hold_a_busy_queue_for_ever() -> None:
    queue = _Queue.begun({"a", "b"}, 0, _at(0), _at(0))
    short = []
    for day in range(1, 41):
        # The queue is full one day and nearly empty the next.
        there = {f"{day}-{n}" for n in range(50 if day % 2 else 1)}
        queue.take_in(there, set(queue.names) - {"a"}, _at(day))
        short.append(len(there) < KEPT_SHARE * (len(there) + queue.missing))

    assert short[29 - 1] is False and short[30 - 1] is True
    assert not any(short[31:])


def test_a_time_from_a_clock_that_was_ahead_is_not_waited_for() -> None:
    queue = _Queue.begun({"a", "b"}, 0, _at(500), _at(500))
    queue.take_in({"b"}, set(), _at(1))

    assert queue.since(_at(1)) == (1, 0)
    queue.take_in({"b"}, set(), _at(32))
    assert queue.missing == 0


def test_the_record_stays_small_and_what_it_drops_counts_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(answer_targets, "_GONE_KEPT", 5)
    monkeypatch.setattr(answer_targets, "_TAKEN_KEPT", 3)
    queue = _Queue.begun({f"a{n}" for n in range(20)}, 0, _at(0), _at(0))
    for day in range(1, 11):
        there = {f"a{n}" for n in range(20 - 2 * day)}
        queue.take_in(there, {f"a{20 - 2 * day}"}, _at(day))  # one taken, one lost
        queue = _stored(queue)

    assert (len(queue.gone), len(queue.taken), queue.missing) == (5, 3, 10)
    assert queue.since(_at(0)) == (0, 3)
    queue.take_in(set(), set(), _at(11 + SHRUNK_AFTER.days))
    assert (queue.gone, queue.unnamed, queue.taken) == ({}, {}, [])


@pytest.mark.parametrize("part", ["tracked", "names", "gone", "unnamed", "taken", "listed"])
def test_a_damaged_record_falls_back_to_its_count(part: str) -> None:
    record = _Queue.begun({"a"}, 3, _at(0), _at(0)).record()
    assert _Queue.of(record) is not None
    assert _Queue.of({**record, part: ["x"]}) is None


def test_the_counts_name_no_file(tmp_path: Path) -> None:
    _root_, _wiki, _mails = _seen_once(tmp_path)

    kept = _kept().read_text(encoding="utf-8")

    assert '"names"' in kept
    assert "m1.md" not in kept and "other.md" not in kept
