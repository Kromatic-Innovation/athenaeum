# SPDX-License-Identifier: Apache-2.0
"""A triggered tick's scans finish across runs, and its compile uses the tick.

Builds on ``test_ingest_tick_compiles_first.py``. With the run deadline now
binding every phase, four things would otherwise go wrong on a large store:

- Signal mining threw away a pass the deadline cut short and began again from
  the first entry, so it could never finish; and each entry listed the whole
  wiki twice.
- A store nobody had changed was still re-scanned once the interval passed.
- The wiki-dedup pass checked its time limit only in its pair loop, after
  minutes of reading and embedding.
- A tick whose scans were not due still stopped compiling at the entity
  tier's share and at the default 50-file window, with most of the tick left.

All model calls are faked; nothing here sleeps or touches the network.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import athenaeum.librarian as librarian
import athenaeum.signal_mining as signal_mining
import athenaeum.wiki_dedupe as wiki_dedupe
from athenaeum.decisions import list_pending_decisions
from athenaeum.librarian import EXIT_GRACEFUL_PARTIAL, EXIT_LIBRARIAN_REFUSAL
from athenaeum.run_summary_log import (
    entity_pace,
    last_phase_pass,
    last_phase_seconds,
    read_run_summary_history,
    write_run_summary_record,
)
from athenaeum.signal_mining import (
    ShapeKey,
    entry_id,
    load_mining_progress,
    mine_underdetermined_shapes,
    save_mining_progress,
)
from athenaeum.storage import local
from athenaeum.wiki_dedupe import propose_wiki_page_merges
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse: closes stores)
from tests.test_ingest_tick_compiles_first import SCANS, _Harness
from tests.test_name_collisions_1170 import _wiki_store, _write_page

NOW = datetime.now(timezone.utc)


def _later(**delta: float) -> datetime:
    # From the moment of the call, not of import: the run-summary ledger stamps
    # each record with the real time, and a long test session would otherwise
    # hand a later tick a time before the first tick's record.
    return datetime.now(timezone.utc) + timedelta(**delta)


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Harness:
    return _Harness(tmp_path, monkeypatch, n_files=0)


# ---------------------------------------------------------------------------
# S3: signal mining keeps its progress and lists the wiki once
# ---------------------------------------------------------------------------


def _entries(n: int) -> list[dict[str, Any]]:
    # Deliberately not in entry-id order: the pass must impose its own.
    return [
        {"pair": f"a{i:02d}+b{i:02d}", "missing": ["place" if i % 3 else "time"], "at": ""}
        for i in reversed(range(n))
    ]


def _shape(entry: dict[str, Any], **_k: Any) -> ShapeKey:
    return ShapeKey(
        verdict_type="underdetermined",
        missing_dimensions=tuple(entry["missing"]),
        memory_classes=(None, None),
        scopes=(None, None),
    )


def test_a_cut_mining_pass_resumes_and_ends_with_the_uninterrupted_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = _entries(10)
    monkeypatch.setattr(signal_mining, "list_by_verdict", lambda *_a, **_k: entries)
    resolved: list[str] = []

    def _resolve(entry: dict[str, Any], **kwargs: Any) -> ShapeKey:
        resolved.append(entry_id(entry))
        return _shape(entry)

    monkeypatch.setattr(signal_mining, "shape_key_for_entry", _resolve)
    whole = mine_underdetermined_shapes(None, now=NOW)  # type: ignore[arg-type]
    assert sorted(resolved) == sorted(entry_id(e) for e in entries)
    resolved.clear()

    cache = tmp_path / "cache"
    passes = 0
    while True:
        passes += 1
        budget = {"left": 4}

        def _stop() -> bool:
            budget["left"] -= 1
            return budget["left"] < 0

        progress = load_mining_progress(cache, store_id="mine")
        shapes = mine_underdetermined_shapes(
            None,  # type: ignore[arg-type]
            now=NOW,
            should_stop=_stop,
            progress=progress,
        )
        if len(progress) == len(entries):
            break
        save_mining_progress(cache, store_id="mine", progress=progress)
        assert passes < 10

    assert passes == 3, "ten entries at four a pass"
    assert shapes == whole
    assert resolved == sorted(entry_id(e) for e in entries), "each entry once, in a stable order"
    # Another store sharing the cache directory does not pick this pass up.
    save_mining_progress(cache, store_id="mine", progress=progress)
    assert load_mining_progress(cache, store_id="other") == {}
    assert load_mining_progress(cache, store_id="mine") == progress


def test_a_tick_resumes_signal_mining_until_the_pass_completes(harness: _Harness) -> None:
    """40 entries at 100s against a 1,000s limit: ten a tick.

    The fourth tick resolves the last ten and meets the deadline as it does,
    so it is the fifth that finds the pass whole and drafts from it."""
    harness.signal_mining(entries=40, per_entry=100.0)
    reasons = []
    for tick in range(6):
        harness.clock.now = 0.0
        rc = harness.run(max_runtime=1000, now=_later(minutes=30 * tick))
        reasons.append((harness.last_phases()["signal-mining"]["reason"], rc))

    assert len(harness.mined) == 40
    assert len(set(harness.mined)) == 40, "no entry is resolved twice"
    assert reasons[:4] == [("deadline", EXIT_GRACEFUL_PARTIAL)] * 4
    assert reasons[4] == ("completed", 0)
    assert reasons[5] == ("skipped-interval", 0), "once complete, the interval applies"


def test_mining_lists_the_wiki_once_for_a_whole_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = tmp_path / "wiki"
    for i in range(6):
        _write_page(wiki, f"a{i:02d}.md", uid=f"a{i}", name=f"A {i}", type_="company", body="x")
        _write_page(wiki, f"b{i:02d}.md", uid=f"b{i}", name=f"B {i}", type_="company", body="y")
    entries = _entries(6)
    monkeypatch.setattr(signal_mining, "list_by_verdict", lambda *_a, **_k: entries)
    listings = {"n": 0}
    real_view = signal_mining.dir_view

    def _counting_view(*args: Any, **kwargs: Any) -> Any:
        view = real_view(*args, **kwargs)
        real_list = view.pages.list

        def _list(*a: Any, **k: Any) -> Any:
            listings["n"] += 1
            return real_list(*a, **k)

        return SimpleNamespace(pages=SimpleNamespace(list=_list))

    monkeypatch.setattr(signal_mining, "dir_view", _counting_view)
    reads: list[str] = []
    real_read = signal_mining.read_file
    monkeypatch.setattr(
        signal_mining, "read_file", lambda path: reads.append(path.name) or real_read(path)
    )

    shapes = mine_underdetermined_shapes(_wiki_store(wiki), now=NOW)

    assert listings["n"] == 1, "twelve page ids used to cost twelve listings"
    assert sorted(reads) == sorted(p.name for p in wiki.glob("*.md")), "each page read once"
    assert sum(shape.count for shape in shapes) == 6


# ---------------------------------------------------------------------------
# S5: an unchanged store is not re-scanned
# ---------------------------------------------------------------------------


def test_an_unchanged_store_is_not_rescanned_once_the_interval_has_passed(
    harness: _Harness,
) -> None:
    assert harness.run(max_runtime=1000) == 0
    assert harness.events == list(SCANS)
    harness.events.clear()

    assert harness.run(max_runtime=1000, now=_later(hours=25)) == 0

    assert harness.events == []
    assert {harness.last_phases()[scan]["reason"] for scan in SCANS} == {"skipped-unchanged"}


def test_an_uncommitted_hand_edit_is_a_change(harness: _Harness) -> None:
    assert harness.run(max_runtime=1000) == 0
    harness.events.clear()
    (harness.root / "wiki" / "hand.md").write_text(
        "---\nname: Hand\ntype: company\n---\nedited by hand, not committed\n", encoding="utf-8"
    )

    assert harness.run(max_runtime=1000, now=_later(hours=25)) == 0

    assert harness.events == list(SCANS)


def test_a_store_the_compile_changed_is_rescanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, monkeypatch, n_files=1)
    assert harness.run(max_runtime=1000) == 0
    harness.events.clear()
    # Nothing new: the scans read the wiki as the first tick's compile left it.
    assert harness.run(max_runtime=1000, now=_later(hours=25)) == 0
    assert harness.events == []

    (harness.root / "raw" / "sessions" / "20240501T120000Z-aabbcc99.md").write_text(
        "Met with Alice Zhang again.\n", encoding="utf-8"
    )
    assert harness.run(max_runtime=1000, now=_later(hours=50)) == 0

    assert harness.events == ["entity", *SCANS]


def test_interval_zero_turns_both_skips_off(harness: _Harness) -> None:
    harness.overrides["maintenance_scan_interval_hours"] = 0
    assert harness.run(max_runtime=1000) == 0
    harness.events.clear()

    assert harness.run(max_runtime=1000, now=_later(hours=25)) == 0

    assert harness.events == list(SCANS)


# ---------------------------------------------------------------------------
# S7: the wiki-dedup time limit covers the work before its pair loop
# ---------------------------------------------------------------------------


def _candidates(wiki: Path, n: int) -> list[Any]:
    wiki.mkdir(parents=True, exist_ok=True)
    return [SimpleNamespace(path=wiki / f"p{i}.md", content=f"page {i} body") for i in range(n)]


def test_embedding_stops_between_batches_and_keeps_what_it_embedded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiki_dedupe, "_EMBED_BATCH_PAGES", 2)
    files = _candidates(tmp_path / "wiki", 5)
    cache = tmp_path / "cache"
    cache.mkdir()
    calls: list[int] = []

    def _provider(chunks: list[str]) -> list[list[float]]:
        calls.append(len(chunks))
        return [[1.0, float(len(chunk))] for chunk in chunks]

    asked = {"n": 0}

    def _stop_after_two_batches() -> bool:  # asked between batches, not before the first
        asked["n"] += 1
        return asked["n"] > 1

    with pytest.raises(wiki_dedupe.WikiDedupOutOfTime):
        wiki_dedupe._resolve_wiki_embeddings(
            files,
            embedding_provider=_provider,
            cache_dir=cache,
            embedder_id="fake",
            should_stop=_stop_after_two_batches,
        )
    assert calls == [2, 2], "two batches of two pages, then the limit"

    calls.clear()
    embeddings, _sources = wiki_dedupe._resolve_wiki_embeddings(
        files, embedding_provider=_provider, cache_dir=cache, embedder_id="fake"
    )

    assert calls == [1], "only the page still missing is embedded on the next pass"
    assert len(embeddings) == 5


def test_a_dedup_pass_out_of_time_while_embedding_reports_the_deadline(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiki_dedupe, "_EMBED_BATCH_PAGES", 1)
    for slug in ("anvils", "bolts", "casks"):
        _write_page(
            harness.root / "wiki",
            f"{slug}.md",
            uid=slug,
            name=slug.title(),
            type_="concept",
            body=f"How {slug} are made, at some length.",
        )
    embedded: list[int] = []

    def _provider(chunks: list[str]) -> list[list[float]]:
        embedded.append(len(chunks))
        harness.clock.now += 100.0
        return [[1.0, 0.0] for _ in chunks]

    stop: dict[str, Any] = {}

    decided = propose_wiki_page_merges(  # the real pass: the harness fakes the module's
        _wiki_store(harness.root / "wiki"),
        list_pending=list_pending_decisions,
        dry_run=True,
        embedding_provider=_provider,
        deadline=150.0,
        out_stop=stop,
    )

    assert decided == []
    assert len(embedded) == 2, "the limit passed during the second batch; the third never ran"
    assert stop == {"reason": "deadline", "pairs_examined": 0}


@pytest.mark.parametrize(
    ("slow_stage", "embedded_batches"),
    [("discover_wiki_dedupe_candidates", 0), ("cluster_auto_memory_files", 3)],
)
def test_a_dedup_pass_is_cut_between_its_stages(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, slow_stage: str, embedded_batches: int
) -> None:
    """The limit passes inside one stage; the pass stops at that stage's end."""
    monkeypatch.setattr(wiki_dedupe, "_EMBED_BATCH_PAGES", 1)
    for slug in ("anvils", "bolts", "casks"):
        _write_page(
            harness.root / "wiki",
            f"{slug}.md",
            uid=slug,
            name=slug.title(),
            type_="concept",
            body=f"How {slug} are made, at some length.",
        )
    real_stage = getattr(wiki_dedupe, slow_stage)

    def _slow(*args: Any, **kwargs: Any) -> Any:
        result = real_stage(*args, **kwargs)
        harness.clock.now += 1000.0
        return result

    monkeypatch.setattr(wiki_dedupe, slow_stage, _slow)
    split_calls: list[int] = []
    real_split = wiki_dedupe._split_rejected_pairs
    monkeypatch.setattr(
        wiki_dedupe,
        "_split_rejected_pairs",
        lambda *a, **k: split_calls.append(1) or real_split(*a, **k),
    )
    embedded: list[int] = []
    stop: dict[str, Any] = {}

    decided = propose_wiki_page_merges(
        _wiki_store(harness.root / "wiki"),
        list_pending=list_pending_decisions,
        dry_run=True,
        embedding_provider=lambda chunks: embedded.append(1) or [[1.0, 0.0] for _ in chunks],
        deadline=500.0,
        out_stop=stop,
    )

    assert decided == []
    assert len(embedded) == embedded_batches
    assert split_calls == [], "nothing after the stage that ran out of time"
    assert stop == {"reason": "deadline", "pairs_examined": 0}


