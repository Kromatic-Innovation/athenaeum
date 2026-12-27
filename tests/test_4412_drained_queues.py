# SPDX-License-Identifier: Apache-2.0
"""Files the engine took out of raw/ or an intake folder are not missing (athenaeum#4412)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import answers
from athenaeum.answer_targets import Places
from athenaeum.answers import IngestAnswersReport, ingest_answers
from athenaeum.config import resolve_cache_dir
from athenaeum.librarian import _remove_raw_with_undo
from athenaeum.storage import facade_for, write_file
from tests.test_4242_answers_get_applied import _later, _note_block, _resubmitted, _root
from tests.test_4304_half_synced_places import DAY, ONE, _kept, _queue
from tests.test_ingest_answers_pass_4184 import CONFIG, _pending

INTAKE: dict[str, Any] = {**CONFIG, "recall": {"extra_intake_roots": ["raw/mail"]}}


def _run(root: Path) -> IngestAnswersReport:
    """One answer pass, counting first as ``run_answer_pass`` does."""
    report = IngestAnswersReport()
    store = facade_for(root, INTAKE)
    places = Places(store, INTAKE, raw=root / "raw", wiki=root / "wiki")
    places.note_counts(answers.now_iso())
    queue = root / "wiki" / "_pending_questions.md"
    ingest_answers(queue, store, config=INTAKE, report=report, places=places)
    return report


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


def test_the_counts_name_no_file(tmp_path: Path) -> None:
    _root_, _wiki, _mails = _seen_once(tmp_path)

    kept = _kept().read_text(encoding="utf-8")

    assert '"names"' in kept
    assert "m1.md" not in kept and "other.md" not in kept
