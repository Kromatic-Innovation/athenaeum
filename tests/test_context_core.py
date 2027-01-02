# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum.context`` — the sidecar core (issue athenaeum#1358).

Each acceptance criterion in the issue gets its own test, with the
counter-example the issue names as a comment on the test it defeats.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.environ_support import child_environ

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

SRC = str(Path(__file__).resolve().parent.parent / "src")
CONTEXT_PY = Path(__file__).resolve().parent.parent / "src" / "athenaeum" / "context.py"

# Sourced from scripts/measure_retrieval_entry_point.py (issue athenaeum#1357's
# spike harness): the <=127ms FTS5-path budget and the >=1000-page realistic
# corpus floor, so this regression test pins the real core to the exact
# number the spike established rather than a re-derived one.
BUDGET_MS = 127.0
MIN_PAGES = 1000


def _run(code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=child_environ({"PYTHONPATH": SRC, "PATH": "/usr/bin:/bin"}),
        timeout=30,
    )
    assert result.returncode == 0, (
        f"subprocess failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    )
    return result.stdout.strip()


def _build_index(
    path: Path,
    pages: int,
    *,
    with_description: bool = True,
    with_memory_tier: bool = True,
    extra_rows: list[tuple] | None = None,
) -> Path:
    cols = ["filename", "name", "tags", "aliases"]
    if with_description:
        cols.append("description")
    cols += ["audience UNINDEXED", "type UNINDEXED"]
    if with_memory_tier:
        cols.append("memory_tier UNINDEXED")
    ddl = f'CREATE VIRTUAL TABLE wiki USING fts5({", ".join(cols)}, tokenize="porter unicode61")'
    insert_cols = ["filename", "name", "tags", "aliases"]
    if with_description:
        insert_cols.append("description")
    insert_cols += ["audience", "type"]
    if with_memory_tier:
        insert_cols.append("memory_tier")

    conn = sqlite3.connect(path)
    conn.execute(ddl)
    placeholders = ",".join("?" for _ in insert_cols)
    rows = []
    for i in range(pages):
        row = ["page-%d.md" % i, "Recall Architecture Note %d" % i, "recall", ""]
        if with_description:
            row.append("description number %d" % i)
        row += ["|__access_open__|", "reference"]
        if with_memory_tier:
            row.append("hot" if i % 2 == 0 else "warm")
        rows.append(tuple(row))
    if extra_rows:
        rows.extend(extra_rows)
    conn.executemany(
        f"INSERT INTO wiki ({', '.join(insert_cols)}) VALUES ({placeholders})",
        rows,
    )
    conn.commit()
    conn.close()
    return path


# ---------------------------------------------------------------------------
# Import-weight guard
# ---------------------------------------------------------------------------


class TestImportGuard:
    """Counter-example that must fail: adding
    ``from athenaeum.librarian import run`` at this module's top level."""

    def test_excludes_anthropic(self) -> None:
        out = _run("import sys; import athenaeum.context; print('anthropic' in sys.modules)")
        assert out == "False"

    def test_excludes_chromadb(self) -> None:
        out = _run("import sys; import athenaeum.context; print('chromadb' in sys.modules)")
        assert out == "False"

    def test_excludes_librarian(self) -> None:
        out = _run(
            "import sys; import athenaeum.context; print('athenaeum.librarian' in sys.modules)"
        )
        assert out == "False"


# ---------------------------------------------------------------------------
# No host-specific envelope leakage
# ---------------------------------------------------------------------------


def test_no_hook_specific_output_in_core_source() -> None:
    """Counter-example that must fail: a core that renders the Claude Code
    envelope 'as a convenience'. Wrapping output for a specific host is the
    adapter's job, never this module's.

    Issue athenaeum#1358's acceptance criterion is a literal grep
    ("Grepping the core for hookSpecificOutput or additionalContext returns
    nothing") — not "absent from code but mentioned in a docstring" — so
    this checks the raw file text, including comments and docstrings. The
    module deliberately avoids spelling out either forbidden token anywhere,
    even in prose explaining why they must not appear.
    """
    text = CONTEXT_PY.read_text(encoding="utf-8")
    assert "hookSpecificOutput" not in text
    assert "additionalContext" not in text


# ---------------------------------------------------------------------------
# Wall-clock regression, FTS5 path
# ---------------------------------------------------------------------------


# A shared/loaded dev box's scheduler jitter (observed here: samples ranging
# over ~190ms under load average 82) dwarfs the ~76ms-over-budget the issue's
# own counter-example describes, so a bare wall-clock assertion on this
# machine is not measuring what it claims to. Instead of tuning a statistic
# against noise, this measures the query-specific cost as a DELTA against a
# same-run, paired "import only" baseline: contention hits both the baseline
# and the full probe roughly equally (they run back-to-back, same box, same
# moment), so the delta stays stable even when either absolute number does
# not. `athenaeum.context`'s own import-weight guard tests (above) already
# pin the import side; this pins the query-and-render side, which is what
# the N+1-query counter-example actually regresses. A generous 50ms delta
# budget — well under the ~76ms regression the issue names, well over the
# ~5–40ms this implementation actually measures — leaves room for real
# scheduler noise on the delta itself without licensing the regression.
_DELTA_BUDGET_MS = 50.0


def _time_subprocess(script: Path) -> float:
    """Wall-clock one subprocess run of *script*, in milliseconds.

    Shared by :func:`test_fts5_path_wall_clock_budget` and (issue
    athenaeum#2313) :func:`test_fts5_path_wall_clock_budget_with_large_raw_tree`
    — both pair this against the SAME import-only baseline, so a shared
    helper rather than two copies keeps the measurement identical.
    """
    t0 = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        env=child_environ({"PYTHONPATH": SRC, "PATH": "/usr/bin:/bin"}),
        timeout=30,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000
    assert result.returncode == 0, result.stderr
    return elapsed_ms


def test_fts5_path_wall_clock_budget(tmp_path: Path) -> None:
    """Counter-example that must fail: an implementation that re-spawns a
    query per result rather than selecting description in the same query
    (~76ms over budget on 3 results, per the issue)."""
    _build_index(tmp_path / "wiki-index.db", MIN_PAGES)
    baseline_script = tmp_path / "baseline.py"
    baseline_script.write_text("import athenaeum.context\n")
    full_script = tmp_path / "probe.py"
    full_script.write_text(
        "from pathlib import Path\n"
        "from athenaeum.context import build_context\n"
        f"build_context('recall architecture note 500', 'sess', "
        f"cache_dir=Path({str(tmp_path)!r}), use_llm=False)\n"
    )

    deltas = []
    for _ in range(5):
        baseline_ms = _time_subprocess(baseline_script)
        full_ms = _time_subprocess(full_script)
        deltas.append(full_ms - baseline_ms)
    best_delta = min(deltas)
    assert best_delta <= _DELTA_BUDGET_MS, (
        f"FTS5 query+render delta best-of-{len(deltas)}={best_delta:.1f}ms exceeds "
        f"the {_DELTA_BUDGET_MS}ms delta budget (deltas={[round(d, 1) for d in deltas]}) "
        f"against a {MIN_PAGES}-page index. The overall {BUDGET_MS}ms wall-clock "
        f"budget from athenaeum#1357's spike is import-cost + this delta; import cost "
        f"is pinned separately by the import-weight guard tests above."
    )


# Issue athenaeum#2313 (AC10): a realistic "large raw/ tree" floor for the
# regression below — same order of magnitude as MIN_PAGES above, shaped like
# `raw/claude-session/<file>.md` entries folded into the SAME `wiki` FTS5
# table real extra-root hits are indexed into
# (`athenaeum.search._scan_indexed_records` folds wiki + extra-root entries
# into one table — see that function's docstring). A large raw tree is therefore
# a large NUMBER OF ROWS in the identical table this hook already queries,
# never a second index or a second scan.
MIN_RAW_ROWS = 2000


def _raw_extra_rows(n: int) -> list[tuple]:
    return [
        (
            f"claude-session/{i:08d}-deadbeef.md",
            f"Raw Note {i}",
            "",
            "",
            f"a raw claude-session note about recall architecture {i}",
            "|__access_open__|",
            "",
            "hot" if i % 2 == 0 else "warm",
        )
        for i in range(n)
    ]


def test_fts5_path_wall_clock_budget_with_large_raw_tree(tmp_path: Path) -> None:
    """AC10 (issue athenaeum#2313): the per-turn hook keeps its existing
    latency/token budget with a large `raw/` tree.

    Mirrors :func:`test_fts5_path_wall_clock_budget` above exactly, adding
    :data:`MIN_RAW_ROWS` extra rows shaped like `raw/claude-session/<file>.md`
    entries alongside the same `MIN_PAGES` wiki rows -- proving the hook's
    existing budget holds once this issue's new default
    `recall.extra_intake_roots` entry means a real deployment's shared index
    carries many more rows than before.
    """
    _build_index(
        tmp_path / "wiki-index.db", MIN_PAGES, extra_rows=_raw_extra_rows(MIN_RAW_ROWS)
    )
    baseline_script = tmp_path / "baseline.py"
    baseline_script.write_text("import athenaeum.context\n")
    full_script = tmp_path / "probe.py"
    full_script.write_text(
        "from pathlib import Path\n"
        "from athenaeum.context import build_context\n"
        f"build_context('recall architecture note 500', 'sess', "
        f"cache_dir=Path({str(tmp_path)!r}), use_llm=False)\n"
    )

    deltas = []
    for _ in range(5):
        baseline_ms = _time_subprocess(baseline_script)
        full_ms = _time_subprocess(full_script)
        deltas.append(full_ms - baseline_ms)
    best_delta = min(deltas)
    assert best_delta <= _DELTA_BUDGET_MS, (
        f"FTS5 query+render delta best-of-{len(deltas)}={best_delta:.1f}ms exceeds "
        f"the {_DELTA_BUDGET_MS}ms delta budget (deltas={[round(d, 1) for d in deltas]}) "
        f"against a {MIN_PAGES}-page wiki + {MIN_RAW_ROWS}-row raw tree. The hook's "
        f"budget must hold with a large raw/ tree present (issue athenaeum#2313, AC10)."
    )


# ---------------------------------------------------------------------------
# Tab / newline / quote round-trip
# ---------------------------------------------------------------------------


def test_description_with_tab_newline_quote_round_trips(tmp_path: Path) -> None:
    """Counter-example that must fail: a naive tab-joined implementation —
    this is the field-shifting bug the SQL sanitisation exists to prevent."""
    desc = 'Has a\ttab, a\nnewline, and a "quote" embedded, right here.'
    _build_index(
        tmp_path / "wiki-index.db",
        0,
        extra_rows=[
            ("weird-page.md", "Weird Page", "test", "", desc, "|__access_open__|", "concept", "hot")
        ],
    )
    from athenaeum.context import build_context

    env = build_context("weird page", "sess", cache_dir=tmp_path, use_llm=False)
    assert len(env["candidates"]) == 1
    rendered_desc = env["candidates"][0]["description"]
    # Tab/newline collapse to a single space (matches the carried-forward
    # PM_DESC_EXPR sanitisation) — the quote survives intact.
    assert "\t" not in rendered_desc
    assert "\n" not in rendered_desc
    assert '"quote"' in rendered_desc
    # The envelope round-trips through JSON without breaking.
    round_tripped = json.loads(json.dumps(env))
    assert round_tripped["candidates"][0]["description"] == rendered_desc


# ---------------------------------------------------------------------------
# Degrade to a working push on a legacy schema
# ---------------------------------------------------------------------------


def test_degrades_to_working_push_when_description_column_missing(tmp_path: Path) -> None:
    """Counter-example that must fail: a bare SELECT of an absent column
    whose OperationalError gets swallowed into an empty result — a total
    recall outage every turn."""
    _build_index(tmp_path / "wiki-index.db", 5, with_description=False)
    from athenaeum.context import build_context

    env = build_context("recall architecture note 2", "sess", cache_dir=tmp_path, use_llm=False)
    assert len(env["candidates"]) >= 1, "an un-rebuilt index must still push, not go silent"
    assert env["candidates"][0]["description"] == ""
    assert env["candidates"][0]["name"]


def test_pushes_from_an_index_that_still_carries_the_retired_tier_column(
    tmp_path: Path,
) -> None:
    """Issue athenaeum#1514 removed `memory_tier` from the schema (v5) and
    from the envelope (v2). A v4 index still HAS the column until the
    force-rebuild the version bump triggers actually runs, so the reader
    must ignore a present-but-unselected column rather than trip on it —
    and must not resurrect the key on a candidate.

    `_build_index`'s default `with_memory_tier=True` is what makes this a
    legacy-shaped fixture; the companion below is the post-rebuild shape.
    """
    _build_index(tmp_path / "wiki-index.db", 5, with_memory_tier=True)
    from athenaeum.context import build_context

    env = build_context("recall architecture note 3", "sess", cache_dir=tmp_path, use_llm=False)
    assert len(env["candidates"]) >= 1
    assert "memory_tier" not in env["candidates"][0]


def test_pushes_from_an_index_without_the_retired_tier_column(tmp_path: Path) -> None:
    """The post-rebuild (schema v5) shape — no `memory_tier` column at
    all. Both fixtures must produce the same candidate keys, which is what
    makes the column's presence genuinely irrelevant rather than merely
    tolerated in one direction.
    """
    _build_index(tmp_path / "wiki-index.db", 5, with_memory_tier=False)
    from athenaeum.context import build_context

    env = build_context("recall architecture note 3", "sess", cache_dir=tmp_path, use_llm=False)
    assert len(env["candidates"]) >= 1
    assert "memory_tier" not in env["candidates"][0]


# ---------------------------------------------------------------------------
# Relevance-alone selection and ordering (issue athenaeum#1345's invariant)
# ---------------------------------------------------------------------------


def test_memory_tier_swap_does_not_change_selection_or_order(tmp_path: Path) -> None:
    """Counter-example that must fail: any ORDER BY term or score adjustment
    referencing memory_tier; swapping two pages' tier values must not
    change which is pushed."""
    from athenaeum.context import build_context

    db_a = tmp_path / "a"
    db_a.mkdir()
    _build_index(
        db_a / "wiki-index.db",
        0,
        extra_rows=[
            (
                "p1.md",
                "Recall Note Alpha",
                "recall",
                "",
                "first",
                "|__access_open__|",
                "ref",
                "hot",
            ),
            (
                "p2.md",
                "Recall Note Beta",
                "recall",
                "",
                "second",
                "|__access_open__|",
                "ref",
                "cold",
            ),
        ],
    )
    db_b = tmp_path / "b"
    db_b.mkdir()
    _build_index(
        db_b / "wiki-index.db",
        0,
        extra_rows=[
            (
                "p1.md",
                "Recall Note Alpha",
                "recall",
                "",
                "first",
                "|__access_open__|",
                "ref",
                "cold",
            ),
            (
                "p2.md",
                "Recall Note Beta",
                "recall",
                "",
                "second",
                "|__access_open__|",
                "ref",
                "hot",
            ),
        ],
    )

    env_a = build_context("recall note", "sess", cache_dir=db_a, use_llm=False)
    env_b = build_context("recall note", "sess", cache_dir=db_b, use_llm=False)

    order_a = [c["filename"] for c in env_a["candidates"]]
    order_b = [c["filename"] for c in env_b["candidates"]]
    assert order_a == order_b, "swapping memory_tier values changed selection/order"


def test_no_tier_predicate_in_source() -> None:
    """athenaeum#1345 AC1 — source-level grep, modeled on
    ``test_no_hook_specific_output_in_core_source`` above: ``memory_tier``
    must never appear in a ``WHERE``, ``ORDER BY``, or scoring expression,
    on EITHER surface this module queries.

    Counter-example that must fail: any surviving ``AND memory_tier =
    'hot'`` (the original gate's exact shape) on the FTS5 lexical query
    built in ``_query_fts5``, OR on the vector-hit metadata lookup built in
    ``_query_vector`` — the original gate had two enforcement surfaces, and
    a fix that only closes one reintroduces the divergence with the sign
    flipped. Also checked: no call into tier-weight scoring machinery
    (``TIER_WEIGHTS``/``tier_weight``/``push_score`` -- the tier-weighted
    formula :mod:`athenaeum.memory_tiers` carried until issue athenaeum#1353
    deleted it for having no production caller), which this module must
    never import for ranking -- a regression guard against either the
    names being reintroduced upstream and re-imported here, or a
    same-named local reimplementation.
    """
    text = CONTEXT_PY.read_text(encoding="utf-8")

    # No hardcoded SQL predicate/comparison on memory_tier anywhere.
    for forbidden in (
        "AND memory_tier",
        "OR memory_tier",
        "memory_tier =",
        "memory_tier ==",
        "memory_tier !=",
        "memory_tier IN",
        "memory_tier LIKE",
    ):
        assert forbidden not in text, f"forbidden tier predicate found: {forbidden!r}"

    # No ORDER BY clause (on either the FTS5 or the vector-metadata SQL
    # surface) names memory_tier. Restricted to a single line via `[^"\n]*`
    # so this only matches an actual same-line SQL f-string clause, never
    # the module docstring's own prose mention of "WHERE"/"ORDER BY".
    order_by_clauses = re.findall(r'ORDER BY ([^"\n]*)"', text)
    assert order_by_clauses, "expected at least one ORDER BY clause in this module"
    for clause in order_by_clauses:
        assert "memory_tier" not in clause, f"ORDER BY clause references memory_tier: {clause!r}"

    # No tier-weight scoring machinery imported or called for ranking.
    for forbidden in (
        "import athenaeum.memory_tiers",
        "from athenaeum.memory_tiers",
        "from athenaeum import memory_tiers",
        "tier_weight(",
        "push_score(",
        "TIER_WEIGHTS",
    ):
        assert forbidden not in text, f"forbidden tier-scoring reference found: {forbidden!r}"


def _build_tier_mix_fixture(path: Path) -> tuple[list[str], list[str]]:
    """Seed an FTS5 index approximating the real corpus's tier mix (issue
    athenaeum#1345's motivation section: measured 23,768 warm / 848 hot of
    24,616 pages, ~96.56%/3.44%, hot confined to ``principle``/
    ``preference``/``auto-memory``-ish pages) for ONE query, so a before/
    after comparison can demonstrate substitution rather than mere absence.

    - 3 SIGNAL warm pages (``concept`` type): "gizmotron" in both name and
      tags — the true best BM25 matches for the query below.
    - 3 NOISE hot pages (``principle`` type, the class the real corpus's
      hot pool is confined to): "gizmotron" in tags only, so they still
      match the query but rank strictly worse than the signal pages
      (verified: BM25 rank -3.31 for signal vs. -2.42 for noise).
    - 69 FILLER warm pages that do not match the query at all, bringing the
      mix to 72 warm / 3 hot of 75 total (96%/4%) — approximating the real
      ratio; neither all-hot nor all-warm.

    Returns ``(signal_warm_filenames, noise_hot_filenames)``.
    """
    cols = [
        "filename",
        "name",
        "tags",
        "aliases",
        "description",
        "audience UNINDEXED",
        "type UNINDEXED",
        "memory_tier UNINDEXED",
    ]
    ddl = f'CREATE VIRTUAL TABLE wiki USING fts5({", ".join(cols)}, tokenize="porter unicode61")'
    insert_cols = [
        "filename",
        "name",
        "tags",
        "aliases",
        "description",
        "audience",
        "type",
        "memory_tier",
    ]

    conn = sqlite3.connect(path)
    conn.execute(ddl)
    rows = []
    signal_filenames: list[str] = []
    for i in range(3):
        fn = f"signal-warm-{i}.md"
        signal_filenames.append(fn)
        rows.append(
            (
                fn,
                f"Gizmotron Field Guide {i}",
                "gizmotron field guide",
                "",
                f"the real answer, entry {i}",
                "|__access_open__|",
                "concept",
                "warm",
            )
        )
    noise_filenames: list[str] = []
    for i in range(3):
        fn = f"noise-hot-{i}.md"
        noise_filenames.append(fn)
        rows.append(
            (
                fn,
                f"Documentation Principle {i}",
                "gizmotron",
                "",
                f"a general principle, not the answer, entry {i}",
                "|__access_open__|",
                "principle",
                "hot",
            )
        )
    for i in range(69):
        rows.append(
            (
                f"filler-warm-{i}.md",
                f"Unrelated Note {i}",
                "unrelated filler",
                "",
                f"nothing to do with the query, entry {i}",
                "|__access_open__|",
                "concept",
                "warm",
            )
        )
    placeholders = ",".join("?" for _ in insert_cols)
    conn.executemany(
        f"INSERT INTO wiki ({', '.join(insert_cols)}) VALUES ({placeholders})",
        rows,
    )
    conn.commit()
    conn.close()
    return signal_filenames, noise_filenames


def _gated_query_simulation(db_file: Path, fts_query: str, n: int) -> list[str]:
    """TEST-ONLY simulation of the OLD gate athenaeum#1345 removed — never
    production code, never imported by ``athenaeum.context``. Mirrors the
    exact shape that issue's own counter-example names: ``AND memory_tier =
    'hot'`` appended to the lexical query.

    Since issue athenaeum#1514 dropped the column (schema v5) this shape is
    not merely unused in production, it is unrunnable there: against a real
    index it raises ``sqlite3.OperationalError``. It survives here only
    because ``_build_tier_mix_fixture`` hand-builds a legacy-shaped table,
    which is what keeps the before/after substitution demonstrable at all.
    """
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT filename FROM wiki WHERE wiki MATCH ? AND memory_tier = 'hot' "
            "ORDER BY rank LIMIT ?",
            (fts_query, n),
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def test_fixture_index_before_after_demonstrates_tier_substitution(tmp_path: Path) -> None:
    """athenaeum#1345 AC3/AC4: a tier-mix fixture approximating the real
    corpus (~96% warm; hot confined to a ``principle`` page), where the
    query's best BM25 matches are warm.

    Counter-example that must fail: a fixture that is all-hot or all-warm
    (this one is neither — 72 warm / 3 hot); or an assertion on hit COUNT
    alone (this asserts filename IDENTITY via set comparison, not len()).
    """
    db_file = tmp_path / "wiki-index.db"
    signal_filenames, noise_filenames = _build_tier_mix_fixture(db_file)

    from athenaeum.context import build_context, build_fts_query

    fts_query = build_fts_query(["gizmotron"])

    # OLD gated behaviour, simulated locally (never production code): with
    # `AND memory_tier = 'hot'`, the only candidates left are the 3 noise
    # pages — materially worse matches that happen to be `principle`s.
    gated = _gated_query_simulation(db_file, fts_query, 3)
    assert sorted(gated) == sorted(noise_filenames), (
        "gate-simulation sanity check failed: expected the hot noise pages"
    )

    # Converged behaviour: relevance alone, memory_tier untouched.
    env = build_context("gizmotron field guide", "sess", cache_dir=tmp_path, use_llm=False, n=3)
    pushed_filenames = [c["filename"] for c in env["candidates"]]

    # Hit IDENTITY, not hit count (AC4's own counter-example: "still returns
    # 3 results" passes the bug) — the exact 3 signal pages, none of the
    # noise substitutes.
    assert sorted(pushed_filenames) == sorted(signal_filenames)
    assert set(pushed_filenames).isdisjoint(noise_filenames)

    # The substitution itself: the two behaviours diverge completely.
    assert set(pushed_filenames).isdisjoint(gated)

    # athenaeum#1345's AC6 additionally required the envelope to still
    # CARRY each pushed page's `memory_tier`, so the mix could be watched.
    # It was watched (athenaeum#1560), and issue athenaeum#1514 then
    # retired the vocabulary and removed the field at envelope schema v2 —
    # so what is pinned now is its absence. The fixture index above still
    # HAS the column, because `_gated_query_simulation` needs something to
    # simulate against; that the reader ignores it is the point.
    for c in env["candidates"]:
        assert "memory_tier" not in c


def test_cold_and_refused_pages_never_enter_the_index(tmp_path: Path) -> None:
    """athenaeum#1345: cold and refused stay absolutely excluded — enforced
    UPSTREAM of this module (never-ingest for refused, index-build
    ``is_embedded`` for cold), never by a tier predicate here. This test
    proves the exclusion at the REAL boundary using the actual production
    functions (the same ones ``athenaeum.search``'s index-build ``_decode``
    and the never-ingest intake choke point consult), then shows a fixture
    index built the same way (only a survivor page inserted) never
    surfaces a refused/cold filename through ``build_context()``.

    Counter-example that must fail: a test that only checks "warm pages now
    appear" — this must show the refused/cold page is still absent.
    """
    from athenaeum.authority import AuthorityManifest
    from athenaeum.never_ingest import classify_never_ingest
    from athenaeum.storage import is_embedded

    # -- refused: the never-ingest gate matches BEFORE any index build
    #    (issue athenaeum#968) — verified with the real classifier, same
    #    call shape tests/test_never_ingest.py uses.
    manifest = AuthorityManifest(
        version=1, sources=(), never_ingest_classes=("pending-state-todo",)
    )
    refused_meta = {"name": "Scratch Todo", "pending_state": True}
    match = classify_never_ingest(refused_meta, "body text", manifest=manifest)
    assert match is not None, "fixture's refused page must actually be classified as refused"

    # -- cold: a class mapped to the built-in "excluded" storage adapter is
    #    not embedded (issue athenaeum#532/#911) — verified with the real
    #    predicate, the same one search.py's index-build ``_decode`` calls.
    cold_config = {"storage": {"mapping": {"scratch-class": "excluded"}}}
    assert is_embedded("scratch-class", cold_config) is False
    assert is_embedded("concept", cold_config) is True  # unmapped classes: default surface

    # Build a fixture index the way a real index build would: insert only
    # the page that survives BOTH gates. The refused and cold pages
    # deliberately never make it into this index at all — that is the real
    # exclusion mechanism, not a predicate in athenaeum.context.
    _build_index(
        tmp_path / "wiki-index.db",
        0,
        extra_rows=[
            (
                "survivor-page.md",
                "Survivor Widget",
                "survivor",
                "",
                "the only page that made it past both upstream gates",
                "|__access_open__|",
                "ref",
                "warm",
            ),
        ],
    )

    from athenaeum.context import build_context

    env = build_context("survivor widget", "sess", cache_dir=tmp_path, use_llm=False)
    filenames = [c["filename"] for c in env["candidates"]]
    assert filenames == ["survivor-page.md"]
    assert "scratch-todo.md" not in filenames
    assert "scratch-page.md" not in filenames


# ---------------------------------------------------------------------------
# Kill switch (issue athenaeum#379)
# ---------------------------------------------------------------------------


def test_kill_switch_short_circuits_to_empty_envelope(tmp_path: Path) -> None:
    from athenaeum import killswitch
    from athenaeum.context import build_context

    _build_index(tmp_path / "wiki-index.db", 5)
    killswitch.disable("all", cache_dir=tmp_path)
    env = build_context("recall architecture note 1", "sess", cache_dir=tmp_path, use_llm=False)
    assert env["candidates"] == []
    assert env["render"]["text"] == ""


# ---------------------------------------------------------------------------
# Basic shape / budget behaviour
# ---------------------------------------------------------------------------


def test_envelope_shape(tmp_path: Path) -> None:
    _build_index(tmp_path / "wiki-index.db", 5)
    from athenaeum.context import build_context

    env = build_context("recall architecture note 1", "sess-x", cache_dir=tmp_path, use_llm=False)
    # v2: issue athenaeum#1514 removed `candidates[].memory_tier`.
    assert env["v"] == 2
    assert env["session_id"] == "sess-x"
    assert isinstance(env["candidates"], list)
    assert set(env["budget"]) == {"tokens", "used"}
    assert set(env["render"]) == {"text", "preamble"}


def test_budget_skips_a_candidate_that_would_exceed_it(tmp_path: Path) -> None:
    _build_index(tmp_path / "wiki-index.db", 5)
    from athenaeum.context import build_context

    env = build_context(
        "recall architecture note", "sess", cache_dir=tmp_path, use_llm=False, budget=1
    )
    assert env["candidates"] == []
    assert env["budget"]["used"] == 0


def test_missing_index_returns_empty_envelope_not_an_error(tmp_path: Path) -> None:
    from athenaeum.context import build_context

    env = build_context("anything at all here", "sess", cache_dir=tmp_path, use_llm=False)
    assert env["candidates"] == []


# ---------------------------------------------------------------------------
# `exclude` — the seam session dedup (this issue) and issues athenaeum#1361/
# athenaeum#1362 both build against
# ---------------------------------------------------------------------------


def test_exclude_removes_an_otherwise_matching_candidate(tmp_path: Path) -> None:
    _build_index(
        tmp_path / "wiki-index.db",
        0,
        extra_rows=[
            (
                "zorbex-page.md",
                "Zorbex Widget",
                "zorbex",
                "",
                "the only zorbex page in this fixture",
                "|__access_open__|",
                "ref",
                "hot",
            )
        ],
    )
    from athenaeum.context import build_context

    without_exclude = build_context("zorbex widget", "sess", cache_dir=tmp_path, use_llm=False)
    assert [c["filename"] for c in without_exclude["candidates"]] == ["zorbex-page.md"]

    with_exclude = build_context(
        "zorbex widget",
        "sess",
        cache_dir=tmp_path,
        use_llm=False,
        exclude=frozenset({"zorbex-page.md"}),
    )
    assert with_exclude["candidates"] == []


def test_exclude_falls_through_to_a_later_candidate(tmp_path: Path) -> None:
    """Excluding the top match must not just drop it — a later, still-relevant
    candidate should still surface, same as the shell hook's own EXCLUDE
    clause behaviour."""
    _build_index(
        tmp_path / "wiki-index.db",
        0,
        extra_rows=[
            (
                "note-a.md",
                "Recall Architecture Note",
                "recall",
                "",
                "first",
                "|__access_open__|",
                "ref",
                "hot",
            ),
            (
                "note-b.md",
                "Recall Architecture Note Two",
                "recall",
                "",
                "second",
                "|__access_open__|",
                "ref",
                "hot",
            ),
        ],
    )
    from athenaeum.context import build_context

    env = build_context(
        "recall architecture note",
        "sess",
        cache_dir=tmp_path,
        use_llm=False,
        exclude=frozenset({"note-a.md"}),
    )
    filenames = [c["filename"] for c in env["candidates"]]
    assert "note-a.md" not in filenames
    assert "note-b.md" in filenames


# ---------------------------------------------------------------------------
# Session dedup — end-to-end through the deployed `athenaeum context` CLI
# (issue athenaeum#1358 scope: "session dedup")
# ---------------------------------------------------------------------------


def test_cli_session_dedup_excludes_a_previously_pushed_candidate(tmp_path: Path) -> None:
    """A second `athenaeum context` call in the SAME session must not push a
    candidate a prior call in that session already pushed — the CLI wiring's
    seen-file bookkeeping, not just the `exclude` param it's built on."""
    _build_index(
        tmp_path / "wiki-index.db",
        0,
        extra_rows=[
            (
                "gorbnax-page.md",
                "Gorbnax Widget",
                "gorbnax",
                "",
                "the only gorbnax page in this fixture",
                "|__access_open__|",
                "ref",
                "hot",
            )
        ],
    )

    def _invoke() -> dict:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "athenaeum.cli",
                "context",
                "gorbnax widget",
                "--session-id",
                "dedup-sess",
                "--cache-dir",
                str(tmp_path),
                "--no-llm",
            ],
            capture_output=True,
            text=True,
            env=child_environ({"PYTHONPATH": SRC, "PATH": "/usr/bin:/bin"}),
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    first = _invoke()
    assert [c["filename"] for c in first["candidates"]] == ["gorbnax-page.md"]

    second = _invoke()
    assert second["candidates"] == []

    seen_path = tmp_path / "context-seen-dedup-sess.txt"
    assert seen_path.is_file()
    assert seen_path.read_text(encoding="utf-8").strip() == "gorbnax-page.md"