# ---------------------------------------------------------------------------
# S8: a tick whose scans are not due compiles until near its deadline
# ---------------------------------------------------------------------------


def test_a_tick_with_skipped_scans_compiles_well_past_the_window_and_uses_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """400 files at 10s each, a 2,700s limit, the default 50-file window.

    The first tick has no history to go on: it compiles its 50-file window
    and runs the scans. The next tick's scans are not due, so its entity
    window runs to the deadline less finalize and the phases that follow, and
    its file window is sized from that time at the measured pace.
    """
    limit = 2700
    harness = _Harness(tmp_path, monkeypatch, n_files=400)
    harness.entity(per_file=10.0)

    assert harness.run(max_runtime=limit) == 0
    assert harness.compiled() == 50
    harness.events.clear()
    harness.clock.now = 0.0

    rc = harness.run(max_runtime=limit, now=_later(minutes=30))

    second = harness.compiled() - 50
    # The plain share (0.6 of the limit) would stop at 162 files.
    assert second > 230, second
    assert harness.clock.now >= 0.85 * limit
    assert harness.clock.now <= limit
    assert set(harness.events) == {"entity"}, "no scan was due"
    assert rc == 0


def test_a_tick_whose_scans_are_due_keeps_time_for_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same backlog, but the scans last ran a day ago and take 600s between them."""
    limit = 2700
    harness = _Harness(tmp_path, monkeypatch, n_files=400)
    harness.entity(per_file=10.0)
    harness.scans(name_collisions=300.0, qualified_names=100.0, wiki_dedup=200.0)
    assert harness.run(max_runtime=limit) == 0
    harness.events.clear()
    harness.clock.now = 0.0

    rc = harness.run(max_runtime=limit, now=_later(hours=25))

    assert harness.events[-3:] == list(SCANS), "every scan still ran"
    assert harness.clock.now <= limit
    assert {harness.last_phases()[scan]["reason"] for scan in SCANS} == {"completed"}
    assert harness.compiled() - 50 > 162, "and the compile still used more than the plain share"
    assert rc == 0


def test_a_nightly_run_keeps_its_window_and_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, monkeypatch, n_files=120)
    harness.entity(per_file=10.0)
    assert harness.run(max_runtime=2700) == 0

    assert harness.run(max_runtime=2700, triggered=False) == 0

    assert harness.compiled() == 100, "two runs of the default 50-file window"


def test_history_readers() -> None:
    def _pace(store: str, files: int, mean: float, most: float) -> dict[str, Any]:
        fields = {"store": store, "files": files, "mean": mean, "max": most}
        return {"phases": {"entity-pace": fields, "entity": {"secs": 1.0, "files": 9999}}}

    history = [
        _pace("mine", 10, 10.0, 30.0),
        _pace("other", 500, 0.01, 0.02),  # another store sharing the cache directory
        {"phases": {"entity": {"secs": 1.0, "files": 5000}}},  # a nightly run writes no pace
        _pace("mine", 30, 2.0, 5.0),
    ]

    assert entity_pace(history, store="mine") == (pytest.approx(4.0), 5.0)
    assert entity_pace(history, store="mine", runs=1) == (pytest.approx(2.0), 5.0)
    assert entity_pace(history, store="nobody") is None

    def _dedup(**fields: Any) -> dict[str, Any]:
        return {"phases": {"wiki-dedup": fields}}

    timed = [
        _dedup(secs=900.0, reason="completed"),
        _dedup(secs=7.0, reason="completed"),
        _dedup(reason="failed", secs=3000.0),
        _dedup(secs=0.0, reason="skipped-interval"),
    ]
    assert last_phase_seconds(timed, "wiki-dedup") == (900.0, False), "the longest recent pass"
    assert last_phase_seconds(timed, "wiki-dedup", runs=1) == (7.0, False)
    assert last_phase_seconds([*timed, _dedup(secs=60.0, reason="deadline")], "wiki-dedup") == (
        900.0,
        True,
    ), "a cut pass is a lower bound"
    assert last_phase_seconds(timed, "signal-mining") is None


# ---------------------------------------------------------------------------
# Second review round
# ---------------------------------------------------------------------------


def test_a_dedup_pass_that_raises_is_not_a_pass(harness: _Harness) -> None:
    """It used to be recorded ``completed``, and an unchanged store then skipped it for good."""
    calls: list[int] = []

    def _boom(*_a: Any, **_k: Any) -> list:
        calls.append(1)
        raise RuntimeError("boom")

    harness.monkeypatch.setattr("athenaeum.wiki_dedupe.propose_wiki_page_merges", _boom)

    for tick in range(3):
        assert harness.run(max_runtime=1000, now=_later(hours=25 * tick)) == 0
        assert harness.last_phases()["wiki-dedup"] == {"secs": 0.0, "reason": "failed"}

    assert len(calls) == 3, "it runs again on every tick until it completes"


def _inputs_ctx(root: Path, config: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        _wiki_inputs=None, wiki_root=root / "wiki", config=config or {}, cache_dir=root / "cache"
    )


def _touch(path: Path, *, later_ns: int = 5_000_000_000) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + later_ns))


def test_the_fingerprint_sees_every_input_of_the_scans(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    (wiki / "_verdicts").mkdir(parents=True)
    page = wiki / "acme.md"
    page.write_text("---\nname: Acme\n---\nbody\n", encoding="utf-8")
    queue = wiki / "_pending_merges.md"
    queue.write_text("# Pending Merges\n", encoding="utf-8")
    verdicts = wiki / "_verdicts" / "2026.jsonl"
    verdicts.write_text("{}\n", encoding="utf-8")
    provenance = wiki / "_merge_provenance.jsonl"
    provenance.write_text("{}\n", encoding="utf-8")

    def _now(config: dict[str, Any] | None = None) -> str:
        return librarian._wiki_inputs(_inputs_ctx(tmp_path, config))

    seen = {_now()}
    assert _now() in seen, "stable while nothing changes"

    def _changed(what: str) -> None:
        value = _now()
        assert value not in seen, what
        seen.add(value)

    _touch(page)
    _changed("a page rewritten with the same size (mtime)")
    stamp = page.stat()
    page.write_text("---\nname: Acme\n---\nbody!\n", encoding="utf-8")
    os.utime(page, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    _changed("a page whose size changed under the same mtime")
    (wiki / "bolt.md").write_text("x", encoding="utf-8")
    _changed("a page added")
    with_bolt = _now()
    (wiki / "bolt.md").unlink()
    assert _now() != with_bolt, "a page removed"
    _touch(queue)
    _changed("a queue file")
    _touch(verdicts)
    _changed("the verdict ledger signal mining reads")
    _touch(provenance)
    _changed("the merge provenance ledger")
    assert _now({"librarian": {"cluster_threshold": 0.5}}) not in seen, "a changed setting"


def test_push_ledgers_count_for_tier_movement_only(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "cache").mkdir()
    ctx = _inputs_ctx(tmp_path)
    before_all = librarian._phase_inputs(ctx, "name-collisions")
    before_tier = librarian._phase_inputs(ctx, "tier-movement-proposals")

    (tmp_path / "cache" / "_push_records.jsonl").write_text("{}\n", encoding="utf-8")
    ctx = _inputs_ctx(tmp_path)

    assert librarian._phase_inputs(ctx, "name-collisions") == before_all
    assert librarian._phase_inputs(ctx, "tier-movement-proposals") != before_tier


def test_an_unchanged_store_is_still_rescanned_after_seven_intervals(harness: _Harness) -> None:
    assert harness.run(max_runtime=1000) == 0
    harness.events.clear()
    assert harness.run(max_runtime=1000, now=_later(hours=24 * 7 - 1)) == 0
    assert harness.events == [], "still inside the ceiling"

    assert harness.run(max_runtime=1000, now=_later(hours=24 * 7 + 1)) == 0

    assert harness.events == list(SCANS)


def test_the_fingerprint_is_of_what_a_scan_read_not_what_it_wrote(harness: _Harness) -> None:
    """The name scan queues a proposal on the first tick. Its record must be
    of the wiki before that write, so the next tick sees a change and looks
    again; and the scan after it must record the wiki as that write left it."""
    harness.seed_pages(
        ("acme.md", "Acme", "Acme makes anvils."), ("acme-two.md", "Acme", "A railway.")
    )
    harness.real_name_scans()

    assert harness.run(max_runtime=1000) == 0
    first = harness.last_phases()
    assert first["name-collisions"]["queued"] == 1
    assert first["name-collisions"]["inputs"] != first["qualified-names"]["inputs"]

    assert harness.run(max_runtime=1000, now=_later(hours=25)) == 0
    assert harness.last_phases()["name-collisions"]["reason"] == "completed"

    assert harness.run(max_runtime=1000, now=_later(hours=50)) == 0
    assert harness.last_phases()["name-collisions"]["reason"] == "skipped-unchanged"


def test_page_recompile_is_never_skipped_as_unchanged(harness: _Harness) -> None:
    """Page recompile has a pass on record over an unchanged wiki, a day old.
    The scans are skipped as unchanged; page recompile, which works through a
    backlog that an unchanged wiki still has, is not."""
    assert harness.run(max_runtime=1000) == 0
    scan = harness.last_phases()["name-collisions"]
    write_run_summary_record(
        [
            (
                "page-recompile",
                1.0,
                {
                    "reason": "completed",
                    "counts_toward_interval": 1,
                    "store": scan["store"],
                    "inputs": scan["inputs"],
                },
            )
        ]
    )
    recorded = last_phase_pass(read_run_summary_history(), "page-recompile", store=scan["store"])
    assert recorded is not None and recorded[1]["inputs"] == scan["inputs"]

    assert harness.run(max_runtime=1000, now=_later(hours=25)) == 0

    assert harness.last_phases()["name-collisions"]["reason"] == "skipped-unchanged"
    assert not harness.last_phases()["page-recompile"]["reason"].startswith("skipped")

    # Inside the interval it is skipped, like any other maintenance pass.
    assert harness.run(max_runtime=1000, now=_later(hours=1)) == 0
    assert harness.last_phases()["page-recompile"]["reason"] == "skipped-interval"


def test_a_failed_mining_pass_clears_its_progress(harness: _Harness) -> None:
    harness.signal_mining(entries=15, per_entry=100.0)
    assert harness.run(max_runtime=1000) == EXIT_GRACEFUL_PARTIAL
    assert len(local.state("signal_mining_progress").get().value["keys"]) == 10
    harness.clock.now = 0.0

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    harness.monkeypatch.setattr(signal_mining, "mine_underdetermined_shapes", _boom)

    assert harness.run(max_runtime=1000, now=_later(minutes=30)) == 0

    assert harness.last_phases()["signal-mining"]["reason"] == "failed"
    assert local.state("signal_mining_progress").get().value["keys"] == {}


def test_a_finished_mining_pass_clears_its_progress(harness: _Harness) -> None:
    harness.signal_mining(entries=15, per_entry=100.0)
    assert harness.run(max_runtime=1000) == EXIT_GRACEFUL_PARTIAL
    kept = local.state("signal_mining_progress").get().value
    assert kept["v"] == 1 and len(kept["keys"]) == 10
    harness.clock.now = 0.0

    assert harness.run(max_runtime=1000, now=_later(minutes=30)) == 0

    assert harness.last_phases()["signal-mining"]["reason"] == "completed"
    assert local.state("signal_mining_progress").get().value["keys"] == {}


@pytest.mark.parametrize(
    "payload",
    [
        {"v": 2, "store": "mine", "keys": {"a+b||x": ["u", ["x"], [None, None], [None, None]]}},
        {"v": 1, "store": "mine", "keys": ["not", "a", "mapping"]},
        {"v": 1, "store": "mine", "keys": {"a+b||x": "not a row"}},
        {"v": 1, "store": "mine", "keys": {"a+b||x": ["u", "text", [None, None], [None, None]]}},
        {"v": 1, "store": "mine", "keys": {"a+b||x": ["u", ["x"], [1, 2], [None, None]]}},
        {"v": 1, "store": "mine", "keys": {"a+b||x": ["u", ["x"], [None], [None, None]]}},
        {"store": "mine", "keys": {}},
        ["not", "a", "mapping"],
    ],
)
def test_a_progress_file_of_any_unexpected_shape_restarts_the_pass(
    tmp_path: Path, payload: Any
) -> None:
    cache = tmp_path / "cache"
    local.state("signal_mining_progress", cache_dir=cache).put(payload, expect=local.ANY)

    assert load_mining_progress(cache, store_id="mine") == {}


def test_a_broken_progress_file_does_not_break_the_tick(harness: _Harness) -> None:
    harness.signal_mining(entries=3, per_entry=1.0)
    store_id = librarian._scan_store_id(SimpleNamespace(knowledge_root=harness.root))
    local.state("signal_mining_progress").put(
        {"v": 1, "store": store_id, "keys": {"a00+b00||place": ["u", "oops", 3, None]}},
        expect=local.ANY,
    )

    assert harness.run(max_runtime=1000) == 0

    assert harness.last_phases()["signal-mining"]["reason"] == "completed"
    assert len(harness.mined) == 3


def _costs(harness: _Harness, cost_of: Any) -> None:
    """A compile whose n-th file (counted across ticks) takes ``cost_of(n)`` seconds."""
    from types import SimpleNamespace as _NS

    wiki = harness.root / "wiki"
    state = {"n": 0}

    def _process_one(raw: Any, *_a: Any, **_k: Any) -> Any:
        state["n"] += 1
        harness.events.append("entity")
        harness.clock.now += cost_of(state["n"])
        page = wiki / f"entity-{state['n']}.md"
        page.write_text(f"# Entity {state['n']}\n", encoding="utf-8")
        return _NS(created=[page.name], updated=[], escalated=[], skipped=[])

    harness.monkeypatch.setattr("athenaeum.librarian.process_one", _process_one)


@pytest.mark.parametrize(
    ("name", "cost_of", "typical"),
    [
        ("flat 200s", lambda n: 200.0, 200.0),
        ("uniform 60-690s", lambda n: 60.0 + 90.0 * (n % 8), 375.0),
        # A file far slower than the run's others cannot be foreseen: the tick
        # may end later by that file's excess over a typical one, no more.
        ("200s with a 900s file every twelfth", lambda n: 900.0 if n % 12 == 0 else 200.0, 700.0),
    ],
)
def test_the_compile_does_not_start_a_file_its_window_cannot_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, cost_of: Any, typical: float
) -> None:
    limit = 2700
    harness = _Harness(tmp_path, monkeypatch, n_files=60)
    _costs(harness, cost_of)
    for tick in range(3):
        harness.clock.now = 0.0
        rc = harness.run(max_runtime=limit, now=_later(minutes=30 * tick))
        assert harness.clock.now <= limit + typical, (name, tick, harness.clock.now)
        if typical > 600.0:
            # The unforeseeable slow file may land last and take the tick to
            # its deadline: a partial run (75), never a refusal.
            assert rc in (0, EXIT_GRACEFUL_PARTIAL), (name, tick)
            continue
        assert "auto_memory" in harness.stats["phase_durations"], "the phases after it still run"
        assert rc == 0, (name, tick)
    assert harness.compiled() >= 6, "and it still compiles"


def _window_spy(harness: _Harness, *, batch: bool = False) -> list[tuple[int, float]]:
    """Record ``(file window, entity seconds)`` as each run's entity tier starts."""
    seen: list[tuple[int, float]] = []
    real = librarian._reserve_entity_window

    def _spy(ctx: Any, start: float) -> None:
        was = ctx.batch_mode
        ctx.batch_mode = batch or was
        try:
            real(ctx, start)
        finally:
            ctx.batch_mode = was
        seen.append((ctx.max_files, ctx.entity_deadline - start))

    harness.monkeypatch.setattr(librarian, "_reserve_entity_window", _spy)
    return seen


