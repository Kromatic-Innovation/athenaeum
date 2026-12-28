# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#3540: a supported way to release or discard any quarantine record."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.decision_answers import (
    apply_decision_answers,
    current_fingerprints,
    write_decision_answer,
)
from athenaeum.models import RawFile
from athenaeum.quarantine import (
    list_pending_quarantine,
    read_quarantine_ledger,
)
from tests.test_quarantine_retry_2075 import _legacy_park

_OPENER: list = []


@pytest.fixture(autouse=True)
def _store_opener(open_test_store):
    """Make the fixture's opener reachable from ``_kstore`` (and close its stores at teardown)."""
    _OPENER[:] = [open_test_store]
    try:
        yield
    finally:
        _OPENER.clear()


def _kstore(directory: Path) -> Any:
    """The real store over the knowledge root that holds *directory* (``wiki`` or ``raw``)
    (athenaeum#3919)."""
    return _OPENER[0](directory.parent)



_NAME = "20240407T120000Z-aaaaaaaa.md"
_ATTEMPTS = [
    {"attempt": 1, "at": "2026-11-01T00:00:00Z", "bound": "wall_clock", "detail": "d"},
    {"attempt": 2, "at": "2026-11-08T00:00:00Z", "bound": "wall_clock", "detail": "d"},
]


def _scheduled(tmp_path: Path, content_reader) -> dict:
    return _legacy_park(
        tmp_path, _NAME, "wall_clock", attempts=_ATTEMPTS, content_reader=content_reader
    )


def _held(tmp_path: Path, rec: dict) -> Path:
    return tmp_path / "wiki" / rec["quarantine_path"]


class TestReleaseCli:
    def test_dry_run_by_default_then_apply_releases_scheduled_record(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], content_reader
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        argv = ["quarantine", "release", "--id", rec["id"], "--path", str(tmp_path)]
        assert main(argv) == 0
        out = capsys.readouterr().out
        assert "DRY RUN" in out and "retry schedule" in out
        assert _held(tmp_path, rec).exists()
        assert [r["id"] for r in list_pending_quarantine(_kstore(tmp_path / "wiki"))] == [rec["id"]]

        assert main([*argv, "--apply"]) == 0
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []
        assert (tmp_path / "raw" / "retros" / _NAME).exists()
        assert not _held(tmp_path, rec).exists()

    def test_releases_legacy_record_too(self, tmp_path: Path, content_reader) -> None:
        rec = _legacy_park(tmp_path, _NAME, "bytes", content_reader=content_reader)
        argv = ["quarantine", "release", "--id", rec["id"], "--path", str(tmp_path), "--apply"]
        assert main(argv) == 0
        assert (tmp_path / "raw" / "retros" / _NAME).exists()

    def test_unknown_id_and_missing_id_fail(self, tmp_path: Path, content_reader) -> None:
        _scheduled(tmp_path, content_reader)
        assert main(["quarantine", "release", "--id", "nope", "--path", str(tmp_path)]) == 1
        assert main(["quarantine", "release", "--path", str(tmp_path)]) == 2

    def test_file_already_deleted_closes_record_with_warning(
        self, tmp_path: Path, content_reader, caplog: pytest.LogCaptureFixture
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        _held(tmp_path, rec).unlink()
        argv = ["quarantine", "release", "--id", rec["id"], "--path", str(tmp_path), "--apply"]
        with caplog.at_level("WARNING"):
            assert main(argv) == 0
        assert any("missing on disk" in r.message for r in caplog.records)
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []
        assert not (tmp_path / "raw" / "retros" / _NAME).exists()


class TestFreshAttemptCount:
    def test_released_file_reenters_with_no_attempt_history(
        self, tmp_path: Path, content_reader
    ) -> None:
        """A release leaves no per-file attempt state: the stuck-bound counter is
        dropped when a file is parked, so the next violation is attempt 1 and a
        later quarantine of the same file carries no inherited history."""
        from athenaeum.run_bookkeeping import _record_bound_violation

        rec = _scheduled(tmp_path, content_reader)
        assert rec["attempts"]
        assert main(
            ["quarantine", "release", "--id", rec["id"], "--path", str(tmp_path), "--apply"]
        ) == 0
        path = tmp_path / "raw" / "retros" / _NAME
        assert path.exists()
        raw = RawFile(
            path=path, source="retros", timestamp=_NAME[:16], uuid8=_NAME[17:25],
            reader=content_reader,
        )  # fmt: skip
        ledger: dict = {}
        out = _record_bound_violation(
            ledger, raw, bound="llm_calls", detail="d", threshold=3, max_attempts=3,
            retry_delays_days=[0, 1, 2], used=9.0, limit=5.0,
        )  # fmt: skip
        assert out is None
        entry = ledger[raw.ref]
        assert entry["violations"] == 1
        assert [h["attempt"] for h in entry["history"]] == [1]
        # Nothing pending carries the old attempts list.
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []


class TestRequeueSkipReason:
    def test_skipped_rows_say_why(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], content_reader
    ) -> None:
        _scheduled(tmp_path, content_reader)
        assert main(["quarantine", "requeue", "--path", str(tmp_path)]) == 0
        out = capsys.readouterr().out
        assert "has retry history; use `quarantine release`" in out


