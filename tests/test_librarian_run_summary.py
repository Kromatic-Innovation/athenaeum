# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#464 (slice E of athenaeum#460) — permanent per-phase run summary.

Pure observability: `run()` emits ONE machine-greppable `librarian-run-summary`
line at the end of every exit path (the clean finalize AND every `_stop_on_deadline`
EXIT_GRACEFUL_PARTIAL/75 trip, issue athenaeum#897) covering the phases that
actually ran, with wall-clock seconds, LLM call counts
(detector/resolver/entity-tier), and work counts per phase.

This suite covers:

1. The summary line appears on a clean run and carries the expected phase
   tokens (`entity secs=`, `auto-memory ... detector_haiku=`/`resolver_opus=`).
2. The summary line appears on a 75 (EXIT_GRACEFUL_PARTIAL deadline) exit,
   covering only the phases that ran before the trip — reusing the
   `_FakeClock` / stubbed-slow-compile pattern from
   `tests/test_librarian_deadline.py`.
3. The merge detector/resolver counts are threaded correctly from
   `merge_clusters_to_wiki`'s new `out_stats` param up through the summary
   line (both a focused `out_stats` unit test and an end-to-end check via a
   mocked detector/resolver client).
4. No behavior change: exit code / created counts are unchanged by the new
   observability-only code path.

All Anthropic calls are mocked; no live API, no network.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from athenaeum.config import resolve_cache_dir
from athenaeum.librarian import (
    EXIT_GRACEFUL_PARTIAL,
    _render_run_summary,
    run,
)
from athenaeum.merge import RunDeadlineExceeded
from athenaeum.run_summary_log import (
    default_run_summary_ledger_path,
    read_run_summary_ledger,
)
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)

# ---------------------------------------------------------------------------
# Helpers (mirrors tests/test_librarian_merge.py's fixture conventions)
# ---------------------------------------------------------------------------


def _write_am_file(
    scope_dir: Path,
    filename: str,
    *,
    frontmatter_name: str,
    description: str = "",
    origin_session_id: str | None = None,
    origin_turn: int | None = None,
    sources: list[dict[str, object]] | None = None,
    body: str = "",
) -> Path:
    scope_dir.mkdir(parents=True, exist_ok=True)
    path = scope_dir / filename
    meta_lines = [
        "---",
        f"name: {frontmatter_name}",
        f"description: {description}",
        "type: feedback",
    ]
    if origin_session_id is not None:
        meta_lines.append(f"originSessionId: {origin_session_id}")
    if origin_turn is not None:
        meta_lines.append(f"originTurn: {origin_turn}")
    if sources:
        meta_lines.append("sources:")
        for s in sources:
            meta_lines.append(f"  - session: {s['session']}")
            if "turn" in s:
                meta_lines.append(f"    turn: {s['turn']}")
            if "date" in s:
                meta_lines.append(f"    date: {s['date']}")
            if "excerpt" in s:
                meta_lines.append(f'    excerpt: "{s["excerpt"]}"')
    meta_lines.append("---")
    text = "\n".join(meta_lines) + "\n" + body + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def _write_config(knowledge_root: Path) -> None:
    (knowledge_root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
        encoding="utf-8",
    )


def _write_cluster_jsonl(knowledge_root: Path, rows: list[dict[str, object]]) -> Path:
    out = knowledge_root / "raw" / "_librarian-clusters.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n",
        encoding="utf-8",
    )
    return out


def _summary_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        rec.message for rec in caplog.records if "librarian-run-summary" in rec.message
    ]