def test_the_sized_window_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(tmp_path, monkeypatch, n_files=60)
    harness.entity(per_file=0.5)  # 2,500s of window would hold 5,000 such files
    seen = _window_spy(harness)
    assert harness.run(max_runtime=2700) == 0
    harness.clock.now = 0.0

    assert harness.run(max_runtime=2700, now=_later(minutes=30)) == 0

    assert seen[0][0] == 50, "no history: the configured window"
    assert seen[1][0] == 500, "ten times the configured window, no more"


def test_a_slow_pace_sizes_the_window_from_the_time_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, monkeypatch, n_files=60)
    harness.entity(per_file=20.0)
    seen = _window_spy(harness)
    assert harness.run(max_runtime=2700) == 0
    harness.clock.now = 0.0

    assert harness.run(max_runtime=2700, now=_later(minutes=30)) == 0

    window, seconds = seen[1]
    assert window == int(seconds / 20.0), "the files that fit before the entity deadline"
    assert 50 < window < 135


def test_batch_mode_keeps_the_configured_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, monkeypatch, n_files=60)
    harness.entity(per_file=0.5)
    assert harness.run(max_runtime=2700) == 0
    seen = _window_spy(harness, batch=True)
    harness.clock.now = 0.0

    assert harness.run(max_runtime=2700, now=_later(minutes=30)) == 0

    assert seen[0][0] == 50


