# SPDX-License-Identifier: Apache-2.0
"""Answers to comparator-raised questions are applied (athenaeum#4158).

Every question here is raised by the real effect layer, answered in
``_pending_questions.md``, and ingested through ``athenaeum ingest-answers``.
The page ids are chosen so that side A sorts AFTER side B: the pair key is
sorted, the question's ``Side A:`` / ``Side B:`` lines are not.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.answers import parse_pending_questions, resolve_by_id
from athenaeum.cli import main
from athenaeum.comparator import (
    CompareOutcome,
    page_from_path,
    record_comparison,
)
from athenaeum.contact_patterns import (
    is_pii_flagged,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import RunLock
from athenaeum.supersession import read_supersession_records
from athenaeum.verdict_effects import apply_verdict_effect, queue_coordinate_batch
from athenaeum.verdicts import lookup_pair, make_pair_key
from tests.ledger_opens import join_lease_threads, lease_threads

_PASSAGES = ["Deploy on Fridays.", "Never deploy on Fridays."]

@pytest.fixture(autouse=True)
def _no_lease_thread_left_running() -> Iterator[None]:
    """A lease this module's commands take is released, and its thread ends, in the test."""
    before = lease_threads()
    yield
    assert join_lease_threads(before=before) == []


@pytest.fixture
def kb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    return root


def _write(kb: Path, name: str, body: str) -> Path:
    path = kb / "wiki" / f"{name}.md"
    path.write_text(f"---\nname: {name}\n---\n\n{body}\n", encoding="utf-8")
    return path


def _pair(kb: Path) -> tuple[Path, Path]:
    """Side A (``zulu``) sorts after side B (``alpha``)."""
    return _write(kb, "zulu-page", _PASSAGES[0]), _write(kb, "alpha-page", _PASSAGES[1])


def _raise(kb: Path, path_a: Path, path_b: Path, outcome: CompareOutcome) -> None:
    apply_verdict_effect(
        page_from_path(path_a),
        page_from_path(path_b),
        outcome,
        store=storage.facade_for(kb),
        path_a=path_a,
        path_b=path_b,
    )


def _principled(kb: Path) -> tuple[Path, Path]:
    a, b = _pair(kb)
    _raise(
        kb,
        a,
        b,
        CompareOutcome(
            verdict="contradiction",
            conflicting_passages=list(_PASSAGES),
            conflict_type="principled",
        ),
    )
    return a, b


def _direction(kb: Path) -> tuple[Path, Path]:
    a, b = _pair(kb)
    _raise(kb, a, b, CompareOutcome(verdict="specialization", separator=["scope"]))
    return a, b


def _pending(kb: Path) -> Path:
    return kb / "wiki" / "_pending_questions.md"


def _answer(kb: Path, answer: str) -> None:
    [pq] = [p for p in parse_pending_questions(_pending(kb)) if not p.answered]
    assert resolve_by_id(_pending(kb), pq.id, answer)["ok"]


def _ingest(kb: Path, capsys: pytest.CaptureFixture[str]) -> str:
    assert main(["ingest-answers", "--path", str(kb)]) == 0
    return capsys.readouterr().out


def _archive(kb: Path) -> str:
    path = kb / "wiki" / "_pending_questions_archive.md"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _meta(path: Path) -> dict:
    meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
    return meta


def _verdict(kb: Path):
    return lookup_pair(storage.facade_for(kb), make_pair_key("zulu-page", "alpha-page"))


def _assert_archived_without_hold(kb: Path) -> None:
    assert parse_pending_questions(_pending(kb)) == []
    assert "no source ref resolved" not in _archive(kb)
    assert "**Write-back**:" in _archive(kb)


def _recompare(kb: Path, path_a: Path, path_b: Path) -> dict:
    store = storage.facade_for(kb)
    with RunLock(kb) as lock:
        return record_comparison(
            store,
            page_from_path(path_a),
            page_from_path(path_b),
            client=None,
            lock=lock,
        )