def _store(root: Path):
    """The store of the knowledge root *root* (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


def _shown(tmp_path: Path, rec: dict) -> str:
    # quarantine is authority-routed: an answer must echo the shown fingerprint.
    return min(current_fingerprints(_store(tmp_path), "quarantine", rec["id"]), default="")


def _answer(tmp_path: Path, rec: dict, verdict: str) -> object:
    write_decision_answer(
        _store(tmp_path),
        decision_id=rec["id"],
        decision_type="quarantine",
        verdict=verdict,
        shown_fingerprint=_shown(tmp_path, rec),
    )
    return apply_decision_answers(_store(tmp_path))


class TestAnswerApplier:
    def test_release_verdict_moves_file_back_and_clears_decision(
        self, tmp_path: Path, content_reader
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        report = _answer(tmp_path, rec, "release")
        assert report.applied == 1  # type: ignore[attr-defined]
        assert (tmp_path / "raw" / "retros" / _NAME).exists()
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []

    def test_discard_verdict_deletes_file_and_closes_record(
        self, tmp_path: Path, content_reader
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        report = _answer(tmp_path, rec, "discard")
        assert report.applied == 1  # type: ignore[attr-defined]
        assert not _held(tmp_path, rec).exists()
        assert not (tmp_path / "raw" / "retros" / _NAME).exists()
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []
        ledger = read_quarantine_ledger(_kstore(tmp_path / "wiki"))
        closing = [r for r in ledger if r["kind"] == "release"]
        assert closing and closing[-1]["disposition"] == "discarded"

    def test_a_discard_queued_in_a_surface_is_answered_there(
        self, tmp_path: Path, content_reader
    ) -> None:
        """athenaeum#3919: the surface's folder was handed on where the store is expected."""
        rec = _scheduled(tmp_path, content_reader)
        surface = tmp_path / "excluded"
        surface.mkdir(exist_ok=True)
        for entry in list((tmp_path / "wiki").iterdir()):
            entry.rename(surface / entry.name)
        held = surface / rec["quarantine_path"]
        assert held.exists()
        store = _kstore(tmp_path / "wiki")
        shown = min(current_fingerprints(store, "quarantine", rec["id"], location="excluded"))
        write_decision_answer(
            store,
            decision_id=rec["id"],
            decision_type="quarantine",
            verdict="discard",
            shown_fingerprint=shown,
            location="excluded",
        )
        report = apply_decision_answers(store, location="excluded")
        assert report.applied == 1
        assert not held.exists()
        assert list_pending_quarantine(store, location="excluded") == []

    def test_discard_of_already_deleted_file_still_closes(
        self, tmp_path: Path, content_reader
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        _held(tmp_path, rec).unlink()
        assert _answer(tmp_path, rec, "discard").applied == 1  # type: ignore[attr-defined]
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []

    def test_legacy_approve_alias_releases_and_reject_leaves_pending(
        self, tmp_path: Path, content_reader
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        _answer(tmp_path, rec, "reject")
        assert [r["id"] for r in list_pending_quarantine(_kstore(tmp_path / "wiki"))] == [rec["id"]]
        assert _held(tmp_path, rec).exists()
        _answer(tmp_path, rec, "approve")
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []

    def test_decisions_answer_cli_accepts_quarantine(
        self, tmp_path: Path, content_reader, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        rc = main(
            [
                "decisions", "answer", "--path", str(tmp_path), "--type", "quarantine",
                "--id", rec["id"], "--answer", json.dumps({"verdict": "release"}),
                "--shown-fingerprint", _shown(tmp_path, rec),
            ]
        )  # fmt: skip
        out = capsys.readouterr()
        assert rc == 0, out.err + out.out
        assert "no inbound applier" not in out.err + out.out


class TestRejectAndStorageErrors:
    def test_reject_records_no_answered_event_across_walks(
        self, tmp_path: Path, content_reader
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        first = _answer(tmp_path, rec, "reject")
        second = apply_decision_answers(_store(tmp_path))
        assert first.applied == 0 and second.applied == 0  # type: ignore[attr-defined]
        events = tmp_path / "wiki" / "_decision_budget_events.jsonl"
        text = events.read_text() if events.exists() else ""
        assert text.count(rec["id"]) == 0
        # Positive control: a real release records exactly one answered event,
        # however many times the walk runs afterwards.
        _answer(tmp_path, rec, "release")
        apply_decision_answers(_store(tmp_path))
        assert events.read_text().count(rec["id"]) == 1
        assert list_pending_quarantine(_kstore(tmp_path / "wiki")) == []

    def test_destination_conflict_fails_one_answer_not_the_walk(
        self, tmp_path: Path, content_reader
    ) -> None:
        rec = _scheduled(tmp_path, content_reader)
        # Occupy the release destination so the move is refused.
        (tmp_path / "raw" / "retros" / _NAME).write_text("occupied", encoding="utf-8")
        report = _answer(tmp_path, rec, "release")
        assert report.applied == 0  # type: ignore[attr-defined]
        assert report.outcomes[0].error_code == "storage_error"  # type: ignore[attr-defined]
        assert [r["id"] for r in list_pending_quarantine(_kstore(tmp_path / "wiki"))] == [rec["id"]]