class _FakeClock:
    """Hand-advanced monotonic clock (mirrors test_librarian_deadline.py)."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now


def _seed_knowledge_root(tmp_path: Path, n_files: int = 0) -> Path:
    """Minimal knowledge root: wiki/_schema, raw/sessions/, git repo."""
    root = tmp_path / "knowledge"
    root.mkdir()
    wiki = root / "wiki"
    (wiki / "_schema").mkdir(parents=True)
    (wiki / "_schema" / "types.md").write_text(
        "# Types\n\n| Type |\n|------|\n| person |\n"
    )
    (wiki / "_schema" / "tags.md").write_text(
        "# Tags\n\n| Tag |\n|-----|\n| active |\n"
    )
    (wiki / "_schema" / "access-levels.md").write_text(
        "# Access\n\n| Level |\n|-------|\n| internal |\n"
    )
    sessions = root / "raw" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / ".gitkeep").write_text("")
    subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=root, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test Runner"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)
    for i in range(n_files):
        (sessions / f"2024041{i}T120000Z-aabbccd{i}.md").write_text(
            f"Met with Alice Zhang about topic {i} at Acme Corp.\n"
        )
    return root


# ---------------------------------------------------------------------------
# 3a. `_render_run_summary` unit tests
# ---------------------------------------------------------------------------


class TestRenderRunSummary:
    def test_empty_profile_still_has_prefix_and_total(self) -> None:
        line = _render_run_summary([])
        assert line.startswith("librarian-run-summary total_secs=0.000")

    def test_only_ran_phases_are_included(self) -> None:
        profile = [
            ("wiki-dedup", 0.1, {}),
            ("entity", 4.2, {"calls": 6, "created": 2}),
        ]
        line = _render_run_summary(profile)
        assert "wiki-dedup secs=0.100" in line
        assert "entity secs=4.200 calls=6 created=2" in line
        # A phase that never ran (e.g. auto-memory, on an early trip) is
        # simply absent — not rendered as a zero-valued phase.
        assert "auto-memory" not in line

    def test_total_secs_sums_phase_seconds(self) -> None:
        profile = [("a", 1.0, {}), ("b", 2.5, {})]
        line = _render_run_summary(profile)
        assert "total_secs=3.500" in line

    def test_degraded_count_surfaced_when_present(self) -> None:
        # Issue athenaeum#472: when Tier-2 classification dropped all entities for some
        # files (unparseable JSON, even after repair + retry), the count rides
        # the entity phase so an operator sees it in the summary line instead
        # of grepping warnings.
        profile = [
            ("entity", 4.2, {"calls": 6, "created": 2, "files": 5, "degraded": 3}),
        ]
        line = _render_run_summary(profile)
        assert "degraded=3" in line

    def test_degraded_absent_on_clean_run(self) -> None:
        # A clean entity phase (the run loop omits degraded when 0) renders no
        # degraded token — the clean-run summary line is unchanged.
        profile = [("entity", 4.2, {"calls": 6, "created": 2, "files": 5})]
        line = _render_run_summary(profile)
        assert "degraded" not in line

    def test_citation_only_and_full_merge_counts_rendered_separately(self) -> None:
        # Issue athenaeum#1463: a merge response reporting adds_new_claim=false
        # is a citation-only merge (source recorded, body untouched);
        # anything else is a full merge (today's behaviour). Both counters
        # ride the entity segment, generic key=value tokens like
        # created=/updated=/degraded= above -- a fixture run with one of
        # each records 1 and 1.
        profile = [
            (
                "entity",
                4.2,
                {
                    "calls": 2,
                    "updated": 2,
                    "files": 1,
                    "citation_only_merges": 1,
                    "full_merges": 1,
                },
            ),
        ]
        line = _render_run_summary(profile)
        assert "citation_only_merges=1" in line
        assert "full_merges=1" in line

    def test_citation_only_and_full_merge_counts_absent_on_clean_run(self) -> None:
        # Mirrors test_degraded_absent_on_clean_run: the run loop omits both
        # tokens when their TokenUsage counter is 0, so a run with no
        # merges at all renders a byte-unchanged summary line.
        profile = [("entity", 4.2, {"calls": 6, "created": 2, "files": 5})]
        line = _render_run_summary(profile)
        assert "citation_only_merges" not in line
        assert "full_merges" not in line

    def test_malformed_merges_rendered_only_when_present(self) -> None:
        # Issue athenaeum#2739: dropped full-echo replies ride the entity segment.
        with_it = _render_run_summary(
            [("entity", 4.2, {"calls": 2, "files": 1, "malformed_merges": 3})]
        )
        without = _render_run_summary([("entity", 4.2, {"calls": 2, "files": 1})])
        assert "malformed_merges=3" in with_it
        assert "malformed_merges" not in without

    def test_out_tok_per_call_rendered_in_entity_segment(self) -> None:
        # Issue athenaeum#490 (slice A): output-tokens-per-call rides the entity
        # segment so the silent full-page-echo fallback's ~10x output-cost
        # spike is visible in the one-line summary without a by-hand ratio
        # calc. The value is a known figure derived for this call set.
        profile = [
            (
                "entity",
                4.2,
                {"calls": 6, "created": 2, "files": 5, "out_tok_per_call": 2750},
            ),
        ]
        line = _render_run_summary(profile)
        assert "out_tok_per_call=2750" in line
        # Renders in dict order — after files, before any degraded/truncated.
        assert (
            "entity secs=4.200 calls=6 created=2 files=5 out_tok_per_call=2750" in line
        )


# ---------------------------------------------------------------------------
# 1. Clean run: summary present, covers the phases that ran
# ---------------------------------------------------------------------------


class TestCleanRunSummary:
    def test_summary_present_with_entity_and_automemory_tokens(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A clean run (entity intake + auto-memory corpus, both real, no
        client) emits ONE librarian-run-summary line carrying the entity
        and auto-memory phase tokens the issue calls out explicitly."""
        root = _seed_knowledge_root(tmp_path, n_files=1)
        # A second raw file's classify/create mocked responses so the entity
        # loop actually creates something (feeds `created=` > 0).
        import anthropic as anthropic_mod

        classify_response = MagicMock()
        classify_response.content = [
            MagicMock(
                text=json.dumps(
                    [
                        {
                            "name": "Alice Zhang",
                            "entity_type": "company",
                            "tags": ["active"],
                            "access": "internal",
                            "observations": "Product leader.",
                        }
                    ]
                )
            )
        ]
        create_response = MagicMock()
        create_response.content = [MagicMock(text="# Alice Zhang\n\nProduct leader.")]
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = [
            classify_response,
            create_response,
        ]
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

        # A minimal auto-memory scope so the auto-memory phase runs too (no
        # client calls needed there: a single-member cluster with no C4
        # client stays deterministic, matching TestContradictionFixture's
        # "no client means no flag" no-op path).
        scope = root / "raw" / "auto-memory" / "-Users-tristan-Code-proj"
        _write_am_file(
            scope,
            "feedback_note_one.md",
            frontmatter_name="note one",
            description="standalone note",
            origin_session_id="s-aaa",
            origin_turn=1,
            sources=[
                {
                    "session": "s-aaa",
                    "turn": 1,
                    "date": "2026-07-01",
                    "excerpt": "standalone",
                }
            ],
            body="A standalone note.",
        )
        (root / "athenaeum.yaml").write_text(
            "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
            encoding="utf-8",
        )

        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
        )

        assert rc == 0
        lines = _summary_lines(caplog)
        assert len(lines) == 1, "exactly one summary line must be emitted per run"
        line = lines[0]
        assert line.startswith("librarian-run-summary total_secs=")
        assert "entity secs=" in line
        assert "auto-memory" in line
        # Issue athenaeum#1256: C4 is retired, so detector_haiku is now sourced
        # ONLY from the (disabled-by-default) comparator lane, and
        # resolver_opus always emits literal 0 (format stability).
        assert "detector_haiku=0" in line
        assert "resolver_opus=0" in line
        assert "created=1" in line
        assert "files=1" in line


