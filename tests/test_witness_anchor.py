# SPDX-License-Identifier: Apache-2.0
"""Tests for `athenaeum.witness_anchor.run_session_end_anchor` (issue
athenaeum#2156): the SessionEnd anchor step -- anchoring the witness chain
head only, lock-free, bounded to a wall-clock budget, with nothing under
``wiki/`` ever written.

The step delegates to ``athenaeum_witness.Ledger.anchor_head``. Tests that
need to see WHICH methods, timeout and calendars it asks for replace that
method with a recorder, so no test ever reaches a real calendar; the real
``anchor_head`` is only exercised with ``methods`` narrowed to the local
clock. Time is a fake clock injected through ``monotonic=``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import athenaeum_witness
import pytest

from athenaeum import witness_anchor
from athenaeum.receipt_settings import DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS
from tests import witness_helpers


def _seed_turn_line(ledger_dir: Path) -> None:
    witness_helpers.append_line(
        ledger_dir,
        kind="turn",
        hook_version="test",
        session="s1",
        turn=1,
        prompt_id=None,
        prompt_kind="human",
        prompt_digest="sha256:" + "0" * 64,
        raw_digest="sha256:" + "0" * 64,
        prompt_chars=5,
        segments=[],
        channel="interactive",
        resumed=False,
        signals={},
    )


def _anchor_lines(ledger_dir: Path) -> list[Any]:
    return [line for line in witness_helpers.iter_lines(ledger_dir) if line.kind == "anchor"]


class _FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


class _Recorder:
    """Stands in for ``Ledger.anchor_head`` (installed as a plain callable,
    so it is not bound to the ledger); records what it was asked."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, methods: Any = (), *, subject: str | None = None, **kwargs: Any
    ) -> list[Any]:
        self.calls.append({"methods": list(methods), "subject": subject, **kwargs})
        return []


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    rec = _Recorder()
    monkeypatch.setattr(athenaeum_witness.Ledger, "anchor_head", rec)
    return rec


