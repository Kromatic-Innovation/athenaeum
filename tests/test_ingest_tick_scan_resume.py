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

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import athenaeum.signal_mining as signal_mining
import athenaeum.wiki_dedupe as wiki_dedupe
from athenaeum.librarian import EXIT_GRACEFUL_PARTIAL
from athenaeum.run_summary_log import entity_seconds_per_file, last_phase_seconds
from athenaeum.signal_mining import (
    ShapeKey,
    entry_id,
    load_mining_progress,
    mine_underdetermined_shapes,
    save_mining_progress,
)
from athenaeum.wiki_dedupe import propose_wiki_page_merges
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse: closes stores)
from tests.test_ingest_tick_compiles_first import SCANS, _Harness
from tests.test_name_collisions_1170 import _wiki_store, _write_page

NOW = datetime.now(timezone.utc)


def _later(**delta: float) -> datetime:
    return NOW + timedelta(**delta)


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
    history = [
        {"phases": {"entity": {"secs": 100.0, "files": 10}, "wiki-dedup": {"secs": 7.0}}},
        {"phases": {"entity": {"secs": 5.0, "files": 0}, "wiki-dedup": {"reason": "failed"}}},
        {"phases": {"entity": {"secs": 60.0, "files": 30}}},
        {"phases": {"wiki-dedup": {"secs": 0.0, "reason": "skipped-interval"}}},
    ]

    assert entity_seconds_per_file(history) == pytest.approx(4.0)
    assert entity_seconds_per_file(history, runs=1) == pytest.approx(2.0)
    assert entity_seconds_per_file([]) is None
    assert last_phase_seconds(history, "wiki-dedup") == 7.0
    assert last_phase_seconds(history, "signal-mining") is None