def test_cli_session_dedup_is_scoped_per_session(tmp_path: Path) -> None:
    """A DIFFERENT session id must see the candidate a first session already
    consumed — dedup is per-session, not global."""
    _build_index(
        tmp_path / "wiki-index.db",
        0,
        extra_rows=[
            (
                "quixtor-page.md",
                "Quixtor Widget",
                "quixtor",
                "",
                "the only quixtor page in this fixture",
                "|__access_open__|",
                "ref",
                "hot",
            )
        ],
    )

    def _invoke(session_id: str) -> dict:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "athenaeum.cli",
                "context",
                "quixtor widget",
                "--session-id",
                session_id,
                "--cache-dir",
                str(tmp_path),
                "--no-llm",
            ],
            capture_output=True,
            text=True,
            env=child_environ({"PYTHONPATH": SRC, "PATH": "/usr/bin:/bin"}),
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    _invoke("session-x")
    second_session = _invoke("session-y")
    assert [c["filename"] for c in second_session["candidates"]] == ["quixtor-page.md"]


# ---------------------------------------------------------------------------
# The vector leg's metadata join (issue athenaeum#1514 narrowed it)
# ---------------------------------------------------------------------------


class TestVectorMetadataJoin:
    """Issue athenaeum#1514 dropped `memory_tier` from `_query_vector`'s
    bounded metadata lookup, narrowing both the SELECT list and the tuple it
    unpacks into.

    That function had no direct coverage — the vector leg needs chromadb, so
    every existing test reaches it only through `build_context`, which skips
    it entirely when `wiki-vectors/` is absent. A tuple-arity mistake there
    would therefore have surfaced only at runtime, on the backend that
    carries essentially all live traffic. These tests stub
    `query_vector_index` (the same technique `tests/test_shell_hooks.py`
    uses for the shell path) so the join itself is exercised without an
    embedder.
    """

    def _index_and_conn(self, tmp_path: Path, *, with_memory_tier: bool):
        from athenaeum.context import _open_ro, _probe_schema

        db_file = tmp_path / "wiki-index.db"
        _build_index(db_file, 0, with_memory_tier=with_memory_tier, extra_rows=[
            tuple(
                ["v1.md", "Vector Note One", "vec", "", "first description",
                 "|opsadmin|", "reference"]
                + (["hot"] if with_memory_tier else [])
            ),
            tuple(
                ["v2.md", "Vector Note Two", "vec", "", "second description",
                 "|__access_open__|", "reference"]
                + (["warm"] if with_memory_tier else [])
            ),
        ])
        conn = _open_ro(tmp_path)
        return conn, _probe_schema(conn)

    def _stub_hits(self, monkeypatch: pytest.MonkeyPatch, hits: list) -> None:
        import athenaeum.search as search_mod

        monkeypatch.setattr(
            search_mod,
            "query_vector_index",
            lambda query, cache_dir, n=3, exclude=None: hits,
            raising=False,
        )

    @pytest.mark.parametrize("with_memory_tier", [True, False])
    def test_join_populates_audience_and_description(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_memory_tier: bool
    ) -> None:
        """Parameterized over BOTH index shapes — a v4 index that still has
        the retired column and a v5 one that does not — because the join must
        be indifferent to it, not merely correct on the new shape.
        """
        from athenaeum.context import _query_vector

        (tmp_path / "wiki-vectors").mkdir()
        self._stub_hits(monkeypatch, [("v1.md", "Vector Note One", 0.9)])
        conn, schema = self._index_and_conn(tmp_path, with_memory_tier=with_memory_tier)
        try:
            candidates = _query_vector(
                tmp_path, "anything", n=3, exclude=frozenset(), conn=conn, schema=schema
            )
        finally:
            conn.close()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.filename == "v1.md"
        assert c.backend == "vector"
        # A vector similarity score is never recorded as a BM25 rank.
        assert c.relevance is None
        # The join is what supplies these two — a silently-empty lookup would
        # leave both blank, which is the failure the arity change could cause.
        assert c.audience == "|opsadmin|"
        assert c.description == "first description"
        assert not hasattr(c, "memory_tier")

    def test_a_hit_with_no_index_row_degrades_to_name_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The `meta.get(filename, ("", ""))` default — its tuple width moved
        with the SELECT list, so it needs its own case rather than riding on
        the happy path.
        """
        from athenaeum.context import _query_vector

        (tmp_path / "wiki-vectors").mkdir()
        self._stub_hits(monkeypatch, [("ghost.md", "Ghost Page", 0.5)])
        conn, schema = self._index_and_conn(tmp_path, with_memory_tier=False)
        try:
            candidates = _query_vector(
                tmp_path, "anything", n=3, exclude=frozenset(), conn=conn, schema=schema
            )
        finally:
            conn.close()

        assert len(candidates) == 1
        assert candidates[0].name == "Ghost Page"
        assert candidates[0].audience == ""
        assert candidates[0].description == ""

    def test_join_is_skipped_without_a_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.context import _query_vector

        (tmp_path / "wiki-vectors").mkdir()
        self._stub_hits(monkeypatch, [("v1.md", "Vector Note One", 0.9)])
        candidates = _query_vector(
            tmp_path, "anything", n=3, exclude=frozenset(), conn=None, schema=None
        )
        assert len(candidates) == 1
        assert candidates[0].audience == ""



# ---------------------------------------------------------------------------
# FTS5 column scope (issue athenaeum#1361; shell-hook parity, athenaeum#1789)
# ---------------------------------------------------------------------------

SHELL_HOOK = (
    Path(__file__).resolve().parent.parent / "examples" / "claude-code" / "user-prompt-recall.sh"
)


def _build_body_index(path: Path) -> Path:
    """Schema-v6 shape: an indexed ``body`` column alongside the metadata
    columns. ``_build_index`` above has no ``body``, which is why the
    unscoped-MATCH drift from the shell hook went uncaught."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE VIRTUAL TABLE wiki USING fts5(filename, name, tags, aliases, "
        'description, body, audience UNINDEXED, type UNINDEXED, tokenize="porter unicode61")'
    )
    rows = [
        # Term 1 ("widget") only in name.
        ("name-hit.md", "Widget Notes", "", "", "short", "unrelated text", "|", "reference"),
        # Term 2 ("gadget") only in a long body, repeated: an unscoped MATCH
        # ranks this first; a scoped one must not return it at all.
        ("body-only.md", "Something Else", "", "", "short", "gadget " * 200, "|", "reference"),
    ]
    conn.executemany("INSERT INTO wiki VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return path


def test_fts5_match_is_scoped_away_from_body(tmp_path: Path) -> None:
    # Counter-example: `wiki MATCH '"widget" OR "gadget"'` over every indexed
    # column returns body-only.md (bm25 spread over the body). And the
    # unparenthesised `{cols}: "widget" OR "gadget"` scopes only "widget",
    # leaving "gadget" to match body — so term 2 is the body-only one here.
    sys.path.insert(0, SRC)
    from athenaeum.context import _probe_schema, _query_fts5, build_fts_query

    db = _build_body_index(tmp_path / "wiki-index.db")
    conn = sqlite3.connect(db)
    try:
        schema = _probe_schema(conn)
        hits = _query_fts5(
            conn, schema, build_fts_query(["widget", "gadget"]), n=7, exclude=frozenset()
        )
    finally:
        conn.close()
    assert [c.filename for c in hits] == ["name-hit.md"]


#: The two column sets the retired shell hook assigned to its own
#: ``FTS_MATCH_COLS`` -- once without ``description`` (a pre-migration index)
#: and once with. Until issue athenaeum#1363 the test below parsed these two
#: literals out of ``examples/claude-code/user-prompt-recall.sh`` and
#: compared the core against them, because the hook was a second
#: implementation that could drift. It is a thin launcher now, so there is
#: nothing left to compare against and these are kept as a VALUE pin: the
#: audited sets, transcribed once, so a change to the core's match scope
#: still has to be deliberate rather than silent.
_AUDITED_FTS_MATCH_COLS: set[frozenset[str]] = {
    frozenset({"filename", "name", "tags", "aliases"}),
    frozenset({"filename", "name", "tags", "aliases", "description"}),
}


def test_fts5_match_columns_are_the_audited_sets() -> None:
    sys.path.insert(0, SRC)
    from athenaeum.context import _Schema

    core = {frozenset(_Schema(has_description=d).fts_match_columns.split()) for d in (False, True)}
    assert core == _AUDITED_FTS_MATCH_COLS

    # And the shipped hook example holds no column list of its own to drift.
    assert "FTS_MATCH_COLS" not in SHELL_HOOK.read_text()


# ---------------------------------------------------------------------------
# Per-turn hook bullet names a child's parent (issue athenaeum#2538 AC8)
# ---------------------------------------------------------------------------


class TestCandidateParentNameBullet:
    """Unit-level coverage of ``Candidate.bullet`` and
    ``_resolve_parent_names`` directly, ahead of the end-to-end
    ``build_context`` tests below."""

    def test_bullet_names_parent_when_set(self) -> None:
        from athenaeum.context import Candidate

        c = Candidate(
            filename="x.md",
            name="Finance Desk",
            description="handles billing",
            backend="fts5",
            relevance=1.0,
            audience="",
            parent_name="Acme Corp",
        )
        assert c.bullet == "Finance Desk (under Acme Corp) — handles billing"

    def test_bullet_omits_parent_when_name_already_contains_it(self) -> None:
        from athenaeum.context import Candidate

        c = Candidate(
            filename="x.md",
            name="Acme Corp Finance Desk",
            description="",
            backend="fts5",
            relevance=1.0,
            audience="",
            parent_name="Acme Corp",
        )
        assert c.bullet == "Acme Corp Finance Desk"

    def test_bullet_unaffected_when_parent_name_unset(self) -> None:
        from athenaeum.context import Candidate

        c = Candidate(
            filename="x.md",
            name="Lonely Page",
            description="no relation",
            backend="fts5",
            relevance=1.0,
            audience="",
        )
        assert c.bullet == "Lonely Page — no relation"

    def test_parent_name_excluded_from_to_dict(self) -> None:
        """The envelope's published candidate schema is pinned separately
        (``test_sidecar_envelope_schema.py``) -- `parent_name` must stay an
        internal input to the bullet, never a new published field."""
        from athenaeum.context import Candidate

        c = Candidate(
            filename="x.md",
            name="Finance Desk",
            description="",
            backend="fts5",
            relevance=1.0,
            audience="",
            parent_name="Acme Corp",
        )
        assert "parent_name" not in c.to_dict()


def test_resolve_parent_names_noop_without_wiki_root(tmp_path: Path) -> None:
    from athenaeum.context import Candidate, _resolve_parent_names

    c = Candidate(
        filename="child.md", name="Finance Desk", description="", backend="fts5",
        relevance=1.0, audience="",
    )
    _resolve_parent_names([c], None)
    assert c.parent_name == ""


def test_resolve_parent_names_reads_relation_off_disk(
    tmp_path: Path, store: StorageFacade
) -> None:
    from athenaeum.context import Candidate, _resolve_parent_names

    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    (wiki_root / "child.md").write_text(
        "---\nuid: child\ntype: company\nname: Finance Desk\nparent: company-acme\n"
        "---\n\nBody.\n"
    )
    (wiki_root / "company-acme.md").write_text(
        "---\nuid: company-acme\ntype: company\nname: Acme Corp\n---\n\nBody.\n"
    )
    c = Candidate(
        filename="child.md", name="Finance Desk", description="", backend="fts5",
        relevance=1.0, audience="",
    )
    _resolve_parent_names([c], store)
    assert c.parent_name == "Acme Corp"


def test_resolve_parent_names_no_op_for_a_page_with_no_parent(
    tmp_path: Path, store: StorageFacade
) -> None:
    from athenaeum.context import Candidate, _resolve_parent_names

    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    (wiki_root / "lonely.md").write_text(
        "---\nuid: lonely\ntype: company\nname: Lonely Co\n---\n\nBody.\n"
    )
    c = Candidate(
        filename="lonely.md", name="Lonely Co", description="", backend="fts5",
        relevance=1.0, audience="",
    )
    _resolve_parent_names([c], store)
    assert c.parent_name == ""


def test_resolve_parent_names_skips_undecodable_page_but_resolves_the_rest(
    tmp_path: Path,
    store: StorageFacade,
) -> None:
    """Issue athenaeum#2538: ``UnicodeDecodeError`` is a ``ValueError``
    subclass, not an ``OSError`` -- a page whose bytes are not valid UTF-8
    must not abort the whole per-turn context build (this runs on the
    per-turn recall hook path), it must just be skipped like any other
    unreadable candidate. ~140 other sites in ``src/athenaeum`` already
    catch ``(OSError, UnicodeDecodeError)`` together; this is the same
    convention applied here."""
    from athenaeum.context import Candidate, _resolve_parent_names

    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    (wiki_root / "company-acme.md").write_text(
        "---\nuid: company-acme\ntype: company\nname: Acme Corp\n---\n\nBody.\n"
    )
    (wiki_root / "company-globex.md").write_text(
        "---\nuid: company-globex\ntype: company\nname: Globex Corp\n---\n\nBody.\n"
    )
    # Undecodable: a lone UTF-16 BOM-like byte sequence that is not valid
    # UTF-8 on its own.
    (wiki_root / "broken.md").write_bytes(b"\xff\xfe\x00\x01garbage")
    (wiki_root / "finance.md").write_text(
        "---\nuid: finance\ntype: company\nname: Finance Desk\n"
        "parent: company-acme\n---\n\nBody.\n"
    )
    (wiki_root / "legal.md").write_text(
        "---\nuid: legal\ntype: company\nname: Legal Desk\n"
        "parent: company-globex\n---\n\nBody.\n"
    )

    candidates = [
        Candidate(
            filename="broken.md", name="Broken Page", description="",
            backend="fts5", relevance=1.0, audience="",
        ),
        Candidate(
            filename="finance.md", name="Finance Desk", description="",
            backend="fts5", relevance=1.0, audience="",
        ),
        Candidate(
            filename="legal.md", name="Legal Desk", description="",
            backend="fts5", relevance=1.0, audience="",
        ),
    ]

    # Must not raise UnicodeDecodeError -- that is the defect this test
    # catches when run against the unfixed `except OSError:` site.
    _resolve_parent_names(candidates, store)

    broken, finance, legal = candidates
    assert broken.parent_name == ""
    assert finance.parent_name == "Acme Corp"
    assert legal.parent_name == "Globex Corp"


def test_build_context_bullet_names_parent_when_wiki_root_supplied(
    tmp_path: Path, store: StorageFacade
) -> None:
    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    # Outside the store's root: a machine-local kind may not live inside a store location
    # (athenaeum#3486).
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    cache.mkdir()
    (wiki_root / "child-page.md").write_text(
        "---\nuid: child-page\ntype: company\nname: Finance Desk\n"
        "parent: company-acme\n---\n\nBody.\n"
    )
    (wiki_root / "company-acme.md").write_text(
        "---\nuid: company-acme\ntype: company\nname: Acme Corp\n---\n\nBody.\n"
    )
    _build_index(
        cache / "wiki-index.db",
        0,
        extra_rows=[
            (
                "child-page.md",
                "Finance Desk",
                "finance",
                "",
                "handles billing for the retainer",
                "|__access_open__|",
                "company",
                "hot",
            )
        ],
    )
    from athenaeum.context import build_context

    without_wiki_root = build_context(
        "finance desk retainer", "sess", cache_dir=cache, use_llm=False
    )
    text_without = without_wiki_root["render"]["text"]
    assert "Finance Desk" in text_without
    assert "(under" not in text_without

    with_wiki_root = build_context(
        "finance desk retainer",
        "sess",
        cache_dir=cache,
        use_llm=False,
        store=store,
    )
    text_with = with_wiki_root["render"]["text"]
    assert "Finance Desk (under Acme Corp) — handles billing for the retainer" in text_with