class TestHeadAnchoring:
    def test_anchors_the_head_with_the_local_clock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Real ``anchor_head``, narrowed to the local clock (no network)."""
        ledger_dir = tmp_path / "ledger"
        _seed_turn_line(ledger_dir)
        real = athenaeum_witness.Ledger.anchor_head

        def _local_only(self: Any, methods: Any = (), **kwargs: Any) -> Any:
            assert "local-clock" in methods
            kwargs.pop("calendars", None)
            return real(self, ["local-clock"], **kwargs)

        monkeypatch.setattr(athenaeum_witness.Ledger, "anchor_head", _local_only)

        witness_anchor.run_session_end_anchor(ledger_dir)

        anchors = _anchor_lines(ledger_dir)
        assert len(anchors) == 1
        assert anchors[0].extra["attestation"]["source"] == "local-clock"
        assert anchors[0].extra["attestation"]["status"] == "complete"
        assert anchors[0].extra["subject"].startswith("witness:")

    def test_default_budget_asks_for_both_methods_on_the_head_subject(
        self, tmp_path: Path, recorder: _Recorder
    ) -> None:
        ledger_dir = tmp_path / "ledger"
        _seed_turn_line(ledger_dir)
        head = list(witness_helpers.iter_lines(ledger_dir))[-1]

        witness_anchor.run_session_end_anchor(ledger_dir)

        (call,) = recorder.calls
        assert call["methods"] == ["local-clock", "opentimestamps"]
        assert call["subject"] == f"witness:{head.ledger_id}:{head.seq}"
        assert tuple(call["calendars"]) == tuple(DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS)

    def test_empty_ledger_anchors_nothing(self, tmp_path: Path, recorder: _Recorder) -> None:
        ledger_dir = tmp_path / "ledger"

        witness_anchor.run_session_end_anchor(ledger_dir)

        assert recorder.calls == []
        assert not ledger_dir.exists() or witness_helpers.list_partitions(ledger_dir) == []


class TestNothingUnderWikiIsWritten:
    def test_wiki_tree_is_byte_identical_after_the_anchor_step(
        self, tmp_path: Path, recorder: _Recorder
    ) -> None:
        ledger_dir = tmp_path / "ledger"
        wiki_root = tmp_path / "wiki"
        _seed_turn_line(ledger_dir)
        wiki_root.mkdir()
        (wiki_root / "some-page.md").write_text("decoy content\n", encoding="utf-8")

        def _snapshot() -> dict[str, bytes]:
            return {
                str(p.relative_to(wiki_root)): p.read_bytes()
                for p in sorted(wiki_root.rglob("*"))
                if p.is_file()
            }

        before = _snapshot()
        witness_anchor.run_session_end_anchor(ledger_dir)

        assert _snapshot() == before


class TestBudget:
    def test_no_budget_hands_the_head_to_the_detached_anchor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorder: _Recorder
    ) -> None:
        ledger_dir = tmp_path / "ledger"
        _seed_turn_line(ledger_dir)
        spawned: list[int] = []
        monkeypatch.setattr(
            athenaeum_witness.Ledger,
            "spawn_anchor_if_due",
            lambda self, interval: spawned.append(interval) or False,
        )

        # A non-positive budget: nothing may run in-process.
        witness_anchor.run_session_end_anchor(ledger_dir, budget_seconds=-1.0)

        assert spawned == [1]
        assert recorder.calls == []
        assert _anchor_lines(ledger_dir) == []

    def test_opentimestamps_gets_a_third_of_the_budget_per_calendar(
        self, tmp_path: Path, recorder: _Recorder
    ) -> None:
        ledger_dir = tmp_path / "ledger"
        _seed_turn_line(ledger_dir)
        clock = _FakeClock()

        witness_anchor.run_session_end_anchor(ledger_dir, budget_seconds=10.0, monotonic=clock)

        n_cal = len(DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS)
        assert n_cal == 3
        (call,) = recorder.calls
        assert call["methods"] == ["local-clock", "opentimestamps"]
        assert call["timeout"] == pytest.approx(10.0 / n_cal)
        # Worst case (every calendar timing out) still ends at the deadline.
        assert call["timeout"] * n_cal <= 10.0 + 1e-9

    def test_local_clock_always_anchors_but_opentimestamps_needs_half_a_second_per_call(
        self, tmp_path: Path, recorder: _Recorder
    ) -> None:
        """Remaining budget / 3 calendars >= 0.5s is the cut-off."""
        ledger_dir = tmp_path / "ledger"
        _seed_turn_line(ledger_dir)

        clock = _FakeClock()
        # 1.5s / 3 == 0.5s: exactly fits.
        witness_anchor.run_session_end_anchor(ledger_dir, budget_seconds=1.5, monotonic=clock)
        # 1.4s / 3 < 0.5s: OpenTimestamps would overrun, local clock only.
        witness_anchor.run_session_end_anchor(ledger_dir, budget_seconds=1.4, monotonic=clock)

        fits, too_small = recorder.calls
        assert fits["methods"] == ["local-clock", "opentimestamps"]
        assert fits["timeout"] == pytest.approx(0.5)
        assert too_small["methods"] == ["local-clock"]
        assert "timeout" not in too_small

    def test_budget_already_consumed_before_the_adapter_starts_skips_opentimestamps(
        self, tmp_path: Path, recorder: _Recorder
    ) -> None:
        """The share is read from the clock when the adapter starts, not
        from the budget the call began with."""
        ledger_dir = tmp_path / "ledger"
        _seed_turn_line(ledger_dir)
        reads = {"n": 0}

        def _clock() -> float:
            reads["n"] += 1
            # First read sets the deadline; later reads are 9.5s in.
            return 0.0 if reads["n"] == 1 else 9.5

        witness_anchor.run_session_end_anchor(ledger_dir, budget_seconds=10.0, monotonic=_clock)

        (call,) = recorder.calls
        assert call["methods"] == ["local-clock"]

    def test_a_hung_calendar_never_pushes_past_the_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fake ``anchor_head`` that burns the WHOLE per-call timeout on
        every calendar (its worst case) ends exactly at the deadline."""
        ledger_dir = tmp_path / "ledger"
        _seed_turn_line(ledger_dir)
        clock = _FakeClock()

        def _hanging(self: Any, methods: Any = (), *, timeout: float = 10.0, **kwargs: Any) -> list:
            if "opentimestamps" in methods:
                clock.value += timeout * len(kwargs["calendars"])
            return []

        monkeypatch.setattr(athenaeum_witness.Ledger, "anchor_head", _hanging)

        witness_anchor.run_session_end_anchor(ledger_dir, budget_seconds=10.0, monotonic=clock)

        assert clock.value <= 10.0 + 1e-9
