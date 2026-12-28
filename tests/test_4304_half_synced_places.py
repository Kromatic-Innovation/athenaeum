# SPDX-License-Identifier: Apache-2.0
"""A place that stays half synced for days closes no answer (athenaeum#4304)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import answers
from athenaeum.answer_ingest import IngestAnswersReport, ingest_answers
from athenaeum.answer_targets import Places
from athenaeum.cli import main
from athenaeum.config_core import resolve_cache_dir
from athenaeum.gone_merges import archive_gone_merges
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.storage import facade_for
from tests.test_4242_answers_get_applied import _later, _note_block, _resubmitted, _root
from tests.test_ingest_answers_pass_4184 import CONFIG, _pending

ONE = "The rockets one."
DAY = 24
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _run(root: Path) -> IngestAnswersReport:
    """One answer pass, counting first as ``run_answer_pass`` does."""
    report = IngestAnswersReport()
    store = facade_for(root, CONFIG)
    places = Places(store, CONFIG, raw=root / "raw", wiki=root / "wiki")
    places.note_counts(answers.now_iso())
    queue = root / "wiki" / "_pending_questions.md"
    ingest_answers(queue, store, config=CONFIG, report=report, places=places)
    return report


def _notes(root: Path, numbers: range) -> list[Path]:
    paths = [root / "raw" / "sessions" / f"n{n}.md" for n in numbers]
    for path in paths:
        path.write_text("x", encoding="utf-8")
    return paths


def _kept() -> Path:
    [path] = resolve_cache_dir().glob("place-counts-*.json")
    return path


def _queue(wiki: Path) -> str:
    return (wiki / "_pending_questions.md").read_text(encoding="utf-8")


def _half_synced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A store seen full with no answer waiting, then half of raw/ away, and an answer."""
    root, wiki = _root(tmp_path)
    notes = _notes(root, range(20))
    _pending(wiki, [_note_block("").replace("- [x]", "- [ ]")])
    _run(root)
    for note in notes[:10]:
        note.unlink()
    _pending(wiki, [_note_block(ONE)])
    return root, wiki


def test_a_place_once_full_and_half_synced_for_days_closes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _half_synced(tmp_path, monkeypatch)

    for hours in (1, 26, 60, 29 * DAY):
        _later(monkeypatch, hours)
        report = _run(root)
        assert (report.held, report.reingested, report.closed) == (1, 0, [])

    assert "raw holds less than 90% of the 21 files" in _queue(wiki)
    assert _resubmitted(root) == []


def test_the_answer_is_applied_to_the_note_that_arrives_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _half_synced(tmp_path, monkeypatch)
    for hours in (1, 26, 60):
        _later(monkeypatch, hours)
        _run(root)

    _notes(root, range(10))
    note = root / "raw" / "sessions" / "gone.md"
    note.write_text("---\nname: n\n---\nBody.\n", encoding="utf-8")
    _later(monkeypatch, 90)
    report = _run(root)

    assert report.held == 0
    assert ONE in note.read_text(encoding="utf-8")
    assert _resubmitted(root) == []


def test_a_place_that_really_shrank_closes_answers_again_after_thirty_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _wiki = _half_synced(tmp_path, monkeypatch)

    done = []
    for hours in (0, 29 * DAY, 30 * DAY + 1, 31 * DAY + 2):
        _later(monkeypatch, hours)
        done.append(_run(root).reingested)

    assert done == [0, 0, 0, 1]  # the lower count settles, then the usual day


def test_a_first_sighting_from_before_the_counts_were_kept_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    notes = _notes(root, range(20))
    _pending(wiki, [_note_block(ONE)])
    _run(root)
    assert "files raw=21" in _queue(wiki)
    _kept().unlink()  # as an older version left it
    for note in notes[:10]:
        note.unlink()

    done = []
    for hours in (25, 60, 20 * DAY, 33 * DAY, 35 * DAY):
        _later(monkeypatch, hours)
        done.append(_run(root).reingested)

    assert done == [0, 0, 0, 0, 1]


def test_with_nothing_kept_the_first_count_alone_is_enough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, wiki = _root(tmp_path)
    _notes(root, range(20))
    _pending(wiki, [_note_block(ONE)])
    _run(root)
    _kept().unlink()
    _later(monkeypatch, 25)

    assert _run(root).reingested == 1


@pytest.mark.parametrize("kept", ["not json", "[]", '{"x": 3}', "PLACE"])
def test_an_unreadable_record_of_counts_stops_no_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept: str
) -> None:
    root, wiki = _root(tmp_path)
    _pending(wiki, [_note_block(ONE)])
    _run(root)
    if kept == "PLACE":
        kept = json.dumps({str(root / "raw"): {"largest": "many"}})
    _kept().write_text(kept, encoding="utf-8")
    _later(monkeypatch, 25)

    assert _run(root).reingested == 1