def test_a_fast_nightly_run_does_not_size_the_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, monkeypatch, n_files=120)
    harness.entity(per_file=0.01)
    seen = _window_spy(harness)
    assert harness.run(max_runtime=2700, triggered=False) == 0
    harness.clock.now = 0.0

    assert harness.run(max_runtime=2700, now=_later(minutes=30)) == 0

    assert [window for window, _secs in seen] == [50, 50]
    # The nightly run keeps its plain share of the limit, with history or without.
    assert harness.run(max_runtime=2700, triggered=False) == 0
    assert seen[2] == (50, pytest.approx(0.6 * 2700))


def test_the_reserve_counts_the_phases_after_the_entity_tier() -> None:
    def _ctx(history: list[dict[str, Any]]) -> Any:
        return SimpleNamespace(
            _scan_history=history,
            max_runtime=1000,
            config={},
            run_type=None,
            dry_run=False,
        )

    quick = [{"phases": {"auto-memory": {"secs": 0.0, "reason": "completed"}}}]
    slow = [{"phases": {"auto-memory": {"secs": 200.0, "reason": "completed"}}}]

    assert librarian._time_needed_after_entity(_ctx([])) is None
    difference = librarian._time_needed_after_entity(
        _ctx(slow)
    ) - librarian._time_needed_after_entity(_ctx(quick))
    assert difference == pytest.approx(300.0), "one and a half times its last duration"
    # A phase never timed is still given a little; a scan never timed, a tenth of the limit.
    assert librarian._time_needed_after_entity(_ctx(quick)) >= 60.0 + 4 * 20.0 + 2 * 100.0