class TestDurableRunSummaryLedger:
    """Issue athenaeum#1102 AC2: a real ``run()`` also writes the durable JSONL
    sibling of the prose line above, not just in isolated unit tests of the
    writer. ``ATHENAEUM_CACHE_DIR`` is redirected to a per-test tmp dir by
    the autouse ``_isolate_cache_dir`` fixture in conftest.py, so this never
    touches the operator's real ``~/.cache/athenaeum``.
    """

    def test_run_appends_one_durable_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = _seed_knowledge_root(tmp_path, n_files=0)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
        )

        assert rc == 0
        ledger_path = default_run_summary_ledger_path()
        assert ledger_path == resolve_cache_dir() / "run_summary.jsonl"
        records = read_run_summary_ledger(ledger_path)
        assert len(records) == 1
        record = records[0]
        assert record["total_secs"] >= 0.0
        assert "entity" in record["phases"]
        # AC1: every phase's ledger entry carries a reason-for-exit.
        assert record["phases"]["entity"]["reason"] == "completed"

    def test_two_runs_append_two_records(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = _seed_knowledge_root(tmp_path, n_files=0)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

        for _ in range(2):
            rc = run(
                raw_store=_store_over(root),
                wiki_store=_store_over(root),
                store=_store_over(root),
                max_api_calls=100,
            )
            assert rc == 0

        records = read_run_summary_ledger(default_run_summary_ledger_path())
        assert len(records) == 2


class TestEconomicsWiring:
    """Issue athenaeum#1184: the economics/alerts computation actually runs and
    lands in the durable ledger on a REAL ``run()`` call — not just against
    the pure functions in ``run_summary_log.py`` (which never exercise the
    ``RunContext``/``TokenUsage`` wiring, or the ``try/except`` this whole
    block sits inside). A wiring bug (e.g. a property accessed as a method)
    would raise inside that ``except Exception`` and silently degrade
    ``economics`` to ``None`` on every real run while every pure-function
    unit test stayed green — this test is what would catch that.
    """

    def test_real_run_writes_economics_block_with_expected_shape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = _seed_knowledge_root(tmp_path, n_files=1)
        import anthropic as anthropic_mod

        classify_response = MagicMock()
        classify_response.content = [
            MagicMock(
                text=json.dumps(
                    [
                        {
                            "name": "Alice Zhang",
                            "entity_type": "company",
                            "tags": ["active"],
                            "access": "internal",
                            "observations": "Product leader.",
                        }
                    ]
                )
            )
        ]
        create_response = MagicMock()
        create_response.content = [MagicMock(text="# Alice Zhang\n\nProduct leader.")]
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = [classify_response, create_response]
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
        )

        assert rc == 0
        records = read_run_summary_ledger(default_run_summary_ledger_path())
        assert len(records) == 1
        econ = records[0]["economics"]
        # One file processed, one file acted (it created an entity), zero
        # Tier-1 matches (a brand-new entity, nothing to match against yet).
        assert econ["files_processed"] == 1
        assert econ["files_acted"] == 1
        assert econ["matched"] == 0
        assert econ["calls"] >= 2  # classify + create, at minimum
        assert econ["cost_usd"] >= 0.0
        assert econ["cost_per_file_acted"] == pytest.approx(econ["cost_usd"] / 1)
        # No alert history yet -- an empty (not absent) alerts list, or the
        # key omitted entirely (build_run_summary_ledger_record only writes
        # it when non-empty).
        assert records[0].get("alerts", []) == []

    def test_alert_fires_and_is_recorded_when_fanout_regresses(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Seed the durable ledger with several stable-fanout baseline runs,
        then run once with an inflated Tier-1 match count monkeypatched in
        -- the alert must fire (WARNING, greppable prefix) AND be recorded
        on the new ledger line."""
        from athenaeum.run_summary_log import (
            REGRESSION_ALERT_PREFIX,
            REGRESSION_MIN_SAMPLES,
            compute_run_economics,
            default_run_summary_ledger_path,
            write_run_summary_record,
        )

        ledger_path = default_run_summary_ledger_path()
        baseline_econ = compute_run_economics(
            files_processed=10,
            files_acted=10,
            matched=10,  # matches_per_file_acted == 1.0, the pre-drift figure
            calls=20,
            merge_calls=10,
            merge_echoed_chars=10 * 15_000,
            cost_usd=1.0,
        )
        for _ in range(REGRESSION_MIN_SAMPLES + 3):
            write_run_summary_record(
                [("entity", 1.0, {"calls": 20, "files": 10})],
                ledger_path=ledger_path,
                economics=baseline_econ,
            )

        root = _seed_knowledge_root(tmp_path, n_files=1)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)

        def fake_process_one(raw, index, wiki_root_arg, client, *args, **kwargs):
            page = root / "wiki" / "entity-alice.md"
            page.write_text("# Alice\n", encoding="utf-8")
            result = SimpleNamespace(
                created=[page.name], updated=[], escalated=[], skipped=[]
            )
            # 10x the baseline's matches_per_file_acted (1.0 -> 10.0).
            result.matched = 10
            return result

        monkeypatch.setattr("athenaeum.librarian.process_one", fake_process_one)
        monkeypatch.setattr(
            "athenaeum.librarian.discover_auto_memory_files", lambda *_a, **_k: []
        )
        caplog.set_level(logging.WARNING, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
        )

        assert rc == 0
        assert any(
            REGRESSION_ALERT_PREFIX in rec.message
            and "matches_per_file_acted" in rec.message
            for rec in caplog.records
        ), "expected an econ-regression WARNING naming matches_per_file_acted"

        records = read_run_summary_ledger(ledger_path)
        newest = records[-1]
        assert newest["economics"]["matched"] == 10
        assert any(
            a["metric"] == "matches_per_file_acted" for a in newest.get("alerts", [])
        )


# ---------------------------------------------------------------------------
# 2. 75 (EXIT_GRACEFUL_PARTIAL deadline) exit: summary covers only the
#    phases that ran
# ---------------------------------------------------------------------------


class TestDeadlineExitSummary:
    def test_wiki_dedup_deadline_trip_emits_summary_without_later_phases(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Reuses the athenaeum#396 wiki-dedup-phase-boundary trip: the deadline blows
        immediately after the athenaeum#290 wiki-dedup pass, so the summary must
        contain `wiki-dedup`, and must report `entity` / `auto-memory` as
        STARVED by that trip rather than as phases that merely completed.

        Issue athenaeum#2132 changed what "they never ran" looks like on this
        line. Before it, the two phases were simply ABSENT, and this test
        asserted that absence — which is exactly the silence that issue was
        filed to end: a reader could not tell a starved night from a disabled
        phase or from a summary schema predating it. The intent of the test is
        unchanged (the entity phase did NOT do any work here); what it now
        pins is the positive evidence of that, `reason=skipped-deadline` with
        zero seconds, instead of a missing segment."""
        root = _seed_knowledge_root(tmp_path, n_files=1)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)

        clock = _FakeClock(start=0.0)
        monkeypatch.setattr("athenaeum.librarian.time.monotonic", clock.monotonic)

        def _slow_dedup(*_a, **_k) -> None:
            clock.now = 5000.0

        monkeypatch.setattr(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", _slow_dedup
        )
        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
            max_runtime=1000,
        )

        assert rc == EXIT_GRACEFUL_PARTIAL
        lines = _summary_lines(caplog)
        assert len(lines) == 1, "exactly one summary line must be emitted on a 75 exit"
        line = lines[0]
        assert "wiki-dedup secs=" in line
        # Assert on the phase SEGMENT, not a bare "entity" substring: issue athenaeum#567
        # adds a `schema_fragments=…,_entity-template:…` attribution token to the
        # head, so "entity" now legitimately appears there.
        #
        # Issue athenaeum#2132: a starved phase is NAMED, at zero seconds, with
        # its own reason — so the thing to assert is that segment's exact
        # shape, not its absence. An `entity secs=<non-zero>` or an `entity
        # ... reason=completed` would still be the regression this line has
        # always guarded against.
        assert "entity secs=0.000 reason=skipped-deadline" in line
        assert "auto-memory secs=0.000 reason=skipped-deadline" in line
        assert "reason=completed" not in line.split("| entity ", 1)[1]

    def test_entity_loop_deadline_trip_summary_has_entity_not_automemory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The entity loop itself trips the deadline (AC2 of athenaeum#461's suite):
        the summary must include `entity` (it ran, partially) but the
        auto-memory block never got a turn."""
        root = _seed_knowledge_root(tmp_path, n_files=3)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)
        # Issue athenaeum#898: isolate this deadline-summary test from the new
        # per-file wall-clock bound — the fake clock jump below (simulating
        # time passing between iterations) lands INSIDE file 1's process_one
        # call from the new bound's perspective. See the identical note in
        # test_librarian_deadline.py.
        monkeypatch.setenv("ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS", "999999")

        clock = _FakeClock(start=0.0)
        monkeypatch.setattr("athenaeum.librarian.time.monotonic", clock.monotonic)

        state = {"n": 0}

        def fake_process_one(raw, index, wiki_root_arg, client, *args, **kwargs):
            state["n"] += 1
            page = root / "wiki" / f"entity-{state['n']}.md"
            page.write_text(f"# Entity {state['n']}\n", encoding="utf-8")
            if state["n"] == 1:
                clock.now = 5000.0
            return SimpleNamespace(
                created=[page.name], updated=[], escalated=[], skipped=[]
            )

        monkeypatch.setattr("athenaeum.librarian.process_one", fake_process_one)
        monkeypatch.setattr(
            "athenaeum.librarian.discover_auto_memory_files",
            lambda *_a, **_k: [SimpleNamespace(origin_scope="scope-a")],
        )
        compile_calls: list[object] = []
        monkeypatch.setattr(
            "athenaeum.librarian._compile_auto_memory",
            lambda *a, **k: compile_calls.append((a, k)) or [],
        )

        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
            max_runtime=1000,
        )

        assert rc == EXIT_GRACEFUL_PARTIAL
        assert compile_calls == [], "auto-memory must never run once entity trips"
        lines = _summary_lines(caplog)
        assert len(lines) == 1
        line = lines[0]
        assert "entity secs=" in line
        assert "created=1" in line
        assert "auto-memory" not in line

    def test_automemory_deadline_trip_summary_has_both_phases(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Mirrors test_run_catches_merge_deadline_and_exits_75: entity
        completes cleanly (empty intake), then the auto-memory compile trips
        RunDeadlineExceeded. The summary must show BOTH `entity` (it ran, as
        a no-op) and `auto-memory` (it started and partially ran)."""
        root = _seed_knowledge_root(tmp_path, n_files=0)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)

        monkeypatch.setattr(
            "athenaeum.librarian.discover_auto_memory_files",
            lambda *_a, **_k: [SimpleNamespace(origin_scope="scope-a")],
        )

        def _boom(*_a, **_k):
            (root / "wiki" / "auto-partial.md").write_text(
                "---\nname: partial\n---\npartial C3 output\n", encoding="utf-8"
            )
            raise RunDeadlineExceeded("C4 contradiction detector / resolver")

        monkeypatch.setattr("athenaeum.librarian._compile_auto_memory", _boom)
        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
            max_runtime=3600,
        )

        assert rc == EXIT_GRACEFUL_PARTIAL
        lines = _summary_lines(caplog)
        assert len(lines) == 1
        line = lines[0]
        assert "entity secs=" in line
        assert "auto-memory secs=" in line
        assert "detector_haiku=0" in line


