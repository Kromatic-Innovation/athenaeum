# SPDX-License-Identifier: Apache-2.0
"""A triggered ingest compiles the backlog first and stops at its deadline.

One real tick (a single-user store, about 28,000 pages, 1,332 raw files
waiting, a 45-minute limit) ran 66 minutes, compiled nothing from the backlog
and exited 3. Three faults, each reproduced here on a fake clock:

- The entity tier's window was counted from the moment the deadline was armed,
  and the wiki scans ran ahead of it. They took longer than that window, so the
  entity tier deferred every file with ``reason=entity-share`` while a third of
  the run was still ahead.
- Signal mining had no check on the run deadline inside its loop. It started
  before the deadline and ran 28 minutes past it without a log line.
- Every scan re-ran on every tick.

All model calls are faked; nothing here sleeps or touches the network.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import athenaeum.librarian as librarian
from athenaeum.librarian import (
    EXIT_GRACEFUL_PARTIAL,
    EXIT_LIBRARIAN_REFUSAL,
    run,
)
from athenaeum.name_collisions import resolve_name_collisions
from athenaeum.progress import DeadlineWatch
from athenaeum.run_settings import (
    resolve_maintenance_scan_interval_hours,
    resolve_pre_entity_runtime_share,
)
from athenaeum.run_summary_log import last_phase_pass, read_run_summary_history
from athenaeum.signal_mining import ShapeKey
from athenaeum.spend import RUN_TYPE_LIBRARIAN_TRIGGERED
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)
from tests.test_librarian_deadline import _porcelain, _seed_knowledge_root
from tests.test_name_collisions_1170 import _wiki_store, _write_page

SCANS = ("name-collisions", "qualified-names", "wiki-dedup")


class _Clock:
    """A monotonic clock that only the faked work advances."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class _Harness:
    """A temp store whose phases cost fake seconds and record when they ran."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, n_files: int) -> None:
        self.root = _seed_knowledge_root(tmp_path, n_files=n_files)
        self.monkeypatch = monkeypatch
        self.clock = _Clock()
        self.events: list[str] = []
        self.mined: list[str] = []
        self.overrides: dict[str, Any] = {}
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)
        monkeypatch.delenv("ATHENAEUM_ENTITY_RUNTIME_SHARE", raising=False)
        monkeypatch.setenv("ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS", "999999")
        monkeypatch.setattr("athenaeum.librarian.time.monotonic", self.clock.monotonic)
        load = librarian.load_config

        def _load(root: Any) -> dict[str, Any]:
            config = dict(load(root))
            config["librarian"] = {**(config.get("librarian") or {}), **self.overrides}
            return config

        monkeypatch.setattr(librarian, "load_config", _load)
        self.scans(name_collisions=0.0, qualified_names=0.0, wiki_dedup=0.0)
        self.entity(per_file=0.0)

    def phase_cost(self, phase_fn: str, secs: float) -> None:
        """Make the phase function *phase_fn* take *secs* before doing its work."""
        real = getattr(librarian, phase_fn)

        def _costly(ctx: Any) -> Any:
            self.clock.now += secs
            return real(ctx)

        self.monkeypatch.setattr(librarian, phase_fn, _costly)

    def entity(self, *, per_file: float) -> None:
        wiki = self.root / "wiki"
        state = {"n": 0}

        def _process_one(raw: Any, *_a: Any, **_k: Any) -> Any:
            from types import SimpleNamespace

            state["n"] += 1
            self.events.append("entity")
            self.clock.now += per_file
            page = wiki / f"entity-{state['n']}.md"
            page.write_text(f"# Entity {state['n']}\nfrom {raw.ref}\n", encoding="utf-8")
            return SimpleNamespace(created=[page.name], updated=[], escalated=[], skipped=[])

        self.monkeypatch.setattr("athenaeum.librarian.process_one", _process_one)

    def scans(self, *, name_collisions: float, qualified_names: float, wiki_dedup: float) -> None:
        """Fake the three wiki scans: each costs its seconds and finds nothing."""

        def _collisions(*_a: Any, **_k: Any) -> dict[str, int]:
            self.events.append("name-collisions")
            self.clock.now += name_collisions
            return {"collisions": 0, "queued": 0}

        def _qualified(*_a: Any, **_k: Any) -> dict[str, int]:
            self.events.append("qualified-names")
            self.clock.now += qualified_names
            return {"splits": 0, "queued": 0}

        def _dedup(*_a: Any, **_k: Any) -> list:
            # As measured: the pass ran past its own share of the limit.
            self.events.append("wiki-dedup")
            self.clock.now += wiki_dedup
            return []

        self.monkeypatch.setattr("athenaeum.name_collisions.resolve_name_collisions", _collisions)
        self.monkeypatch.setattr(
            "athenaeum.name_structure.propose_qualified_name_merges", _qualified
        )
        self.monkeypatch.setattr("athenaeum.wiki_dedupe.propose_wiki_page_merges", _dedup)

    def signal_mining(self, *, entries: int, per_entry: float) -> None:
        """Turn signal mining on over *entries* ledger rows of *per_entry* seconds each."""
        self.monkeypatch.setenv("ATHENAEUM_SIGNAL_MINING_ENABLED", "1")
        self.monkeypatch.setenv("ATHENAEUM_DIMENSION_PROPOSALS_ENABLED", "1")
        rows = [{"pair": f"a{i}+b{i}", "missing": ["place"], "at": ""} for i in range(entries)]
        self.monkeypatch.setattr("athenaeum.signal_mining.list_by_verdict", lambda *_a, **_k: rows)

        def _key(entry: dict[str, Any], **_k: Any) -> ShapeKey:
            self.mined.append(entry["pair"])
            self.clock.now += per_entry
            return ShapeKey(
                verdict_type="underdetermined",
                missing_dimensions=("place",),
                memory_classes=(None, None),
                scopes=(None, None),
            )

        self.monkeypatch.setattr("athenaeum.signal_mining.shape_key_for_entry", _key)

    def run(self, *, max_runtime: int, triggered: bool = True, **kwargs: Any) -> int:
        self.stats: dict[str, Any] = {}
        return run(
            raw_store=_store_over(self.root),
            wiki_store=_store_over(self.root),
            store=_store_over(self.root),
            max_api_calls=kwargs.pop("max_api_calls", 100),
            max_runtime=max_runtime,
            out_run_stats=self.stats,
            run_type=RUN_TYPE_LIBRARIAN_TRIGGERED if triggered else None,
            **kwargs,
        )

    def compiled(self) -> int:
        return len(list((self.root / "wiki").glob("entity-*.md")))

    def last_phases(self) -> dict[str, dict[str, Any]]:
        return read_run_summary_history()[-1]["phases"]


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Harness:
    return _Harness(tmp_path, monkeypatch, n_files=3)


# ---------------------------------------------------------------------------
# End to end: the measured tick, on a fake clock
# ---------------------------------------------------------------------------


def test_measured_tick_compiles_the_backlog_and_stops_at_its_deadline(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """The phase costs of the real tick (wall seconds), a 45-minute limit, files waiting.

    Before: the scans ran first and took 1,587s, past the entity tier's
    1,620s-from-arming window once the earlier phases were counted, so it
    compiled 0 files (exit 3); signal mining then ran all 28 minutes.
    """
    limit = 2700
    harness.phase_cost("_run_git_vcs_io", 22.0)  # before the deadline is armed
    harness.phase_cost("_run_shape_rule_phase", 36.0)
    harness.phase_cost("_run_intake_audit_phase", 5.0)
    harness.phase_cost("_run_correction_phase", 131.0)
    harness.scans(name_collisions=360.0, qualified_names=91.0, wiki_dedup=1136.0)
    harness.entity(per_file=200.0)
    harness.phase_cost("_run_auto_memory_phase", 126.0)
    harness.phase_cost("_run_page_recompile_phase", 178.0)
    harness.signal_mining(entries=28, per_entry=60.0)  # 1,680s if nothing stops it
    harness.phase_cost("_run_finalize_phase", 99.0)

    with caplog.at_level(logging.INFO):
        rc = harness.run(max_runtime=limit)

    # The backlog is compiled, and before any scan runs.
    assert harness.compiled() == 3
    assert harness.events.index("name-collisions") > max(
        i for i, event in enumerate(harness.events) if event == "entity"
    )
    # Signal mining started inside the limit and stopped at the deadline.
    assert 0 < len(harness.mined) < 28
    assert harness.last_phases()["signal-mining"]["reason"] == "deadline"
    # Whole run: the limit, plus the 22s before it was armed, one unit of the
    # work in hand at the deadline (60s) and finalize (99s).
    assert harness.clock.now <= limit + 22.0 + 60.0 + 99.0
    # Stopped at the deadline having compiled: a graceful partial, not a refusal.
    assert rc == EXIT_GRACEFUL_PARTIAL
    assert "finalize" in harness.stats["phase_durations"]
    assert "librarian-run-degraded" not in caplog.text
    assert _porcelain(harness.root) == ""


# ---------------------------------------------------------------------------
# (a) the run deadline is a deadline for the whole run
# ---------------------------------------------------------------------------


def test_signal_mining_stops_at_the_run_deadline_and_logs_each_minute(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.signal_mining(entries=40, per_entry=30.0)  # 1,200s against a 300s limit

    with caplog.at_level(logging.INFO):
        rc = harness.run(max_runtime=300)

    assert len(harness.mined) == 10, "stops at the first entry past the deadline"
    assert harness.clock.now <= 300 + 30.0
    assert rc == EXIT_GRACEFUL_PARTIAL
    ticks = [
        record.getMessage()
        for record in caplog.records
        if "librarian-heartbeat phase=signal-mining status=tick" in record.getMessage()
    ]
    assert len(ticks) >= 300 // 60, "one progress line a minute while it works"
    # A partial count is not evidence: nothing is drafted from it.
    assert harness.last_phases()["signal-mining"] == {"secs": 300.0, "reason": "deadline"}


def test_no_phase_starts_after_a_late_phase_passes_the_deadline(harness: _Harness) -> None:
    """A phase after the compile that ends past the deadline ends the run's work."""
    harness.phase_cost("_run_page_recompile_phase", 5000.0)
    harness.signal_mining(entries=5, per_entry=1.0)

    rc = harness.run(max_runtime=1000)

    assert harness.mined == [], "signal mining must not start after the deadline"
    assert harness.last_phases()["signal-mining"]["reason"] == "skipped-deadline"
    assert harness.compiled() == 3
    assert rc == EXIT_GRACEFUL_PARTIAL
    assert "finalize" in harness.stats["phase_durations"]