# ---------------------------------------------------------------------------
# Third review round: the pace guard never stalls a tick, and compiles more
# ---------------------------------------------------------------------------


def _ticks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cost_of: Any,
    *,
    ticks: int,
    triggered: bool = True,
) -> list[tuple[int, float, int]]:
    """``(files compiled, seconds used, exit code)`` for each of *ticks* runs."""
    harness = _Harness(tmp_path, monkeypatch, n_files=120)
    harness.phase_cost("_run_correction_phase", 130.0)
    harness.phase_cost("_run_finalize_phase", 99.0)
    _costs(harness, cost_of)
    rows = []
    for tick in range(ticks):
        harness.clock.now = 0.0
        before = harness.compiled()
        rc = harness.run(
            max_runtime=2700, triggered=triggered, now=_later(minutes=30 * tick)
        )
        rows.append((harness.compiled() - before, harness.clock.now, rc))
    return rows


@pytest.mark.parametrize("slow", [1500.0, 2400.0])
def test_one_slow_file_does_not_hold_later_ticks_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow: float
) -> None:
    """The fourth file is slow. It used to become the estimate for every later
    tick: no file fitted, none started, and the store never compiled again."""
    rows = _ticks(tmp_path, monkeypatch, lambda n: slow if n == 4 else 200.0, ticks=4)

    assert rows[0][0] == 4, "the slow file was started in time and ran long"
    for files, seconds, rc in rows[1:]:
        # The tick after the overrun still owes the scans their time; the ones
        # after it compile for most of the limit.
        assert files >= 6, rows
        assert seconds <= 2700 + 200.0
        assert rc == 0
    assert rows[-1][0] >= 10, rows