def test_the_command_line_pass_counts_with_no_question_waiting(tmp_path: Path) -> None:
    root, _wiki = _root(tmp_path)
    (root / "athenaeum.yaml").write_text(json.dumps(CONFIG), encoding="utf-8")

    assert main(["ingest-answers", "--path", str(root)]) == 0

    assert json.loads(_kept().read_text(encoding="utf-8"))[str(root / "raw")]["largest"] > 0


# --- how the largest count moves ---------------------------------------------


def _largest_after(root: Path, history: list[tuple[float, int]]) -> int:
    """The largest count of raw/ after it held *count* files on each *day*."""
    raw, wiki = root / "raw", root / "wiki"
    for folder in (raw, wiki):
        folder.mkdir(parents=True, exist_ok=True)
    for day, count in history:
        for path in raw.iterdir():
            path.unlink()
        for n in range(count):
            (raw / f"{n}.md").touch()
        places = Places(facade_for(root), {}, raw=raw, wiki=wiki)
        places.note_counts((NOW + timedelta(days=day)).isoformat())
    value: dict[str, Any] = json.loads(_kept().read_text(encoding="utf-8"))
    largest = value[str(raw)]["largest"]
    assert isinstance(largest, int)
    return largest


@pytest.mark.parametrize(
    ("history", "largest"),
    [
        ([(0, 20), (1, 30)], 30),
        ([(0, 20), (1, 10), (30, 10)], 20),
        ([(0, 20), (1, 10), (31, 10)], 10),
        # Within a tenth of the largest it is whole, and the wait starts again.
        ([(0, 20), (1, 10), (20, 18), (21, 10), (40, 10)], 20),
        # Files still arriving: not settled yet.
        ([(0, 40), (1, 10), (20, 20), (40, 20)], 40),
        ([(0, 40), (1, 10), (20, 20), (50, 20)], 20),
        # It empties and fills, as raw/ does: the fullest of the month counts.
        ([(0, 40), (1, 20), (10, 2), (20, 20), (31, 2)], 20),
        ([(0, 40), (1, 20), (31, 2), (61, 2)], 2),
        # A clock that was wrong decides nothing.
        ([(0, 20), (90, 10), (5, 10), (34, 10)], 20),
        ([(0, 20), (-900, 10), (5, 10), (34, 10)], 20),
    ],
)
def test_the_largest_count(tmp_path: Path, history: list[tuple[float, int]], largest: int) -> None:
    assert _largest_after(tmp_path / "k", history) == largest


@pytest.mark.parametrize("part", [False, True])
def test_a_place_that_cannot_be_listed_is_not_counted_as_empty(tmp_path: Path, part: bool) -> None:
    root = tmp_path / "k"
    assert _largest_after(root, [(0, 20)]) == 20
    before = _kept().read_text(encoding="utf-8")
    if part:
        (root / "raw" / "0.md").unlink()
        (root / "raw" / "sub").mkdir()
    locked = root / "raw" / "sub" if part else root / "raw"
    locked.chmod(0o000)
    try:
        places = Places(facade_for(root), {}, raw=root / "raw", wiki=root / "wiki")
        now = (NOW + timedelta(days=1)).isoformat()
        places.note_counts(now)
        assert places.judge("", "it", lambda: "x", now, pages=False)[0] is False
    finally:
        locked.chmod(0o755)

    assert _kept().read_text(encoding="utf-8") == before


# --- merge questions ----------------------------------------------------------


def _sweep(root: Path, day: float) -> int:
    return archive_gone_merges(
        root / "wiki" / "_pending_merges.md",
        raw=root / "raw",
        store=facade_for(root),
        now=NOW + timedelta(days=day),
    )


@pytest.mark.parametrize("remembered", [True, False])
def test_a_merge_question_waits_for_a_half_synced_wiki(tmp_path: Path, remembered: bool) -> None:
    root = tmp_path
    (root / "raw").mkdir()
    (root / "wiki").mkdir()
    pages = [root / "wiki" / f"page{n}.md" for n in range(20)]
    for page in pages:
        page.write_text(f"---\nname: {page.stem}\n---\nbody\n", encoding="utf-8")
    queue = root / "wiki" / "_pending_merges.md"
    write_pending_merge(
        queue,
        merge_target_name="target",
        sources=[str(p) for p in pages[:2]],
        rationale="they overlap",
        draft_merged_body="draft",
        confidence=0.9,
        store=facade_for(root),
    )
    if not remembered:  # the first sighting is all there is, as an older version left it
        pages[0].unlink()
    assert _sweep(root, 0) == 0
    if not remembered:
        _kept().unlink()
    for page in pages[:10]:
        page.unlink(missing_ok=True)

    assert [_sweep(root, day) for day in (1.5, 3, 5, 29)] == [0, 0, 0, 0]
    assert len(parse_pending_merges(queue)) == 1
    assert len(re.findall(r"\*\*Write-back\*\*", queue.read_text("utf-8"))) <= 1

    assert [_sweep(root, day) for day in (34, 35.5)] == [0, 1]