def test_scans_do_not_start_after_the_deadline(harness: _Harness) -> None:
    """The entity tier used the whole limit: the scans are skipped, and say so."""
    harness.entity(per_file=1100.0)

    rc = harness.run(max_runtime=1000)

    assert rc == EXIT_GRACEFUL_PARTIAL
    assert not set(harness.events) & set(SCANS)
    assert {harness.last_phases()[scan]["reason"] for scan in SCANS} == {"skipped-deadline"}


def test_name_collision_scan_stops_between_collisions(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    for name in ("Acme", "Bolt", "Cask"):
        slug = name.lower()
        _write_page(wiki, f"{slug}.md", uid=f"{slug}-1", name=name, type_="company", body="One.")
        _write_page(wiki, f"{slug}-dup.md", uid=f"{slug}-2", name=name, type_="company", body="")
    asked = {"n": 0}

    def _stop_after_one() -> bool:
        asked["n"] += 1
        return asked["n"] > 1

    counts = resolve_name_collisions(
        _wiki_store(wiki), auto_merge=False, dry_run=False, should_stop=_stop_after_one
    )

    assert counts["collisions"] == 3
    assert counts["not_reached"] == 2
    assert counts["queued"] == 1


def test_deadline_watch_reports_the_deadline_once_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr("athenaeum.progress.time.monotonic", clock.monotonic)
    stop = DeadlineWatch("some-phase", deadline=100.0)

    assert stop() is False
    clock.now = 100.0
    assert stop() is True
    assert stop.stopped is True
    clock.now = 0.0
    assert stop() is True, "a stopped watch stays stopped"
    assert DeadlineWatch("no-deadline", deadline=None)() is False


# ---------------------------------------------------------------------------
# (b) compiling the backlog comes first
# ---------------------------------------------------------------------------


def test_entity_tier_runs_before_the_wiki_scans(harness: _Harness) -> None:
    rc = harness.run(max_runtime=1000)

    assert rc == 0
    assert harness.events == ["entity", "entity", "entity", *SCANS]


def test_entity_tier_keeps_a_share_of_what_is_left_when_it_starts(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """A phase ahead of the entity tier overran past the whole entity window.

    The window used to be counted from the arming of the deadline (600s of
    1,000s), so starting at 700s meant no file was claimed and the run refused
    (exit 3) with 300s unspent.
    """
    harness.phase_cost("_run_store_intake_phase", 700.0)
    harness.entity(per_file=50.0)

    with caplog.at_level(logging.INFO):
        rc = harness.run(max_runtime=1000)

    assert harness.compiled() == 3
    assert rc == 0
    assert rc != EXIT_LIBRARIAN_REFUSAL
    assert "librarian-run-degraded" not in caplog.text


def test_a_real_limit_still_stops_the_run_and_is_named(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """The API-call cap is a real resource limit: the run refuses, and names it."""
    with caplog.at_level(logging.INFO):
        rc = harness.run(max_runtime=1000, max_api_calls=0)

    assert rc == EXIT_LIBRARIAN_REFUSAL
    assert harness.compiled() == 0
    assert "librarian-run-degraded reason=budget files=0" in caplog.text


# ---------------------------------------------------------------------------
# (c) a triggered tick does not re-run every scan
# ---------------------------------------------------------------------------


def test_triggered_tick_skips_a_scan_that_ran_within_its_interval(harness: _Harness) -> None:
    assert harness.run(max_runtime=1000) == 0
    assert harness.events[-3:] == list(SCANS), "nothing on record yet: every scan runs"
    harness.events.clear()

    assert harness.run(max_runtime=1000) == 0

    assert harness.events == [], "nothing left to compile, and every scan ran minutes ago"
    phases = harness.last_phases()
    for scan in SCANS:
        assert phases[scan]["reason"] == "skipped-interval"
        assert phases[scan]["last_ran_hours_ago"] == 0.0


def test_triggered_tick_skips_a_scan_whose_inputs_are_unchanged(harness: _Harness) -> None:
    """With the interval switched off, an unchanged store is still not re-scanned."""
    harness.overrides["maintenance_scan_interval_hours"] = 0
    for raw in (harness.root / "raw" / "sessions").glob("*.md"):
        raw.unlink()  # nothing to compile: the store stays as it is
    assert harness.run(max_runtime=1000) == 0
    assert harness.events == list(SCANS)
    harness.events.clear()

    assert harness.run(max_runtime=1000) == 0

    assert harness.events == []
    assert {harness.last_phases()[scan]["reason"] for scan in SCANS} == {"skipped-unchanged"}


def test_triggered_tick_runs_a_scan_again_once_its_interval_has_passed(
    harness: _Harness,
) -> None:
    assert harness.run(max_runtime=1000) == 0
    harness.events.clear()

    # The first tick compiled three files, so the store changed; a day later
    # the scans are due again.
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    assert harness.run(max_runtime=1000, now=later) == 0

    assert harness.events == list(SCANS)


def test_triggered_tick_with_the_interval_off_runs_every_scan_on_a_changed_store(
    harness: _Harness,
) -> None:
    harness.overrides["maintenance_scan_interval_hours"] = 0
    assert harness.run(max_runtime=1000) == 0
    harness.events.clear()

    assert harness.run(max_runtime=1000) == 0

    assert harness.events == list(SCANS)


def test_nightly_run_still_runs_every_scan(harness: _Harness) -> None:
    assert harness.run(max_runtime=1000) == 0
    harness.events.clear()

    assert harness.run(max_runtime=1000, triggered=False) == 0

    assert harness.events == list(SCANS)
    assert {harness.last_phases()[scan]["reason"] for scan in SCANS} == {"completed"}


def test_last_phase_pass_ignores_skipped_and_failed_records() -> None:
    history = [
        {"ts": "2026-01-01T00:00:00Z", "phases": {"wiki-dedup": {"reason": "phase-limit"}}},
        {"ts": "2026-01-02T00:00:00Z", "phases": {"wiki-dedup": {"reason": "skipped-interval"}}},
        {"ts": "2026-01-03T00:00:00Z", "phases": {"wiki-dedup": {"reason": "failed"}}},
    ]

    found = last_phase_pass(history, "wiki-dedup")

    assert found is not None
    assert found[0].isoformat() == "2026-01-01T00:00:00+00:00"
    assert found[1] == {"reason": "phase-limit"}
    assert last_phase_pass(history, "name-collisions") is None


# ---------------------------------------------------------------------------
# (d) runtime shares cannot starve the entity tier
# ---------------------------------------------------------------------------


def _greedy_corrections(harness: _Harness) -> dict[str, float]:
    """A correction phase that works until its own deadline check says stop."""
    seen: dict[str, float] = {}

    def _run_correction_phase(*, deadline_check: Any = None, **_k: Any) -> dict[str, Any]:
        for _ in range(10_000):
            if deadline_check():
                break
            harness.clock.now += 10.0
        seen["stopped_at"] = harness.clock.now
        return {
            "batches_processed": 0,
            "batches_carried_over": 0,
            "dispositions": {},
            "records_total": 0,
        }

    harness.monkeypatch.setattr(librarian, "run_correction_phase", _run_correction_phase)
    return seen


def test_shares_past_the_limit_are_held_so_the_entity_tier_compiles(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """corrections=0.9 of the limit used to run to 900s; the entity window closed at 600s."""
    harness.monkeypatch.setenv("ATHENAEUM_CORRECTIONS_RUNTIME_SHARE", "0.9")
    harness.monkeypatch.setenv("ATHENAEUM_SHAPE_RULES_RUNTIME_SHARE", "0.5")
    seen = _greedy_corrections(harness)
    harness.entity(per_file=50.0)

    with caplog.at_level(logging.WARNING):
        rc = harness.run(max_runtime=1000)

    assert seen["stopped_at"] == pytest.approx(300.0), "held to the default 0.3 of the limit"
    assert harness.compiled() == 3
    assert rc == 0
    assert "sum to 1.40 of max_runtime, past the 0.30" in caplog.text


def test_pre_entity_limit_never_takes_more_than_half_the_entity_window(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """A small entity share and a large pre-entity share: the entity tier still starts."""
    harness.monkeypatch.setenv("ATHENAEUM_ENTITY_RUNTIME_SHARE", "0.2")
    harness.overrides["pre_entity_runtime_share"] = 0.9
    harness.monkeypatch.setenv("ATHENAEUM_CORRECTIONS_RUNTIME_SHARE", "0.9")
    seen = _greedy_corrections(harness)

    with caplog.at_level(logging.WARNING):
        harness.run(max_runtime=1000)

    assert seen["stopped_at"] == pytest.approx(100.0), "half of the 200s entity window"
    assert harness.compiled() == 3
    assert "held to 100s instead" in caplog.text


def test_with_no_intake_waiting_maintenance_may_use_its_own_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counter-example: nothing to compile, so the correction pass keeps its own 0.9."""
    harness = _Harness(tmp_path, monkeypatch, n_files=0)
    monkeypatch.setenv("ATHENAEUM_CORRECTIONS_RUNTIME_SHARE", "0.9")
    seen = _greedy_corrections(harness)

    harness.run(max_runtime=1000)

    assert seen["stopped_at"] == pytest.approx(900.0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 0.3), (0.2, 0.2), (0, 0.3), (1, 0.3), (1.5, 0.3), (True, 0.3), ("0.2", 0.3)],
)
def test_resolve_pre_entity_runtime_share(value: Any, expected: float) -> None:
    config = {} if value is None else {"librarian": {"pre_entity_runtime_share": value}}
    assert resolve_pre_entity_runtime_share(config) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 24.0), (6, 6.0), (0.5, 0.5), (0, 0.0), (-1, 0.0), (True, 24.0), ("6", 24.0)],
)
def test_resolve_maintenance_scan_interval_hours(value: Any, expected: float) -> None:
    config = {} if value is None else {"librarian": {"maintenance_scan_interval_hours": value}}
    assert resolve_maintenance_scan_interval_hours(config) == expected


# ---------------------------------------------------------------------------
# (e) exit code and summary honesty
# ---------------------------------------------------------------------------


def test_deadline_stop_after_compiling_exits_75_not_0(harness: _Harness) -> None:
    """Signal mining cut off at the deadline used to leave the run's exit code at 0."""
    harness.signal_mining(entries=40, per_entry=100.0)

    rc = harness.run(max_runtime=1000)

    assert harness.compiled() == 3
    assert rc == EXIT_GRACEFUL_PARTIAL


def test_a_refusal_for_want_of_time_says_which_phases_used_it(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """The one way left to reach the entity tier with its window closed: an
    operator's intake floor reserves 90% of the run behind it, and a phase
    ahead of it overran. The refusal then lists where the time went."""
    harness.overrides["intake_runtime_floor"] = 0.9
    harness.phase_cost("_run_store_intake_phase", 200.0)

    with caplog.at_level(logging.INFO):
        rc = harness.run(max_runtime=1000)

    assert rc == EXIT_LIBRARIAN_REFUSAL
    lines = [record.getMessage() for record in caplog.records]
    degraded = [line for line in lines if line.startswith("librarian-run-degraded")]
    assert len(degraded) == 1
    assert degraded[0].startswith("librarian-run-degraded reason=entity-share files=0")
    assert degraded[0].endswith(" phase_secs=store_intake:200s")