def test_files_longer_than_the_window_still_compile_one_a_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _ticks(tmp_path, monkeypatch, lambda n: 2600.0, ticks=4)

    assert [files for files, _seconds, _rc in rows] == [1, 1, 1, 1], "never zero"
    assert all(rc != EXIT_LIBRARIAN_REFUSAL for _files, _seconds, rc in rows)


def test_uneven_files_compile_more_than_the_fixed_window_did(tmp_path: Path) -> None:
    """Files of 60 to 690 seconds over eight runs: a tick must compile at least
    as many as a run with the plain share and the fixed window, in the same
    harness, and still end within its limit plus one typical file."""

    def uneven(n: int) -> float:
        return 60.0 + 90.0 * ((n * 5) % 8)

    with pytest.MonkeyPatch.context() as patch:
        (tmp_path / "plain").mkdir()
        plain = _ticks(tmp_path / "plain", patch, uneven, ticks=8, triggered=False)
    with pytest.MonkeyPatch.context() as patch:
        (tmp_path / "tick").mkdir()
        ticked = _ticks(tmp_path / "tick", patch, uneven, ticks=8)

    assert sum(files for files, _s, _rc in ticked) > sum(files for files, _s, _rc in plain), (
        ticked,
        plain,
    )
    assert all(seconds <= 2700 + 375.0 for _files, seconds, _rc in ticked), ticked