@pytest.mark.parametrize("answer", ["No conflict", "not_a_conflict because both hold"])
def test_no_conflict_records_a_verdict_and_stops_the_pair_being_raised_again(
    kb: Path, capsys: pytest.CaptureFixture[str], answer: str
) -> None:
    a, b = _principled(kb)
    assert _meta(a)["contradictions_detected"] is True
    _answer(kb, answer)

    out = _ingest(kb, capsys)

    _assert_archived_without_hold(kb)
    assert "1 comparator ruling(s) applied" in out
    assert _verdict(kb).verdict == "distinct"
    for page in (a, b):
        assert "contradictions_detected" not in _meta(page)
        assert _meta(page).get("status") != "contradiction-flagged"
    assert _recompare(kb, a, b)["skipped"] == "fresh"


def test_a_no_conflict_ruling_lapses_when_a_page_changes(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _principled(kb)
    _answer(kb, "no conflict")
    _ingest(kb, capsys)
    assert _recompare(kb, a, b)["skipped"] == "fresh"

    a.write_text(a.read_text(encoding="utf-8") + "A new rule.\n", encoding="utf-8")

    assert _recompare(kb, a, b)["skipped"] != "fresh"


@pytest.mark.parametrize(
    ("answer", "loser", "winner"),
    [("A supersedes B", "alpha-page", "zulu-page"), ("B supersedes A.", "zulu-page", "alpha-page")],
)
def test_supersedes_answer_retires_the_named_side(
    kb: Path,
    capsys: pytest.CaptureFixture[str],
    answer: str,
    loser: str,
    winner: str,
) -> None:
    _principled(kb)
    _answer(kb, answer)

    _ingest(kb, capsys)

    _assert_archived_without_hold(kb)
    loser_meta = _meta(kb / "wiki" / f"{loser}.md")
    assert loser_meta["superseded_by"] == winner
    assert loser_meta["superseded_claim"] == _PASSAGES
    assert "superseded_by" not in _meta(kb / "wiki" / f"{winner}.md")
    assert _verdict(kb).verdict == "contradiction"
    assert _verdict(kb).decided_by.startswith("human:")


@pytest.mark.parametrize(
    ("answer", "specific", "general"),
    [("A", "zulu-page", "alpha-page"), ("Side B is more specific", "alpha-page", "zulu-page")],
)
def test_direction_answer_writes_refines_on_the_specific_side(
    kb: Path,
    capsys: pytest.CaptureFixture[str],
    answer: str,
    specific: str,
    general: str,
) -> None:
    _direction(kb)
    _answer(kb, answer)

    _ingest(kb, capsys)

    _assert_archived_without_hold(kb)
    assert _meta(kb / "wiki" / f"{specific}.md")["refines"] == [general]
    assert "refines" not in _meta(kb / "wiki" / f"{general}.md")
    assert _verdict(kb).verdict == "specialization"


@pytest.mark.parametrize(
    "answer",
    ["Keep a note that both apply", "A supersedes B only for contractors", "A, but not sure"],
)
@pytest.mark.parametrize("raiser", [_principled, _direction])
def test_prose_that_merely_starts_like_an_answer_edits_nothing(
    kb: Path, capsys: pytest.CaptureFixture[str], raiser, answer: str
) -> None:
    a, b = raiser(kb)
    before = a.read_bytes(), b.read_bytes()
    _answer(kb, answer)

    out = _ingest(kb, capsys)

    assert (a.read_bytes(), b.read_bytes()) == before
    assert "1 could not be applied" in out


def test_another_pairs_flag_does_not_reopen_a_ruling(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _principled(kb)
    c = _write(kb, "mike-page", "Deploy on Mondays.")
    outcome = CompareOutcome(
        verdict="contradiction",
        conflicting_passages=[_PASSAGES[0], "Deploy on Mondays."],
        conflict_type="principled",
    )
    _raise(kb, a, c, outcome)
    [ab, ac] = parse_pending_questions(_pending(kb))
    assert resolve_by_id(_pending(kb), ab.id, "no conflict")["ok"]
    _ingest(kb, capsys)
    assert _meta(a)["contradictions_detected"] is True  # A-C is still open
    assert _recompare(kb, a, b)["skipped"] == "fresh"

    assert resolve_by_id(_pending(kb), ac.id, "no conflict")["ok"]
    _ingest(kb, capsys)

    assert "contradictions_detected" not in _meta(a)
    assert _recompare(kb, a, b)["skipped"] == "fresh"


def test_an_unreadable_answer_is_held_with_the_accepted_answers(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _principled(kb)
    before = a.read_text(encoding="utf-8"), b.read_text(encoding="utf-8")
    _answer(kb, "hmm, not sure")
    _ingest(kb, capsys)  # athenaeum#4242: asked again once, in the accepted words
    _answer(kb, "hmm, not sure")

    out = _ingest(kb, capsys)

    assert (a.read_text(encoding="utf-8"), b.read_text(encoding="utf-8")) == before
    held = _pending(kb).read_text(encoding="utf-8")
    assert "A supersedes B" in held.split("**Write-back**: held")[1]
    assert "1 could not be applied" in out
    again = _ingest(kb, capsys)
    assert _pending(kb).read_text(encoding="utf-8") == held
    assert "1 could not be applied" in again


def _stamp_held(kb: Path) -> None:
    """The block as a pre-athenaeum#4158 run left it."""
    path = _pending(kb)
    path.write_text(
        path.read_text(encoding="utf-8").rstrip("\n")
        + "\n\n**Write-back**: held — no source ref resolved (comparator:x) as of "
        '2026-01-01T00:00:00+00:00; restore the source or change "held" to "waived" '
        "to archive without a write\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("raiser", [_principled, _direction])
def test_a_block_already_held_is_applied_on_the_next_run(
    kb: Path, capsys: pytest.CaptureFixture[str], raiser
) -> None:
    raiser(kb)
    _answer(kb, "no conflict")
    _stamp_held(kb)

    _ingest(kb, capsys)

    _assert_archived_without_hold(kb)


def test_a_held_block_that_still_cannot_be_applied_says_why(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, _b = _principled(kb)
    _answer(kb, "A supersedes B")
    _stamp_held(kb)
    a.unlink()

    out = _ingest(kb, capsys)

    text = _pending(kb).read_text(encoding="utf-8")
    assert "no source ref resolved" not in text
    assert "zulu-page" in text.split("**Write-back**: held")[1]
    assert "1 could not be applied" in out


def test_no_conflict_on_a_pair_that_was_since_folded_is_archived(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, _b = _principled(kb)
    _answer(kb, "no conflict")
    a.unlink()

    _ingest(kb, capsys)

    _assert_archived_without_hold(kb)


def _coordinate(kb: Path) -> None:
    member = {
        "pair_key": "alpha-page+zulu-page",
        "conflict_type": "ambiguous",
        "request": {
            "question": "Do these differ by scope?",
            "dimensions": ["scope"],
            "sides": {
                "a": {"id": "zulu-page", "title": "zulu"},
                "b": {"id": "alpha-page", "title": "alpha"},
            },
        },
    }
    queue_coordinate_batch([member], store=storage.facade_for(kb), config=None)


@pytest.mark.parametrize("legacy_held", [False, True])
@pytest.mark.parametrize(
    "answer",
    [
        "Coordinate(s) recorded. Re-compare: alpha-page+zulu-page: distinct",
        "dismissed (out of scope); no coordinate written",
    ],
)
def test_an_answered_coordinate_block_is_archived(
    kb: Path, capsys: pytest.CaptureFixture[str], answer: str, legacy_held: bool
) -> None:
    _coordinate(kb)
    _answer(kb, answer)
    if legacy_held:
        _stamp_held(kb)

    out = _ingest(kb, capsys)

    _assert_archived_without_hold(kb)
    assert "1 coordinate block(s) archived" in out


def test_a_hand_ticked_coordinate_block_is_not_archived_as_applied(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _coordinate(kb)
    _answer(kb, "yes they differ")

    out = _ingest(kb, capsys)

    text = _pending(kb).read_text(encoding="utf-8")
    assert "no source ref resolved" not in text
    assert "decisions answer" in text.split("**Write-back**: held")[1]
    assert "1 could not be applied" in out


def test_a_question_with_no_applier_is_refused_when_raised(kb: Path) -> None:
    from athenaeum.verdict_effects import _queue

    for ref in ("some-file.md", "comparator:only-one-id"):
        with pytest.raises(ValueError):
            _queue(
                storage.facade_for(kb),
                config=None,
                entity_name="x",
                conflict_type="principled",
                raw_ref=ref,
                description="d",
            )
    assert not _pending(kb).exists()


def _assert_held_without_writes(
    kb: Path, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    pages = sorted((kb / "wiki").glob("*-page.md"))
    before = [page.read_bytes() for page in pages]
    ledger_before = _verdict(kb)

    out = _ingest(kb, capsys)

    assert [page.read_bytes() for page in pages] == before
    assert _verdict(kb) == ledger_before
    assert read_supersession_records(storage.facade_for(kb)) == []
    assert reason in _pending(kb).read_text(encoding="utf-8").split("**Write-back**: held")[1]
    assert "1 could not be applied" in out


@pytest.mark.parametrize("legacy_held", [False, True])
@pytest.mark.parametrize("answer", ["A supersedes B", "B supersedes A", "no conflict"])
def test_an_answer_is_not_applied_to_a_page_that_has_changed(
    kb: Path, capsys: pytest.CaptureFixture[str], answer: str, legacy_held: bool
) -> None:
    _principled(kb)
    _answer(kb, answer)
    if legacy_held:
        _stamp_held(kb)
    _write(kb, "alpha-page", "Deploys are now decided case by case.")

    _assert_held_without_writes(kb, capsys, "page changed since the question was raised")


@pytest.mark.parametrize(
    ("raiser", "answer"),
    [
        (_principled, "A supersedes B\nbut do not retire anything yet"),
        (_principled, "no conflict\nactually, wait"),
        (_direction, "A\nnot sure"),
    ],
)
def test_a_second_line_holds_an_answer_that_would_write(
    kb: Path, capsys: pytest.CaptureFixture[str], raiser, answer: str
) -> None:
    raiser(kb)
    _answer(kb, answer)
    _ingest(kb, capsys)  # athenaeum#4242: asked again once
    _answer(kb, answer)

    _assert_held_without_writes(kb, capsys, "one line only")


@pytest.mark.parametrize("answer", ["A refines A", "B refines B."])
def test_a_side_cannot_refine_itself(
    kb: Path, capsys: pytest.CaptureFixture[str], answer: str
) -> None:
    _direction(kb)
    _answer(kb, answer)
    _ingest(kb, capsys)  # athenaeum#4242: asked again once
    _answer(kb, answer)

    _assert_held_without_writes(kb, capsys, "not one this question accepts")


@pytest.mark.parametrize(
    ("raiser", "answer"),
    [(_principled, "A supersedes B"), (_principled, "no conflict"), (_direction, "A")],
)
def test_a_ruling_on_a_pii_flagged_page_writes_nothing(
    kb: Path, capsys: pytest.CaptureFixture[str], raiser, answer: str
) -> None:
    a, _b = raiser(kb)
    _answer(kb, answer)
    a.write_text(a.read_text(encoding="utf-8").replace("---\n", "---\npii: true\n", 1), "utf-8")
    assert is_pii_flagged(_meta(a))

    _assert_held_without_writes(kb, capsys, "pii-flagged")


def test_each_applied_legacy_ruling_is_listed(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _principled(kb)
    [pq] = parse_pending_questions(_pending(kb))
    _answer(kb, "A supersedes B")
    _stamp_held(kb)

    out = _ingest(kb, capsys)

    [line] = [ln for ln in out.splitlines() if ln.startswith("  - applied ")]
    assert pq.id in line
    assert "zulu-page supersedes alpha-page" in line