# ---------------------------------------------------------------------------
# 4. No behavior change
# ---------------------------------------------------------------------------


class TestNoBehaviorChange:
    def test_max_api_calls_stops_processing_unchanged(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Regression pin: the pre-existing #6 budget-exhaustion behavior
        (and its log message) is unaffected by the new summary line —
        exercised alongside asserting the summary line ALSO appears."""
        root = _seed_knowledge_root(tmp_path, n_files=0)
        sessions = root / "raw" / "sessions"
        (sessions / "20240410T120000Z-aabbccdd.md").write_text(
            "Met with Alice Zhang about product strategy.\n"
        )
        (sessions / "20240410T130000Z-11223344.md").write_text(
            "Discussed innovation accounting methodology in detail.\n"
        )

        import anthropic as anthropic_mod

        classify_response = MagicMock()
        classify_response.content = [
            MagicMock(
                text=json.dumps(
                    [
                        {
                            "name": "Alice Zhang",
                            "entity_type": "company",
                            "tags": ["active"],
                            "access": "internal",
                            "observations": "Product leader.",
                        }
                    ]
                )
            )
        ]
        create_response = MagicMock()
        create_response.content = [MagicMock(text="# Alice Zhang\n\nProduct leader.")]
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = [classify_response, create_response]
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        caplog.set_level(logging.DEBUG, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=2,
        )

        # Unchanged pre-athenaeum#464 behavior: budget message still fires, exit 0.
        assert rc == 0
        assert any(
            "budget exhausted" in rec.message.lower()
            or "API call budget" in rec.message
            for rec in caplog.records
        ), "Expected budget exhaustion log message"
        # AND the new observability line is present alongside it.
        assert _summary_lines(caplog), "summary line must also be emitted"


# ---------------------------------------------------------------------------
# 5. Output-tokens-per-call (issue athenaeum#490, slice A)
# ---------------------------------------------------------------------------


class TestEntityOutputTokensPerCall:
    """The entity segment carries output-tokens-per-call, computed as the
    phase's output-token delta // its call delta — the figure that makes the
    silent full-page-echo fallback (a ~10x output-cost degrade) visible in the
    run summary. Correct for a known call set, and 0-guarded on no calls."""

    def _entity_field(self, line: str, key: str) -> int:
        # Parse `key=<int>` out of the entity segment of the summary line.
        entity_seg = next(seg for seg in line.split(" | ") if seg.startswith("entity "))
        token = next(t for t in entity_seg.split() if t.startswith(f"{key}="))
        return int(token.split("=", 1)[1])

    def test_entity_segment_reports_output_tokens_per_call(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A fake entity loop adds a KNOWN output-token and call delta to the
        run's usage; the summary's entity ``out_tok_per_call`` must equal the
        injected output delta // the reported call delta."""
        root = _seed_knowledge_root(tmp_path, n_files=1)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)

        # process_one is the sole source of entity-phase usage here: it bumps
        # api_calls by 4 and output_tokens by 2400 for the one file. Any extra
        # api_calls the loop makes (indexing, etc.) only widen the denominator,
        # so we assert against the REPORTED call count, not a hard-coded 4.
        def fake_process_one(raw, index, wiki_root_arg, client, *args, **kwargs):
            usage = kwargs["usage"]
            usage.api_calls += 4
            usage.output_tokens += 2400
            page = root / "wiki" / "entity-alice.md"
            page.write_text("# Alice\n", encoding="utf-8")
            return SimpleNamespace(
                created=[page.name], updated=[], escalated=[], skipped=[]
            )

        monkeypatch.setattr("athenaeum.librarian.process_one", fake_process_one)
        # Keep the auto-memory phase out of the way (it runs AFTER the entity
        # snapshot, but stubbing it keeps the test hermetic and fast).
        monkeypatch.setattr(
            "athenaeum.librarian.discover_auto_memory_files", lambda *_a, **_k: []
        )
        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
        )

        assert rc == 0
        lines = _summary_lines(caplog)
        assert len(lines) == 1
        line = lines[0]
        assert "out_tok_per_call=" in line, line
        calls = self._entity_field(line, "calls")
        out_per_call = self._entity_field(line, "out_tok_per_call")
        assert calls >= 4
        # 2400 output tokens spread across the phase's `calls` calls.
        assert out_per_call == 2400 // calls, line

    def test_out_tok_per_call_is_zero_when_no_entity_calls(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """No entity intake => no calls => out_tok_per_call renders 0, never a
        divide-by-zero."""
        root = _seed_knowledge_root(tmp_path, n_files=0)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)
        monkeypatch.setattr(
            "athenaeum.librarian.discover_auto_memory_files", lambda *_a, **_k: []
        )
        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=100,
        )

        assert rc == 0
        line = _summary_lines(caplog)[0]
        assert self._entity_field(line, "out_tok_per_call") == 0
