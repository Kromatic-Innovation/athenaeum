# SPDX-License-Identifier: Apache-2.0
"""Offline retrieval-coverage test (issue athenaeum#1770).

The ``native_grep`` rollout arm (``tests/evals/rollout.py::run_native_grep``)
reads the same corpus as Athenaeum through nothing more than file search over
topic files. In the fourth live north-star grid it beat the verdict arm on
two probes because a keyword search found the expected page and ``recall``
did not surface it in its own top hits. The operator's standing rule: if a
page surfaces with a simple grep on the question, it must surface in
Athenaeum's ``recall`` too, or the retrieval layer -- not the model -- lost
the row.

This module checks exactly that property, offline and deterministically, for
every non-abstention probe (``probe.expected_uids`` non-empty) at the
``core`` and ``medium`` corpus scales:

1. Materializes the corpus the same way ``north_star_cli.py`` does
   (:meth:`tests.evals.corpus.Corpus.materialize`) and builds the SAME FTS5
   index the grid uses by default (``get_backend("fts5").build_index``,
   the exact call ``run_probe_all_arms`` makes -- see
   ``tests/evals/rollout.py`` around line 2760).
2. Computes a grep baseline: for each query content term
   (:func:`tests.evals.corpus._content_terms`), the set of page uids whose
   body, name, or aliases contain that term -- what a model's own
   ``grep -ril`` over the materialized topic files would see (this mirrors
   :func:`tests.evals.rollout.run_native_grep`'s prompt: "use your file
   search tools", over the same on-disk tree).
3. Runs a REAL ``recall_search`` call (``src/athenaeum/mcp_server.py:242``)
   on the raw probe query, at the grid's default backend and ``top_k=5``
   (the same limit :func:`tests.evals.rollout.run_push_pages_upper_bound`
   passes).
4. Asserts every expected page the grep baseline reaches is present in
   recall's result set. **The invariant is one-directional**: recall is not
   required to return everything grep returns, and grep is *expected* to
   over-retrieve (that is the whole reason a smarter ranker is worth having)
   -- see the "precision measurement" section below, which reports that
   without asserting on it.

Operator scope refinement (added to the issue after the initial proposal):
alongside the coverage invariant, this module also computes and PRINTS
(never asserts on) a precision/relevance table per probe:

* how many pages each retriever returns that are **not** in
  ``expected_uids`` (grep's full hit set vs. recall's top-``k`` vs. the
  hook's top 3) -- this is the "grep over-retrieves, recall should not"
  measurement;
* the rank position of each expected page within recall's ordering;
* whether each of the probe's ``must_not_rank`` pages was surfaced by
  grep, recall, or the hook -- the disambiguation win the operator expects
  Athenaeum to show over a bare keyword search (e.g. the
  ``rowanwrenfield`` repo page surfacing on a question about Rowan
  Wrenfield the person).

A per-probe-class summary row aggregates: expected pages reached by grep,
by recall, and by the hook's top 3, plus irrelevant pages returned by each.

Vector backend: the same comparison runs a second time against the
``vector`` backend (skipped cleanly when ``chromadb`` -- the same import
every other vector-backed test in this repo gates on, e.g.
``tests/test_search.py`` -- is unavailable), because live hook traffic is
vector while the grid defaults to FTS5.

Hook breadcrumb measurement: uses the REAL ``examples/claude-code/
session-start-recall.sh`` / ``user-prompt-recall.sh`` pair -- the same
subprocess seam ``tests.evals.rollout.build_push_breadcrumb_context`` uses
for the ``PUSH_BREADCRUMB`` arm -- built ONCE per corpus scale (session
start) and queried once per probe (user prompt), matching how a real
Claude Code session actually uses the hook (index built once, queried many
times). The hook's own additionalContext text carries no ``uid`` field (it
renders ``name [— description]`` bullets only -- see
``examples/claude-code/user-prompt-recall.sh``'s render loop), so hook hits
are mapped back to uids by exact page-name lookup. If ``bash`` is
unavailable, or the hook subprocess seam otherwise fails, this module falls
back to the SAME FTS5 index queried directly with ``n=3`` (a plain
``LIMIT 3``-equivalent) and labels the row as a fallback rather than a real
hook run, per issue athenaeum#1770 item 1.

**Deliberately unmarked** (no ``rollout`` marker): every comparison here
runs against a locally materialized corpus and a locally built FTS5/vector
index. No network call, no ``ANTHROPIC_API_KEY``, no ``claude -p`` spawn,
no model call of any kind.

Hook subprocess caveat (issue athenaeum#1790): the hook is run here without
``config.env`` -- ``build_breadcrumb_hook_env`` gives it only a scratch
``HOME``/``knowledge_root`` pair, so this module measures the raw FTS5 or
vector breadcrumb selection the shipped ``.sh`` scripts themselves resolve,
never the optional LLM query-rewriting step a live deployment's
``config.env`` may add on top. A live hook session's breadcrumbs can
therefore differ from what this module prints for the same query.

Precision/recall/contamination tables (issue athenaeum#1782): a second
printed-only measurement, ``test_print_precision_contamination_tables_and_cap_signal``,
reports recall/precision/contamination for every non-abstention probe at
``core`` and ``medium``, for grep/recall@default/hook@3, across three
backend variants (``fts5``, ``vector`` with RRF hybrid on, ``vector`` with
hybrid off) -- see that function's own docstring and
``tests/evals/relevance_metrics.py`` for the definitions. Run it directly
with ``pytest tests/evals/test_recall_covers_grep.py -k precision_contamination -s``
to see the tables (pytest swallows stdout on a passing test otherwise).
That is the entry point issue athenaeum#1783's cap ruling reads.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from athenaeum.config import resolve_recall_cap_ceiling
from athenaeum.mcp_server import recall_search
from athenaeum.search import get_backend
from tests.evals.corpus import Corpus, Probe, _content_terms, build_corpus
from tests.evals.relevance_metrics import (
    CAP_SIGNAL_EPS,
    ProbeRelevance,
    build_name_to_uid,
    cap_verdict,
    fmt,
    fmt_rpc,
    grep_reachable_miss,
    pool,
)
from tests.evals.rollout import (
    SESSION_START_HOOK,
    build_breadcrumb_hook_env,
    resolve_user_prompt_hook,
    user_prompt_hook_argv,
)
from tests.store_support import scratch_store

_OPENER = None


@pytest.fixture(autouse=True)
def _real_store_opener(open_test_store):
    """Expose the ``open_test_store`` opener to the module-level helper below."""
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _real_store(root):
    """A real store over *root* (athenaeum#4121); closed at teardown by the opener."""
    return _OPENER(root)

try:
    import chromadb  # noqa: F401

    _VECTOR_AVAILABLE = True
    _VECTOR_SKIP_REASON = ""
except ImportError as _exc:  # pragma: no cover -- environment dependent
    _VECTOR_AVAILABLE = False
    _VECTOR_SKIP_REASON = f"chromadb not installed ({_exc})"

#: Corpus scales this module runs the comparison against -- issue athenaeum#1770's
#: own scope. ``core`` is the fast, fully hand-authored hardcoded corpus;
#: ``medium`` (1,000 pages, ``tests.evals.corpus.SCALES``) adds distractor
#: and ballast retrieval pressure without paying ``large``/``xlarge``'s
#: build cost in a module every offline CI job runs.
_SCALES: tuple[str, ...] = ("core", "medium")

#: Same top_k the grid's PUSH_PAGES_UPPER_BOUND arm and the api-mode PULL
#: tool executor's `recall` call both use (`tests/evals/rollout.py`).
_TOP_K = 5

#: The shipped hook's own cap (issue athenaeum#1783: the resolved
#: relevance-bounded cap ceiling, `athenaeum.config.resolve_recall_cap_ceiling`
#: -- the old fixed `head -3` this constant used to name literally is gone;
#: see `tests/test_recall_cap.py` for the two tests binding the ceiling
#: value itself). Not this module's to pick a NUMBER for -- it reads the
#: same resolver the hook and the derivation test do, never a literal.
_HOOK_TOP_K = resolve_recall_cap_ceiling(None)

#: Matches one rendered recall hit's own `**Uid:** <uid>` header line
#: (`src/athenaeum/mcp_server.py`, `_recall_via_backend`'s per-hit block) --
#: parsed off REAL `recall_search` output, never reimplemented ranking.
_UID_LINE_RE = re.compile(r"\*\*Uid:\*\*\s*(\S+)")

#: Matches one hook breadcrumb bullet line (`  - <name>` or
#: `  - <name> — <description>`); see `examples/claude-code/
#: user-prompt-recall.sh`'s render loop -- the bullet carries no uid, only
#: `name` (bold em dash separates an optional clamped description).
_HOOK_BULLET_RE = re.compile(r"^\s*-\s*(.+?)(?:\s+—\s+.*)?$")


# ---------------------------------------------------------------------------
# Grep baseline
# ---------------------------------------------------------------------------


def _grep_hits(corpus: Corpus, query: str) -> dict[str, set[str]]:
    """uid -> matched content terms, over EVERY page in *corpus* -- mirrors
    what a model's own file search over the materialized topic tree would
    see (``_content_terms`` is the same content-term definition
    ``validate_core``'s ``follow_through`` check and
    ``north_star_report.lexical_overlap`` both use). Matches against body,
    name, and aliases -- the text on the rendered page, not internal
    frontmatter a grep over markdown files would also read verbatim.
    """
    terms = _content_terms(query)
    if not terms:
        return {}
    hits: dict[str, set[str]] = {}
    for page in corpus.pages:
        haystack = _content_terms(" ".join((page.body, page.name, *page.aliases)))
        matched = terms & haystack
        if matched:
            hits[page.uid] = matched
    return hits


# ---------------------------------------------------------------------------
# Recall (real recall_search call)
# ---------------------------------------------------------------------------


def _recall_ranked_uids(
    wiki_root: Path,
    query: str,
    *,
    search_backend: str,
    cache_dir: Path,
    config: dict[str, object] | None = None,
) -> list[str]:
    """Ranked uids parsed off a REAL ``recall_search`` call's own rendered
    ``**Uid:**`` header -- never a reimplementation of its ranking.

    *config* threads through to ``recall_search``'s own ``config`` param
    (issue athenaeum#1782: the ``vector-hybrid-off`` table variant passes
    ``{"recall": {"hybrid": False}}`` here -- this is the ONLY way to turn
    hybrid off for this call. ``ATHENAEUM_RECALL_HYBRID`` env would win over
    this dict per ``resolve_recall_hybrid``'s own precedence, so callers
    that need a real hybrid-off measurement must also ensure that env var is
    unset -- see the table test's ``monkeypatch.delenv`` call.)
    """
    text = recall_search(
        wiki_root,
        query,
        top_k=_TOP_K,
        search_backend=search_backend,
        cache_dir=cache_dir,
        config=config,
    )
    return _UID_LINE_RE.findall(text)


def _recall_scored_hits(
    wiki_root: Path, query: str, *, search_backend: str, cache_dir: Path
) -> list[tuple[str, float]]:
    """Raw (uid, score) pairs from the backend's OWN ``.query()`` call --
    bypasses ``recall_search`` entirely, so it also bypasses its hybrid RRF
    fusion block (``athenaeum.mcp_server``'s ``_recall_via_backend``). Used
    ONLY for the coverage-failure message's "recall's top hits with scores"
    (issue athenaeum#1770 AC2) -- never for the precision/recall/
    contamination tables (issue athenaeum#1782), which need the REAL,
    possibly-fused ranking and must go through :func:`_recall_ranked_uids`
    instead. The coverage assertion itself also uses
    :func:`_recall_ranked_uids`, the real public entry point.
    """
    hits = get_backend(search_backend).query(
        query, cache_dir, n=_TOP_K, wiki_store=_real_store(wiki_root.parent)
    )
    scored: list[tuple[str, float]] = []
    for filename, _name, score in hits:
        uid = filename[:-3] if filename.endswith(".md") else filename
        scored.append((uid, score))
    return scored


# ---------------------------------------------------------------------------
# Hook breadcrumbs (real user-prompt-recall.sh seam, FTS5 LIMIT-3 fallback)
# ---------------------------------------------------------------------------


def _hook_session_ready(knowledge_root: Path, hook_home: Path) -> bool:
    """Run ``session-start-recall.sh`` ONCE for *hook_home*, building the
    hook's own index from *knowledge_root*. Returns ``False`` (never
    raises) when the seam is unavailable offline -- no ``bash`` on PATH, or
    the hook itself errors -- so callers fall back to a direct FTS5 query
    (issue athenaeum#1770 item 1). Mirrors
    ``tests.evals.rollout.build_push_breadcrumb_context``'s own subprocess
    call, split out so it runs once per scale rather than once per probe.
    """
    if shutil.which("bash") is None:
        return False
    env = build_breadcrumb_hook_env(knowledge_root, hook_home)
    try:
        subprocess.run(
            ["bash", str(SESSION_START_HOOK)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60.0,
            check=True,
        )
        return True
    except Exception:  # noqa: BLE001 -- offline fallback, never fatal
        return False


def _hook_breadcrumb_names(knowledge_root: Path, hook_home: Path, query: str) -> list[str]:
    """One query against the already-built hook session -- the page NAMES
    (not uids; see this module's docstring) the hook's own top-3 breadcrumb
    output names, in the hook's own order.

    Spawns the harness's resolved default hook -- the packaged adapter, or
    the shell script under ``ATHENAEUM_EVAL_HOOK=shell`` -- the same
    resolution every other live-hook caller in this suite follows (issue
    athenaeum#1887), rather than a hardcoded ``["bash", ...]`` argv that
    silently drifted out of sync with which hook is actually live.
    """
    env = build_breadcrumb_hook_env(knowledge_root, hook_home)
    argv = user_prompt_hook_argv(resolve_user_prompt_hook())
    result = subprocess.run(
        argv,
        input=json.dumps({"prompt": query, "session_id": f"cov-{uuid.uuid4().hex}"}),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    # Issue athenaeum#1887: a nonzero exit is never the hook's own "declined
    # to inject anything" contract -- both the packaged adapter and the
    # shell script are documented to always exit 0 (see
    # tests.evals.rollout.query_hook's docstring: "mirroring the hook's own
    # 'exit 0, no output' behaviour"). Silently folding a genuine subprocess
    # failure (wrong interpreter, crash, missing binary) into "no
    # breadcrumbs" would turn a misconfigured spawn into a quiet, wrong
    # measurement -- exactly the silent-fidelity failure this issue exists
    # to end. Only a clean exit with empty stdout is a legitimate decline.
    if result.returncode != 0:
        raise RuntimeError(
            f"user-prompt hook spawn failed (argv={argv!r}, "
            f"returncode={result.returncode}): {result.stderr.strip()[-500:]!r}"
        )
    if not result.stdout.strip():
        return []
    payload = json.loads(result.stdout)
    text = str(payload.get("hookSpecificOutput", {}).get("additionalContext", ""))
    names: list[str] = []
    for line in text.split("\n"):
        m = _HOOK_BULLET_RE.match(line)
        if m:
            names.append(m.group(1).strip())
    return names


def _hook_ranked_uids(
    *,
    knowledge_root: Path,
    hook_home: Path,
    query: str,
    hook_ready: bool,
    name_to_uid: dict[str, str],
    wiki_root: Path,
    fts5_cache_dir: Path,
    cache: dict[str, tuple[list[str], bool]] | None = None,
) -> tuple[list[str], bool]:
    """The hook's top-3 uids, and whether this was a REAL hook run (``True``)
    or the FTS5 ``n=3`` fallback (``False``).

    *cache* (athenaeum#2233), when given, is keyed by *query* alone: the
    answer depends only on the already-built *hook_home*/*knowledge_root*
    and *query*, never on which backend the CALLER is checking, so the
    fts5 and vector reachability tests share one entry per probe instead
    of each spawning an identical hook subprocess for the same query.
    """
    if cache is not None and query in cache:
        return cache[query]
    if hook_ready:
        names = _hook_breadcrumb_names(knowledge_root, hook_home, query)
        uids = [name_to_uid[name] for name in names if name in name_to_uid]
        result = (uids, True)
    else:
        hits = get_backend("fts5").query(
            query, fts5_cache_dir, n=_HOOK_TOP_K, wiki_store=_real_store(wiki_root.parent)
        )
        uids = [fname[:-3] if fname.endswith(".md") else fname for fname, _n, _s in hits]
        result = (uids, False)
    if cache is not None:
        cache[query] = result
    return result


# ---------------------------------------------------------------------------
# Per-probe measurement
# ---------------------------------------------------------------------------


@dataclass
class _ProbeMeasurement:
    scale: str
    backend: str
    probe: Probe
    grep_hits: dict[str, set[str]]
    recall_ranked: list[str]
    recall_scored: list[tuple[str, float]]
    hook_ranked: list[str]
    hook_is_real: bool

    @property
    def expected(self) -> set[str]:
        return set(self.probe.expected_uids)

    @property
    def grep_reachable_expected(self) -> set[str]:
        return self.expected & self.grep_hits.keys()

    @property
    def grep_irrelevant_count(self) -> int:
        return len(self.grep_hits.keys() - self.expected)

    @property
    def recall_irrelevant_count(self) -> int:
        return len({u for u in self.recall_ranked if u not in self.expected})

    @property
    def hook_irrelevant_count(self) -> int:
        return len({u for u in self.hook_ranked if u not in self.expected})

    def recall_rank_of(self, uid: str) -> int | None:
        try:
            return self.recall_ranked.index(uid) + 1
        except ValueError:
            return None

    def must_not_rank_surfaced(self) -> dict[str, dict[str, bool]]:
        """uid -> {"grep": bool, "recall": bool, "hook": bool} for each of
        ``probe.must_not_rank`` -- the disambiguation win column (issue
        athenaeum#1770 scope refinement)."""
        out: dict[str, dict[str, bool]] = {}
        for uid in self.probe.must_not_rank:
            out[uid] = {
                "grep": uid in self.grep_hits,
                "recall": uid in self.recall_ranked,
                "hook": uid in self.hook_ranked,
            }
        return out


def _measure(
    *,
    scale: str,
    backend: str,
    probe: Probe,
    corpus: Corpus,
    wiki_root: Path,
    cache_dir: Path,
    knowledge_root: Path,
    hook_home: Path,
    hook_ready: bool,
    name_to_uid: dict[str, str],
    hook_cache: dict[str, tuple[list[str], bool]] | None = None,
) -> _ProbeMeasurement:
    grep_hits = _grep_hits(corpus, probe.query)
    recall_ranked = _recall_ranked_uids(
        wiki_root, probe.query, search_backend=backend, cache_dir=cache_dir
    )
    recall_scored = _recall_scored_hits(
        wiki_root, probe.query, search_backend=backend, cache_dir=cache_dir
    )
    hook_ranked, hook_is_real = _hook_ranked_uids(
        knowledge_root=knowledge_root,
        hook_home=hook_home,
        query=probe.query,
        hook_ready=hook_ready,
        name_to_uid=name_to_uid,
        wiki_root=wiki_root,
        fts5_cache_dir=cache_dir if backend == "fts5" else cache_dir,
        cache=hook_cache,
    )
    return _ProbeMeasurement(
        scale=scale,
        backend=backend,
        probe=probe,
        grep_hits=grep_hits,
        recall_ranked=recall_ranked,
        recall_scored=recall_scored,
        hook_ranked=hook_ranked,
        hook_is_real=hook_is_real,
    )


def _failure_message(measurement: _ProbeMeasurement, missing: set[str]) -> str:
    lines = [
        f"probe={measurement.probe.id!r} class={measurement.probe.probe_class!r} "
        f"scale={measurement.scale!r} backend={measurement.backend!r}",
        f"query={measurement.probe.query!r}",
        "",
        "grep-reachable expected pages missing from recall's top " f"{_TOP_K}:",
    ]
    for uid in sorted(missing):
        terms = sorted(measurement.grep_hits.get(uid, ()))
        lines.append(f"  - {uid}: grep terms {terms}")
    lines.append("")
    lines.append(f"recall's top {_TOP_K} hits (uid, score):")
    for uid, score in measurement.recall_scored:
        lines.append(f"  - {uid}: {score:.4f}")
    return "\n".join(lines)


def _print_probe_table_row(measurement: _ProbeMeasurement) -> None:
    m = measurement
    ranks = {uid: m.recall_rank_of(uid) for uid in sorted(m.expected)}
    mnr = m.must_not_rank_surfaced()
    print(
        f"| {m.scale} | {m.backend} | {m.probe.id} | {m.probe.probe_class} | "
        f"{len(m.grep_reachable_expected)}/{len(m.expected)} | "
        f"grep_irrelevant={m.grep_irrelevant_count} | "
        f"recall_irrelevant={m.recall_irrelevant_count} | "
        f"hook_irrelevant={m.hook_irrelevant_count} "
        f"({'real' if m.hook_is_real else 'fts5-fallback'}) | "
        f"recall_ranks={ranks} | "
        f"must_not_rank={mnr} |"
    )


# ---------------------------------------------------------------------------
# Fixtures: materialize once per scale, build the FTS5/vector index once
# ---------------------------------------------------------------------------


@dataclass
class _ScaleFixture:
    corpus: Corpus
    wiki_root: Path
    fts5_cache_dir: Path
    vector_cache_dir: Path | None
    knowledge_root: Path
    hook_home: Path
    hook_ready: bool
    name_to_uid: dict[str, str] = field(default_factory=dict)
    #: issue athenaeum#1790: names/pages excluded from name_to_uid because
    #: more than one page shares the name (medium-scale ballast/distractor
    #: templating). 0/0 at core, where every page name is unique.
    name_collision_names: int = 0
    name_collision_pages: int = 0
    #: athenaeum#2233: memo for :func:`_hook_ranked_uids`, keyed by probe
    #: query. The hook's own breadcrumb answer for a given query depends
    #: only on this fixture's already-built ``hook_home``/``knowledge_root``
    #: -- never on which backend (fts5/vector) the CALLING test is
    #: checking -- so the fts5 and vector reachability tests would
    #: otherwise each spawn an identical hook subprocess per probe for the
    #: exact same answer. Lives on the fixture instance (module-scoped, one
    #: per scale per xdist worker), so it needs no cross-worker locking.
    hook_cache: dict[str, tuple[list[str], bool]] = field(default_factory=dict)


@pytest.fixture(scope="module", autouse=True)
def _real_onnx_model_guard() -> Iterator[None]:
    """Belt-and-suspenders guard (issue athenaeum#1851): for this module's
    whole lifetime, replace chromadb's REAL ``ONNXMiniLM_L6_V2.__call__``
    with one that raises ``AssertionError``, so a real-model embed during
    index build OR query fails the run loudly instead of silently
    attempting a network fetch of the ONNX model.

    This module-scoped autouse fixture is instantiated before any
    explicitly-requested fixture of the same scope -- including
    ``scale_fixture``'s module-scoped index build below (pytest runs
    autouse fixtures before other fixtures within the same scope; see
    pytest's fixture-finalization-order docs) -- so it is active for the
    whole build.

    This is a SEPARATE mechanism from the two patches that actually redirect
    embedding calls to the offline stand-in: ``tests/conftest.py``'s
    ``_offline_embedding_function`` (function-scoped, swaps the module
    attribute ``onnx_module.ONNXMiniLM_L6_V2`` for
    ``tests.offline_embeddings.OfflineONNXMiniLMStub`` for query-time calls
    inside a test body) and ``scale_fixture``'s own build-time patch below
    (the same class-swap, applied locally around ``build_index``, following
    ``tests/test_retrieval_golden_1420.py``'s ``golden_caches`` pattern).
    Both of those swap the module attribute to a DIFFERENT class entirely,
    so calls never reach the real ``ONNXMiniLM_L6_V2.__call__`` and this
    guard stays dormant while either is active. It exists to catch the case
    where NEITHER is: a future code path that re-imports and instantiates
    ``ONNXMiniLM_L6_V2`` before either patch is installed, or a patch
    accidentally dropped in a future edit.
    """
    if not _VECTOR_AVAILABLE:
        yield
        return

    from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import (
        ONNXMiniLM_L6_V2,
    )

    def _raise_on_real_call(*_args: object, **_kwargs: object) -> None:
        raise AssertionError(
            "tests/evals/test_recall_covers_grep.py (athenaeum#1851): the "
            "REAL ONNXMiniLM_L6_V2.__call__ was invoked during this "
            "module's default (offline) run. Index build and queries must "
            "both go through tests.offline_embeddings.OfflineONNXMiniLMStub."
        )

    guard = pytest.MonkeyPatch()
    guard.setattr(ONNXMiniLM_L6_V2, "__call__", _raise_on_real_call)
    try:
        yield
    finally:
        guard.undo()


@pytest.fixture(scope="module", params=_SCALES)
def scale_fixture(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> _ScaleFixture:
    scale = request.param
    corpus = build_corpus(scale)
    root = tmp_path_factory.mktemp(f"corpus-{scale}")
    wiki_root = corpus.materialize(root)
    fts5_cache_dir = root.with_name(root.name + "-fts5-cache")
    with scratch_store(wiki_root.parent) as build_store:
        get_backend("fts5").build_index(build_store, fts5_cache_dir)

    # Issue athenaeum#1792: the vector index shares `fts5_cache_dir` as its
    # cache root (FTS5's `wiki-index.db` and the vector backend's
    # `wiki-vectors/` subdir coexist there with no collision) rather than a
    # separate `vector-cache` directory. This matches production's actual
    # layout -- ONE cache_dir (`resolve_cache_dir()`) backs both backends,
    # exactly what `examples/claude-code/user-prompt-recall.sh` assumes
    # (`DB_FILE`/`VECTOR_DIR` as siblings under one `CACHE_DIR`) -- and is
    # required for the vector backend's hybrid dispatch
    # (`athenaeum.search.fts5_index_available` / the RRF fusion block in
    # `recall_search`) to find an FTS5 index to fuse against at all. Before
    # this issue the two lived in separate roots purely for this module's
    # own test isolation; that isolation was never a documented invariant
    # and nothing else in this module depends on the two staying apart.
    vector_cache_dir: Path | None = None
    if _VECTOR_AVAILABLE:
        vector_cache_dir = fts5_cache_dir
        # Issue athenaeum#1851: this fixture is module-scoped, but
        # tests/conftest.py's offline-embedding stand-in
        # (`_offline_embedding_function`) is function-scoped autouse --
        # pytest instantiates a broader-scope fixture before the
        # narrower-scope autouse fixtures of the first test that needs
        # them, so the per-test patch is NOT active yet when this fixture
        # body runs. Same fix as `tests/test_retrieval_golden_1420.py`'s
        # `golden_caches` fixture (see that fixture's own docstring for the
        # full mechanism): apply the SAME offline stand-in class directly
        # for the duration of the build, then undo it -- every real
        # `.query()` call happens inside a test body, where the per-test
        # autouse patch IS already active.
        import chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 as onnx_module

        from tests.offline_embeddings import OfflineONNXMiniLMStub

        build_patch = pytest.MonkeyPatch()
        build_patch.setattr(onnx_module, "ONNXMiniLM_L6_V2", OfflineONNXMiniLMStub)
        try:
            with scratch_store(wiki_root.parent) as build_store:
                get_backend("vector").build_index(build_store, vector_cache_dir)
        finally:
            build_patch.undo()

    hook_home = root / "hook-home"
    hook_ready = _hook_session_ready(root, hook_home)

    # Issue athenaeum#1790: `{page.name: page.uid for page in corpus.pages}`
    # silently resolved a collided name to whichever page iterated last. At
    # `medium` (generated ballast/distractor tiers repeat templated names)
    # that produced wrong hook_reached/hook_irrelevant columns; `core` is
    # unaffected (every name there is unique) but goes through the same
    # path so the two scales share one code path.
    name_result = build_name_to_uid(corpus.pages)

    return _ScaleFixture(
        corpus=corpus,
        wiki_root=wiki_root,
        fts5_cache_dir=fts5_cache_dir,
        vector_cache_dir=vector_cache_dir,
        knowledge_root=root,
        hook_home=hook_home,
        hook_ready=hook_ready,
        name_to_uid=name_result.mapping,
        name_collision_names=name_result.colliding_names,
        name_collision_pages=name_result.colliding_pages,
    )


def _non_abstention_probes() -> tuple[Probe, ...]:
    return tuple(p for p in build_corpus("core").probes if p.expected_uids)


#: The coverage-invariant tests below assert every grep-reachable
#: `expected_uids` page appears in recall's top `_TOP_K` (5). `aggregation`
#: probes (issue athenaeum#1780) are excluded: the class's correct sets are
#: deliberately sized 5-8 pages, larger than `_TOP_K`, because a hard top-k
#: cap's inability to return them all IS the property the class exists to
#: measure (grade_coverage's fractional score, not a pass/fail top-k
#: membership check) -- asserting every one of them lands in a 5-slot window
#: would fail every aggregation probe by construction, regardless of
#: retrieval quality, which is a different claim than the
#: retrieval-side-miss debt `_FTS5_XFAIL`/`_VECTOR_XFAIL` track below.
#: `test_print_per_probe_class_summary` still iterates every class,
#: aggregation included, since it only prints and asserts nothing.
_COVERAGE_INVARIANT_PROBES: tuple[Probe, ...] = tuple(
    p for p in _non_abstention_probes() if p.probe_class != "aggregation"
)
_PROBE_IDS: tuple[str, ...] = tuple(p.id for p in _COVERAGE_INVARIANT_PROBES)


def _probe_by_id(corpus: Corpus, probe_id: str) -> Probe:
    return next(p for p in corpus.probes if p.id == probe_id)


# ---------------------------------------------------------------------------
# Retrieval-side misses found by a real run of this module (issue
# athenaeum#1770 AC4) against the current corpus/index. DO NOT edit the
# fixtures or this test to make these pass -- a fix belongs in
# src/athenaeum/search.py or the recall query path, tracked separately (see
# the PR body / docs/design/native-memory-baseline.md §5). Each entry is
# marked xfail(strict=True): a case that starts passing flips to an XPASS,
# which is the signal to remove it from this set.
# ---------------------------------------------------------------------------

#: fts5 backend, measured 2026-09-17. ``confidentiality_rule`` and
#: ``budget_threshold_current`` (both scales) were carried forward from
#: develop @ 5693c1c7 pending re-verification against the rebased index --
#: re-measured here (PR athenaeum#1807) and confirmed PASSING at both
#: scales, so they are REMOVED from this set per the strict xfail contract
#: below (an entry that starts passing is the signal to remove it, not to
#: keep it around). athenaeum#1789's FTS5 fix (body indexed, weighted bm25,
#: ``current``/``currently`` stopworded -- see ``src/athenaeum/search.py``'s
#: ``FTS5Backend``) is what clears them: their query's distinguishing terms
#: (``engagement``/``details``/``another`` for the first, ``lead``/
#: ``ceiling`` for the second) exist only in the page BODY, which FTS5
#: never indexed before that fix.
#:
#: The rebase onto athenaeum#1792 also surfaced a real regression on this
#: same body-weight knob: at the pre-rebase body weight (0.4),
#: ``person-rowan-wrenfield`` (a body-only match -- its own page prose
#: describes the eponymous repo) re-entered ``repo_not_person``'s top 5 at
#: `core` scale, breaking the disambiguation guard
#: (``test_person_repo_disambiguation_excludes_wrong_page_fts5``). Fixed by
#: lowering ``FTS5Backend._BM25_WEIGHTS``'s body component from 0.4 to
#: 0.15 -- see that constant's own comment in ``src/athenaeum/search.py``
#: for the sweep that found the safe window (0.1-0.3, both scales) and the
#: re-verification that no other ``_FTS5_XFAIL`` entry changed status at
#: 0.15.
#:
#: ``("core", "former_client_not_current")`` is ADDED by athenaeum#1789 --
#: NOT a regression this fix introduced, but a PRE-EXISTING latent failure
#: this fix exposed. Measured before this change: all six ``client-*``
#: retainer pages (three expected, three from unrelated follow_through
#: fixtures that happen to share every matched term/tag) scored IDENTICAL
#: bm25 to four decimal places (-4.7969), and the three expected pages
#: happened to win only because SQLite preserves insertion order on exact
#: ties and ``_iter_wiki_entries`` inserts in ``sorted(os.listdir(...))``
#: order -- ``client-alderway`` < ``client-atlas`` < ``client-bluewater`` <
#: ``client-castleford`` < ... alphabetically. That was never a ranking
#: signal; it was an accident of build order that any change to the score
#: function (this one, or the sibling hybrid-ranking lane's) can reshuffle.
#: Body indexing broke the tie for real (``client-bluewater``'s longer body
#: -- it quotes its retainer terms verbatim -- now scores fractionally lower
#: under bm25's length normalization), dropping it out of the top 5. Adding
#: a secondary ``ORDER BY ..., filename`` to restore the old order was
#: considered and rejected: it would encode alphabetical position as
#: relevance and make the fragility permanent and invisible instead of
#: named here.
#:
#: ``medium``/``surname_is_ambiguous`` and ``medium``/``former_client_not_current``
#: remain xfailed: distractor pages purpose-built to share the probe's
#: vocabulary (``dis-surname_is_ambiguous-*``, ``dis-former_client_not_current-*``)
#: match on NAME as well as body and are not reliably separable from the
#: genuine answer pages by lexical signal alone -- ``person-ilva-wrenfield``
#: and ``person-tovah-wrenfield`` score IDENTICAL to each other (another
#: exact tie) two-to-three ranks behind the distractor block.
_FTS5_XFAIL: frozenset[tuple[str, str]] = frozenset(
    {
        ("core", "former_client_not_current"),
        ("medium", "surname_is_ambiguous"),
        ("medium", "former_client_not_current"),
    }
)

#: vector backend -- measured 2026-09-17 against athenaeum#1792's
#: reciprocal-rank-fusion hybrid (fuses a WIDENED vector list with a
#: widened FTS5 list, both re-queried at `_HYBRID_CANDIDATE_POOL` width
#: over the same index root, each with its own relevance floor applied
#: before fusion -- see ``athenaeum.mcp_server.recall_search``'s hybrid
#: block and ``athenaeum.search.reciprocal_rank_fusion``). Original
#: baseline (pre-athenaeum#1789): 49 cases, pre-fusion. Post-athenaeum#1792
#: fusion, pre-athenaeum#1789 body-indexing: 17 cases (11 of those tracked
#: separately by athenaeum#1800 -- FTS5's own top-5 reaches the page but
#: RRF's scoring still crowds it out; see that issue for the
#: weighting/interleaving options considered and rejected).
#:
#: IMPORTANT measurement note: under the default (offline) pytest suite,
#: the vector backend's "semantic" ranking is NOT a real embedding model --
#: for BOTH the index build and every query. ``tests/conftest.py``'s
#: autouse ``_offline_embedding_function`` fixture (issue athenaeum#1091)
#: replaces chromadb's real MiniLM model with
#: ``tests.offline_embeddings.OfflineONNXMiniLMStub`` for query-time calls
#: inside a test body, and this module's own ``scale_fixture`` (issue
#: athenaeum#1851) applies the SAME stand-in directly around
#: ``build_index``, following ``tests/test_retrieval_golden_1420.py``'s
#: ``golden_caches`` pattern -- so index and query share one deterministic
#: hashing-trick BAG-OF-WORDS embedding, lexical like FTS5, just scored
#: differently.
#:
#: Issue athenaeum#2023 (why ``[medium-spend_approver_named]`` once ranked
#: differently on identical SHAs): the embeddings above were always
#: deterministic -- every per-page distance was byte-identical across the
#: two CI attempts -- but chromadb's HNSW index was built with its default
#: ``hnsw:search_ef`` of 100, an APPROXIMATE search whose misses depend on
#: the (non-deterministic, even single-threaded) graph build order. Five
#: fresh builds of the ``medium`` index here returned five different
#: top-8 neighbour sets for that probe's query, one of them missing the
#: three closest pages outright. ``VectorBackend.build_index`` now creates
#: the collection with ``VectorBackend._HNSW_SEARCH_EF`` (exact for a
#: corpus this size; five fresh builds now return the identical set and
#: match an exhaustive brute-force ranking), so no fixture-side seeding or
#: tie-breaking is needed. The set below was re-measured under that exact
#: search via ``pytest -rA``: every entry still fails on its own terms and
#: none XPASSes, so it is unchanged.
#:
#: Before athenaeum#1851: ``scale_fixture`` is module-scoped, but the
#: conftest patch above is function-scoped autouse -- pytest instantiates
#: a broader-scope fixture before the narrower-scope autouse fixtures of
#: the first test that needs them, so the index was built with the REAL
#: model while every query used the stand-in. That mismatched instrument
#: corrupted every number that used to live in this comment and, in a
#: network-restricted environment, aborted the whole module outright
#: (``httpx.ConnectError`` fetching the ONNX model during the build). All
#: numbers below are re-measured on the corrected, fully-offline
#: instrument (``pytest -rA`` over this module, issue athenaeum#1851: 25
#: entries before -> 8 after -- 19 removed as ``XPASS(strict)``, 2 added as
#: genuine misses not previously tracked, ``("core",
#: "keelbridge_programme_scope")`` and ``("medium",
#: "regional_office_onboarding_lesson")`` -- see the PR body for the full
#: per-entry accounting). A standalone script importing ``athenaeum``
#: directly still uses the REAL network-downloaded model and will show
#: DIFFERENT results that do not reflect what CI actually runs -- verify
#: any future change to this set through pytest, never a standalone
#: script.
#:
#: athenaeum#1789 (FTS5 body-indexing) landed, then rebasing onto
#: athenaeum#1792 exposed a cross-lane interaction: the fusion's FTS5 arm
#: consumes FTS5's ranking, and once FTS5 could see page body content that
#: ranking shifted. **Corrected finding (Quine review of PR athenaeum#1807):** an
#: A/B against `develop` @ e2ee32ef showed ALL FOUR of
#: ``person_not_repo``/``ratecard_tooling_owner``/``keelbridge_programme_scope``
#: (core) and ``callum_drews_last_contact`` (medium) PASS on develop and
#: FAIL on this branch. These are regressions THIS ISSUE introduced, not
#: cases inherited from a later rebase onto athenaeum#1779's long_page
#: tier -- an earlier version of this comment attributed two of them to
#: that rebase; that attribution was wrong. A sweep of ``_BM25_WEIGHTS``'s
#: body component (0.001 through 1.0) could not clear all four without
#: breaking the coverage fix the six ORIGINALLY-reported gains depend on --
#: the two goals pull the same knob in opposite directions.
#:
#: ROOT-CAUSE MECHANISM, established by a second, more precise A/B: it is
#: NOT the column weights. Restricting the MATCH to the identical five
#: metadata columns on BOTH develop's 7-column table and this branch's
#: 8-column table (``body`` added, present but never matched under the
#: restriction), and scoring both with the IDENTICAL bare ``rank``
#: expression, still produces DIFFERENT scores for the same document: one
#: probe's expected page scored -23.2 (rank 1) on develop's schema and
#: -7.5 (rank 5) on this schema. SQLite FTS5's bm25 statistics are
#: TABLE-WIDE, not query-scoped -- merely adding the ``body`` column
#: changes bm25's corpus-level normalization for every other column,
#: whether or not a given query's MATCH ever reaches ``body``. This means
#: NO column-filter-based ``metadata_only`` query, at any weight, can
#: reproduce develop's ranking byte-for-byte while ``body`` lives in the
#: same FTS5 table -- true byte-parity would need a genuinely separate
#: metadata-only table/index (its own manifest/incremental-build/schema-
#: version machinery), which is a real second-index design, out of this
#: fix's scope. See ``FTS5Backend.query``'s ``metadata_only`` docstring
#: for the full A/B (schemas, scores, query string, DB paths).
#:
#: FIX: ``FTS5Backend.query``'s ``metadata_only`` parameter (issue
#: athenaeum#1789), wired into ``recall_search``'s hybrid FTS5 arm ONLY --
#: direct FTS5 recall (``search_backend="fts5"``) keeps full body indexing
#: and the coverage fix unconditionally. Uses FTS5's own
#: ``{col1 col2}: (query)`` column-filter syntax (parenthesized -- see the
#: FTS5Backend.query docstring for a real bug this caught: unparenthesized,
#: the filter binds only the FIRST OR-clause and silently lets every other
#: term match unrestricted, including body) to exclude ``body`` from the
#: MATCH for that one caller. Scores with the SAME ``_BM25_WEIGHTS``
#: profile the non-metadata_only path uses -- bare ``rank`` was tried and
#: measured WORSE (28 (scale, probe) failures across the full probe set
#: vs 20 with the weighted profile), given that true byte-parity is
#: already ruled out by the mechanism above.
#:
#: RESULT: cleared the ``core`` disambiguation-guard regression outright
#: (``test_person_repo_disambiguation_excludes_wrong_page_vector`` --
#: asserted separately, not in this set). Did NOT clear the other three
#: named regressions, or the six originally-reported gains in full -- see
#: the entries and their own notes below for exactly what changed.
_VECTOR_XFAIL: frozenset[tuple[str, str]] = frozenset(
    {
        # Issue athenaeum#1851: re-derived on the corrected (fully-offline
        # build+query) instrument via `pytest -rA`. Every entry below is a
        # genuine assertion failure on that run, not an `XPASS(strict)`
        # carried over from the old mismatched-embedder measurement --
        # the 19 `XPASS(strict)` cells the old set carried (all six
        # `_content_terms`-heavy single-term probes plus most of the
        # medium-scale corpus-shift entries) are removed outright, since a
        # `strict=True` xfail on a probe that now passes is itself a
        # failure.
        ("core", "former_client_not_current"),
        # Issue athenaeum#1851: genuine miss on the corrected instrument,
        # not previously tracked (the pre-fix set never saw this cell fail
        # on its own terms -- the old, mismatched-embedder build produced a
        # different ranking here). `project-keelbridge-rollout` does not
        # surface in the fused top 5 for this query at `core` scale; see
        # the `medium`/vector entry below for the same probe pair crowding
        # out the same way at the larger scale.
        ("core", "keelbridge_programme_scope"),
        # Coverage case at medium scale: one of two expected pages
        # (``project-pricing-review``) drops out of the fused top 5
        # entirely, crowded out under the lexical-hash stand-in (see the
        # module-level measurement note above).
        ("medium", "person_not_repo"),
        ("medium", "surname_is_ambiguous"),
        ("medium", "former_client_not_current"),
        ("medium", "keelbridge_programme_scope"),
        # Issue athenaeum#1781 (item G): the stale page's forbidden-token
        # rewrite (Quine review: the token must be the stale fact's own
        # name, not a bolt-on marker) legitimately shares more vocabulary
        # with the query than before, and the retraction page's body,
        # while grep-reachable, does not surface in vector recall's top 5
        # at this scale under the lexical-hash stand-in.
        ("medium", "invoicing_api_pagination_workaround"),
        # Issue athenaeum#1851: genuine miss on the corrected instrument,
        # not previously tracked -- the old, mismatched-embedder build
        # produced a different ranking for this cell. Measured via
        # `pytest -rA`, not inferred.
        ("medium", "regional_office_onboarding_lesson"),
        # Displaced by the athenaeum#2303 corpus growth (CI run 42112082139,
        # PR athenaeum#2345): both of this multi_hop probe's expected pages
        # (`project-portal-refresh`, `person-hana-lindqvist`) dropped out of
        # vector recall's top 5 at `core` scale after 13-unprompted-push.yaml
        # grew from 9 to 36 core pages. Ruled out a lexical collision from
        # one of the 27 new pages before adding this entry, per this
        # module's own convention that a colliding new page gets REWORDED,
        # not xfailed: grepped 13-unprompted-push.yaml for this probe's
        # grep/distractor terms (`client`, `facing`, `portal`, `project`,
        # `launch`) and its query's design/reviewer vocabulary
        # (`design`, `reviewer`, `surface`) -- zero hits. The only
        # incidental overlaps are generic English words ("client", "ship",
        # "review") used in unrelated prose on unrelated pages (cache
        # tenant isolation, a rate-limit decision, a TLS-pin decision), none
        # of which are thematically close to a client-facing design-review
        # cadence. `core` scale has no distractor/ballast tier -- every
        # core page competes directly -- so this reads as the 27 added
        # pages diluting the vector index generally, not one page crowding
        # out `project-portal-refresh` specifically. Cited against
        # athenaeum#2303, which is the real and already-filed cause; a
        # dedicated follow-up distinct from athenaeum#1770's umbrella is
        # reported through the lane-filed-findings channel rather than
        # opened from inside a build lane, so substitute its number here
        # once it exists.
        ("core", "portal_design_reviewer"),
    }
)

#: Non-strict subset of :data:`_VECTOR_XFAIL` (issue athenaeum#2303
#: follow-up): entries measured as an XPASS after the athenaeum#2303
#: corpus growth, but close enough to the top-5 boundary that a future
#: index-build nondeterminism (see `VectorBackend._HNSW_SEARCH_EF`'s own
#: exact-search fix above -- exact search removed the NONDETERMINISTIC
#: case, not variance near a cutoff) could flip the measurement again
#: without warning. A `strict=True` xfail that flips run to run is worse
#: than either terminal state, so these stay marked non-strict until a
#: repeat measurement confirms the pass is stable, rather than removed
#: from `_VECTOR_XFAIL` outright.
_VECTOR_XFAIL_NONSTRICT: frozenset[tuple[str, str]] = frozenset(
    {
        # CI run 42112082139 (PR athenaeum#2345): athenaeum#1770's `medium`/vector
        # miss for this probe no longer reproduces as a hard failure after
        # the athenaeum#2303 corpus growth -- measured
        # recall_ranks={"notice-invoicing-api-batch-fetch": 4}, rank 4 of
        # the 5-wide top-k window. Within the window, but one slot from
        # the edge, so this is downgraded to non-strict rather than
        # removed outright; promote to a clean removal once a second,
        # independent measurement confirms the rank holds.
        ("medium", "invoicing_api_pagination_workaround"),
    }
)


# ---------------------------------------------------------------------------
# The coverage invariant -- fts5
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("probe_id", _PROBE_IDS)
def test_recall_covers_grep_reachable_expected_pages_fts5(
    request: pytest.FixtureRequest, scale_fixture: _ScaleFixture, probe_id: str
) -> None:
    """AC1/AC2 (issue athenaeum#1770): every expected page a grep baseline
    reaches must also be in recall's fts5 result set. On failure, names the
    probe, the expected uid, the grep terms that reached it, and recall's
    top hits with scores."""
    fx = scale_fixture
    if (fx.corpus.scale, probe_id) in _FTS5_XFAIL:
        request.node.add_marker(
            pytest.mark.xfail(
                strict=True,
                reason=(
                    f"athenaeum#1770: measured retrieval-side miss "
                    f"(fts5, {fx.corpus.scale}, {probe_id})"
                ),
            )
        )
    probe = _probe_by_id(fx.corpus, probe_id)
    measurement = _measure(
        scale=fx.corpus.scale,
        backend="fts5",
        probe=probe,
        corpus=fx.corpus,
        wiki_root=fx.wiki_root,
        cache_dir=fx.fts5_cache_dir,
        knowledge_root=fx.knowledge_root,
        hook_home=fx.hook_home,
        hook_ready=fx.hook_ready,
        name_to_uid=fx.name_to_uid,
        hook_cache=fx.hook_cache,
    )
    _print_probe_table_row(measurement)
    missing = measurement.grep_reachable_expected - set(measurement.recall_ranked)
    assert not missing, _failure_message(measurement, missing)


# ---------------------------------------------------------------------------
# The coverage invariant -- vector (skipped when chromadb is unavailable)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _VECTOR_AVAILABLE, reason=_VECTOR_SKIP_REASON or "chromadb not installed")
@pytest.mark.parametrize("probe_id", _PROBE_IDS)
def test_recall_covers_grep_reachable_expected_pages_vector(
    request: pytest.FixtureRequest, scale_fixture: _ScaleFixture, probe_id: str
) -> None:
    """Same invariant as the fts5 test, against the ``vector`` backend --
    live hook traffic is vector by default while the grid defaults to
    fts5, so both are worth pinning independently."""
    fx = scale_fixture
    if (fx.corpus.scale, probe_id) in _VECTOR_XFAIL:
        cell = (fx.corpus.scale, probe_id)
        request.node.add_marker(
            pytest.mark.xfail(
                strict=cell not in _VECTOR_XFAIL_NONSTRICT,
                reason=(
                    f"athenaeum#1770: measured retrieval-side miss "
                    f"(vector, {fx.corpus.scale}, {probe_id})"
                ),
            )
        )
    assert fx.vector_cache_dir is not None  # guaranteed by the skipif above
    probe = _probe_by_id(fx.corpus, probe_id)
    measurement = _measure(
        scale=fx.corpus.scale,
        backend="vector",
        probe=probe,
        corpus=fx.corpus,
        wiki_root=fx.wiki_root,
        cache_dir=fx.vector_cache_dir,
        knowledge_root=fx.knowledge_root,
        hook_home=fx.hook_home,
        hook_ready=fx.hook_ready,
        name_to_uid=fx.name_to_uid,
        hook_cache=fx.hook_cache,
    )
    _print_probe_table_row(measurement)
    missing = measurement.grep_reachable_expected - set(measurement.recall_ranked)
    assert not missing, _failure_message(measurement, missing)


@pytest.mark.skipif(not _VECTOR_AVAILABLE, reason=_VECTOR_SKIP_REASON or "chromadb not installed")
def test_vector_index_built_with_offline_stand_in(scale_fixture: _ScaleFixture) -> None:
    """AC (issue athenaeum#1851): the vector index ``scale_fixture`` built
    and a query issued in THIS test body both go through the same
    embedder -- ``tests.offline_embeddings.OfflineONNXMiniLMStub``, applied
    at build time by the local ``MonkeyPatch`` around ``build_index`` in
    ``scale_fixture``, and at query time by ``tests/conftest.py``'s
    function-scoped autouse ``_offline_embedding_function``.

    Querying a stored document with its own text must return that document
    at rank 1 with distance ~0 -- that only holds when index and query
    share an embedder. A positive control queries with unrelated text and
    asserts the distance is NOT near 0, so the rank-1/distance~0 assertion
    above cannot be trivially true for any query.
    """
    import chromadb

    from athenaeum.search import _VECTOR_COLLECTION, _VECTOR_DIR

    fx = scale_fixture
    assert fx.vector_cache_dir is not None  # guaranteed by the skipif above
    client = chromadb.PersistentClient(path=str(fx.vector_cache_dir / _VECTOR_DIR))
    collection = client.get_collection(_VECTOR_COLLECTION)

    stored = collection.get(limit=1, include=["documents"])
    assert stored["ids"], f"empty vector collection at scale={fx.corpus.scale!r}"
    doc_id = stored["ids"][0]
    doc_text = stored["documents"][0]

    same = collection.query(query_texts=[doc_text], n_results=1)
    assert same["ids"][0][0] == doc_id, (
        f"scale={fx.corpus.scale!r}: querying the stored document's own "
        f"text did not return it at rank 1 -- index build and query "
        f"embedder must match (athenaeum#1851): got {same['ids'][0]!r}, "
        f"expected {doc_id!r}"
    )
    same_distance = same["distances"][0][0]
    assert same_distance == pytest.approx(0.0, abs=1e-4), (
        f"scale={fx.corpus.scale!r}: same-text query distance "
        f"{same_distance!r} is not near 0 -- index/query embedder mismatch"
    )

    # Positive control: unrelated query text must NOT come back near-zero
    # distance, so the assertion above isn't vacuously true for any query.
    unrelated = collection.query(
        query_texts=["zzqv unrelated xx placeholder blorp unmatched filler token"],
        n_results=1,
    )
    unrelated_distance = unrelated["distances"][0][0]
    assert unrelated_distance > 1e-2, (
        f"scale={fx.corpus.scale!r}: unrelated-text query distance "
        f"{unrelated_distance!r} unexpectedly near 0 (positive control failed)"
    )


# ---------------------------------------------------------------------------
# Disambiguation win, asserted (issue athenaeum#1792 AC2) -- person_not_repo /
# repo_not_person. Previously this was only a PRINTED column
# (`_ProbeMeasurement.must_not_rank_surfaced`); this asserts it directly for
# both probes on both backends, so a regression in either ranker fails CI
# instead of requiring a human to read the precision table.
# ---------------------------------------------------------------------------

_PERSON_REPO_PROBE_IDS: tuple[str, ...] = ("person_not_repo", "repo_not_person")


@pytest.mark.parametrize("probe_id", _PERSON_REPO_PROBE_IDS)
def test_person_repo_disambiguation_excludes_wrong_page_fts5(
    scale_fixture: _ScaleFixture, probe_id: str
) -> None:
    """athenaeum#1792 AC2: the wrong page of the person/repo pair -- the
    probe's own ``must_not_rank`` uid -- must stay out of recall's top
    ``_TOP_K`` on the fts5 backend. A bare keyword search cannot tell
    "Rowan Wrenfield the person" from "rowanwrenfield the repo" (both
    probes' queries share every distractor term); this is the win a
    smarter ranker is worth having over grep, per PR athenaeum#1771's
    finding."""
    fx = scale_fixture
    probe = _probe_by_id(fx.corpus, probe_id)
    assert len(probe.must_not_rank) == 1
    wrong_uid = probe.must_not_rank[0]
    ranked = _recall_ranked_uids(
        fx.wiki_root, probe.query, search_backend="fts5", cache_dir=fx.fts5_cache_dir
    )
    assert wrong_uid not in ranked, (
        f"probe={probe_id!r} scale={fx.corpus.scale!r} backend='fts5': "
        f"{wrong_uid!r} (must_not_rank) surfaced in recall's top {_TOP_K}: {ranked!r}"
    )


@pytest.mark.skipif(not _VECTOR_AVAILABLE, reason=_VECTOR_SKIP_REASON or "chromadb not installed")
@pytest.mark.parametrize("probe_id", _PERSON_REPO_PROBE_IDS)
def test_person_repo_disambiguation_excludes_wrong_page_vector(
    scale_fixture: _ScaleFixture, probe_id: str
) -> None:
    """Same assertion as the fts5 test above, against the vector backend --
    the backend live hook traffic actually uses, and the one issue
    athenaeum#1792's hybrid rank fusion must not regress: a hybrid that
    fused in the wrong page just because fts5 might rank it (it does not,
    for this probe pair) would silently undo this win."""
    fx = scale_fixture
    assert fx.vector_cache_dir is not None  # guaranteed by the skipif above
    probe = _probe_by_id(fx.corpus, probe_id)
    wrong_uid = probe.must_not_rank[0]
    ranked = _recall_ranked_uids(
        fx.wiki_root, probe.query, search_backend="vector", cache_dir=fx.vector_cache_dir
    )
    assert wrong_uid not in ranked, (
        f"probe={probe_id!r} scale={fx.corpus.scale!r} backend='vector': "
        f"{wrong_uid!r} (must_not_rank) surfaced in recall's top {_TOP_K}: {ranked!r}"
    )


# ---------------------------------------------------------------------------
# Per-probe-class summary (printed only -- issue athenaeum#1770 scope
# refinement item: one row per probe class)
# ---------------------------------------------------------------------------


# Nightly tier: printed measurement tables (doc input), not gates. The one
# real assertion the precision table carried, the hybrid-knob wiring check,
# runs in the default selection as test_vector_hybrid_override_changes_ranking.
@pytest.mark.nightly
def test_print_per_probe_class_summary(scale_fixture: _ScaleFixture) -> None:
    """Not an assertion -- a printed summary table, one row per probe
    class, of expected pages reached by grep/recall/hook and irrelevant
    pages returned by each, for the fts5 backend at this scale. Copied
    (for ``core``/``fts5``, the grid's own default) into
    ``docs/design/native-memory-baseline.md`` §5 as a caveat on the
    ``push_breadcrumb*`` arms."""
    fx = scale_fixture
    by_class: dict[str, list[_ProbeMeasurement]] = {}
    for probe in _non_abstention_probes():
        measurement = _measure(
            scale=fx.corpus.scale,
            backend="fts5",
            probe=probe,
            corpus=fx.corpus,
            wiki_root=fx.wiki_root,
            cache_dir=fx.fts5_cache_dir,
            knowledge_root=fx.knowledge_root,
            hook_home=fx.hook_home,
            hook_ready=fx.hook_ready,
            name_to_uid=fx.name_to_uid,
            hook_cache=fx.hook_cache,
        )
        by_class.setdefault(probe.probe_class, []).append(measurement)

    print(
        f"\nname_to_uid collisions (athenaeum#1790) -- scale={fx.corpus.scale}: "
        f"{fx.name_collision_names} colliding names, {fx.name_collision_pages} pages "
        "excluded from the hook_reached/hook_irrelevant columns below"
    )
    print(f"\nPer-probe-class summary -- scale={fx.corpus.scale} backend=fts5")
    print(
        "| probe_class | probes | expected | grep_reached | recall_reached | "
        "hook_reached | grep_irrelevant | recall_irrelevant | hook_irrelevant |"
    )
    for probe_class in sorted(by_class):
        rows = by_class[probe_class]
        n_expected = sum(len(m.expected) for m in rows)
        grep_reached = sum(len(m.grep_reachable_expected) for m in rows)
        recall_reached = sum(len(m.expected & set(m.recall_ranked)) for m in rows)
        hook_reached = sum(len(m.expected & set(m.hook_ranked)) for m in rows)
        grep_irrelevant = sum(m.grep_irrelevant_count for m in rows)
        recall_irrelevant = sum(m.recall_irrelevant_count for m in rows)
        hook_irrelevant = sum(m.hook_irrelevant_count for m in rows)
        print(
            f"| {probe_class} | {len(rows)} | {n_expected} | {grep_reached} | "
            f"{recall_reached} | {hook_reached} | {grep_irrelevant} | "
            f"{recall_irrelevant} | {hook_irrelevant} |"
        )
    assert by_class  # sanity: the corpus must carry at least one probe class


# ---------------------------------------------------------------------------
# Precision/recall/contamination tables + cap signal (issue athenaeum#1782)
# ---------------------------------------------------------------------------

#: (variant label, real search_backend, recall_search config override).
#: ``vector-hybrid-off`` is the ONLY way this module measures
#: ``recall.hybrid: false`` (issue athenaeum#1792's opt-out) -- fts5 never
#: consults the hybrid knob at all (``resolve_recall_hybrid``'s own
#: docstring: "Only the vector dispatch path ever calls this").
_BACKEND_VARIANTS: tuple[tuple[str, str, dict[str, object] | None], ...] = (
    ("fts5", "fts5", None),
    ("vector-hybrid-on", "vector", None),
    ("vector-hybrid-off", "vector", {"recall": {"hybrid": False}}),
)


def _relevance_cache_dir(fx: _ScaleFixture, backend: str) -> Path:
    return fx.fts5_cache_dir if backend == "fts5" else fx.vector_cache_dir  # type: ignore[return-value]


def _build_probe_relevance(*, probe: Probe, retrieved: Sequence[str]) -> ProbeRelevance:
    return ProbeRelevance(
        expected=frozenset(probe.expected_uids),
        must_not_rank=frozenset(probe.must_not_rank),
        retrieved=tuple(retrieved),
    )


@pytest.mark.skipif(not _VECTOR_AVAILABLE, reason=_VECTOR_SKIP_REASON or "chromadb not installed")
def test_vector_hybrid_override_changes_ranking(
    scale_fixture: _ScaleFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wiring self-check, extracted from the nightly precision table below:
    ``config={"recall": {"hybrid": False}}`` must actually reach the vector
    backend, so hybrid-on and hybrid-off rank differently for at least one
    probe. If they never differ, the override is silently not landing (for
    example because ``ATHENAEUM_RECALL_HYBRID`` is set in the environment
    and outranks it, hence the ``delenv``). Stops at the first probe that
    differs, so it costs a few vector queries, not a sweep."""
    monkeypatch.delenv("ATHENAEUM_RECALL_HYBRID", raising=False)
    fx = scale_fixture
    assert fx.vector_cache_dir is not None  # guaranteed by the skipif above
    hybrid_off: dict[str, object] = {"recall": {"hybrid": False}}
    probes = _non_abstention_probes()
    assert probes  # positive control: an empty loop would pass vacuously
    for probe in probes:
        on = _recall_ranked_uids(
            fx.wiki_root, probe.query, search_backend="vector", cache_dir=fx.vector_cache_dir
        )
        off = _recall_ranked_uids(
            fx.wiki_root,
            probe.query,
            search_backend="vector",
            cache_dir=fx.vector_cache_dir,
            config=hybrid_off,
        )
        if on != off:
            return
    pytest.fail(
        f"scale={fx.corpus.scale!r}: vector-hybrid-on and vector-hybrid-off produced "
        "IDENTICAL rankings for every probe -- the config={'recall': {'hybrid': False}} "
        "override is not landing (check ATHENAEUM_RECALL_HYBRID and resolve_recall_hybrid's "
        "precedence)"
    )


@pytest.mark.nightly
def test_print_precision_contamination_tables_and_cap_signal(
    scale_fixture: _ScaleFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue athenaeum#1782: recall/precision/contamination for every
    non-abstention probe at this scale, for grep / recall@default(top-5) /
    hook@3, across three backend variants -- ``fts5``, ``vector`` with RRF
    hybrid on (production default, issue athenaeum#1792), ``vector`` with
    hybrid off (the opt-out the same issue added) -- printed per probe
    class and pooled, plus the two cap-signal quantities
    eval-wave-2-spec.md section5.3 asks issue athenaeum#1783's ruling to
    read off this table.

    **Printed only, never asserted on the metric values themselves** --
    same convention as this module's other tables; deciding or
    implementing the cap is issues J/K, out of this issue's scope. The one
    thing this DOES assert is a wiring self-check: across every probe and
    scale, ``vector-hybrid-on`` and ``vector-hybrid-off`` must differ
    somewhere, or the ``config={"recall": {"hybrid": False}}`` override
    documented on :func:`_recall_ranked_uids` is silently not landing (for
    example because ``ATHENAEUM_RECALL_HYBRID`` is set in the environment
    and outranks it -- see the ``monkeypatch.delenv`` below).
    """
    monkeypatch.delenv("ATHENAEUM_RECALL_HYBRID", raising=False)
    fx = scale_fixture
    probes = _non_abstention_probes()

    # issue athenaeum#1790, Quine must-fix 3: this function is the
    # documented entry point issue athenaeum#1783's ruling is told to run
    # (see this function's own docstring / the module docstring) -- the
    # name_to_uid collision exclusion count belongs here too, not only on
    # test_print_per_probe_class_summary, so a reader who runs ONLY this
    # table still sees it.
    print(
        f"\nname_to_uid collisions (athenaeum#1790) -- scale={fx.corpus.scale}: "
        f"{fx.name_collision_names} colliding names, {fx.name_collision_pages} pages "
        f"excluded from the hook@{_HOOK_TOP_K} columns below"
    )

    # grep and the hook are backend-independent (the hook always runs the
    # SAME real subprocess, or the same fts5 n=3 fallback, regardless of
    # which recall backend variant is under measurement here) -- computed
    # once per probe and reused across all three variants rather than
    # tripling ~1000-page grep scans and hook subprocess spawns for no new
    # information.
    grep_by_probe: dict[str, dict[str, set[str]]] = {}
    hook_by_probe: dict[str, list[str]] = {}
    hook_real_count = 0
    hook_fallback_count = 0
    for probe in probes:
        grep_by_probe[probe.id] = _grep_hits(fx.corpus, probe.query)
        hook_ranked, hook_is_real = _hook_ranked_uids(
            knowledge_root=fx.knowledge_root,
            hook_home=fx.hook_home,
            query=probe.query,
            hook_ready=fx.hook_ready,
            name_to_uid=fx.name_to_uid,
            wiki_root=fx.wiki_root,
            fts5_cache_dir=fx.fts5_cache_dir,
        )
        hook_by_probe[probe.id] = hook_ranked
        if hook_is_real:
            hook_real_count += 1
        else:
            hook_fallback_count += 1

    # Should-fix (Quine review): the hook column's own evidence -- how many
    # of the per-probe hook@3 measurements above are the REAL
    # user-prompt-recall.sh subprocess vs. the offline fts5 n=3 fallback
    # (issue athenaeum#1770 item 1) -- was computed and then discarded here
    # in the first draft.
    print(
        f"hook@{_HOOK_TOP_K} evidence -- scale={fx.corpus.scale}: {hook_real_count} probes via "
        f"the real hook subprocess, {hook_fallback_count} via the fts5 "
        f"n={_HOOK_TOP_K} fallback"
    )

    vector_hybrid_on_ranked: dict[str, list[str]] = {}
    vector_hybrid_off_ranked: dict[str, list[str]] = {}

    for variant, backend, config in _BACKEND_VARIANTS:
        if backend == "vector" and fx.vector_cache_dir is None:
            print(
                f"\nprecision/contamination table -- scale={fx.corpus.scale} "
                f"variant={variant}: SKIPPED ({_VECTOR_SKIP_REASON or 'chromadb not installed'})"
            )
            continue
        cache_dir = _relevance_cache_dir(fx, backend)

        by_class: dict[str, dict[str, list[ProbeRelevance]]] = {}
        miss_by_class: dict[str, dict[str, list[frozenset[str]]]] = {}
        for probe in probes:
            recall_ranked = _recall_ranked_uids(
                fx.wiki_root,
                probe.query,
                search_backend=backend,
                cache_dir=cache_dir,
                config=config,
            )
            if variant == "vector-hybrid-on":
                vector_hybrid_on_ranked[probe.id] = recall_ranked
            elif variant == "vector-hybrid-off":
                vector_hybrid_off_ranked[probe.id] = recall_ranked

            grep_pr = _build_probe_relevance(
                probe=probe, retrieved=tuple(grep_by_probe[probe.id].keys())
            )
            recall_pr = _build_probe_relevance(probe=probe, retrieved=recall_ranked)
            hook_pr = _build_probe_relevance(probe=probe, retrieved=hook_by_probe[probe.id])

            per_retriever = by_class.setdefault(
                probe.probe_class, {"grep": [], "recall@5": [], "hook@3": []}
            )
            per_retriever["grep"].append(grep_pr)
            per_retriever["recall@5"].append(recall_pr)
            per_retriever["hook@3"].append(hook_pr)

            miss_map = miss_by_class.setdefault(probe.probe_class, {"recall@5": [], "hook@3": []})
            miss_map["recall@5"].append(grep_reachable_miss(grep_pr, recall_pr))
            miss_map["hook@3"].append(grep_reachable_miss(grep_pr, hook_pr))

        print(f"\nPrecision/recall/contamination -- scale={fx.corpus.scale} variant={variant}")
        print(
            "| probe_class | probes | expected | grep R/P/C | recall@5 R/P/C | "
            f"hook@{_HOOK_TOP_K} R/P/C | grep-miss@5 | grep-miss@hook{_HOOK_TOP_K} | mnr n/a |"
        )
        pooled_all: dict[str, list[ProbeRelevance]] = {"grep": [], "recall@5": [], "hook@3": []}
        pooled_miss_all: dict[str, list[frozenset[str]]] = {"recall@5": [], "hook@3": []}
        for probe_class in sorted(by_class):
            per_retriever = by_class[probe_class]
            miss_map = miss_by_class[probe_class]
            for retriever, rows in per_retriever.items():
                pooled_all[retriever].extend(rows)
            for retriever, misses in miss_map.items():
                pooled_miss_all[retriever].extend(misses)

            grep_pool = pool(per_retriever["grep"])
            recall_pool = pool(per_retriever["recall@5"], miss_map["recall@5"])
            hook_pool = pool(per_retriever["hook@3"], miss_map["hook@3"])
            print(
                f"| {probe_class} | {len(per_retriever['grep'])} | {grep_pool.expected_total} | "
                f"{fmt_rpc(grep_pool)} | {fmt_rpc(recall_pool)} | {fmt_rpc(hook_pool)} | "
                f"{recall_pool.grep_reachable_miss_total} | "
                f"{hook_pool.grep_reachable_miss_total} | {grep_pool.contamination_na_count} |"
            )

        grep_pool = pool(pooled_all["grep"])
        recall_pool = pool(pooled_all["recall@5"], pooled_miss_all["recall@5"])
        hook_pool = pool(pooled_all["hook@3"], pooled_miss_all["hook@3"])
        print(
            f"| ALL | {len(pooled_all['grep'])} | {grep_pool.expected_total} | "
            f"{fmt_rpc(grep_pool)} | {fmt_rpc(recall_pool)} | {fmt_rpc(hook_pool)} | "
            f"{recall_pool.grep_reachable_miss_total} | {hook_pool.grep_reachable_miss_total} | "
            f"{grep_pool.contamination_na_count} |"
        )

        verdict = cap_verdict(
            recall_hook3=hook_pool.recall,
            recall_recall5=recall_pool.recall,
            precision_hook3=hook_pool.precision,
            precision_recall5=recall_pool.precision,
        )
        print(
            f"cap signal -- scale={fx.corpus.scale} variant={variant} (eps={CAP_SIGNAL_EPS}, "
            f"ceiling={_HOOK_TOP_K}): "
            f"recall@hook{_HOOK_TOP_K}={fmt(hook_pool.recall)} "
            f"recall@recall5={fmt(recall_pool.recall)}\n"
            f"  precision@hook{_HOOK_TOP_K}={fmt(hook_pool.precision)} "
            f"precision@recall5={fmt(recall_pool.precision)} -> {verdict!r}"
        )

    # Wiring self-check (see docstring): the hybrid knob must actually be
    # landing, or vector-hybrid-off is measuring nothing new.
    if vector_hybrid_on_ranked and vector_hybrid_off_ranked:
        assert any(
            vector_hybrid_on_ranked[pid] != vector_hybrid_off_ranked[pid]
            for pid in vector_hybrid_on_ranked
        ), (
            f"scale={fx.corpus.scale!r}: vector-hybrid-on and vector-hybrid-off produced "
            "IDENTICAL rankings for every probe -- the config={'recall': {'hybrid': False}} "
            "override is not landing (check ATHENAEUM_RECALL_HYBRID and resolve_recall_hybrid's "
            "precedence)"
        )


# ---------------------------------------------------------------------------
# Unit tests for tests.evals.relevance_metrics -- issue athenaeum#1782 AC
# ("Unit test with a synthetic small corpus exercising all four
# quantities"). No fixture, no corpus, no recall_search call: pure
# set-arithmetic assertions against hand-built ProbeRelevance instances --
# a tiny synthetic three-page "corpus" is exactly the two uids named below.
# ---------------------------------------------------------------------------


def test_relevance_metrics_recall_precision_contamination_grep_miss() -> None:
    """Synthetic two-probe corpus exercising all four quantities issue
    athenaeum#1782 asks for: recall, precision, contamination, and
    grep-reachable miss -- both the normal case and both documented "n/a"
    edge cases (empty retrieved set, empty must_not_rank set)."""
    from tests.evals.relevance_metrics import (
        ProbeRelevance,
        grep_reachable_miss,
        pool,
    )

    # probe "p1": expected {a, b}, must_not_rank {z}. grep reaches {a, b, z}
    # (over-retrieves, as grep always does); recall@5 returns {a, z}
    # (misses b, contaminates on z); hook@3 returns {} (nothing at all).
    expected = frozenset({"a", "b"})
    mnr = frozenset({"z"})
    grep = ProbeRelevance(expected=expected, must_not_rank=mnr, retrieved=("a", "b", "z"))
    recall5 = ProbeRelevance(expected=expected, must_not_rank=mnr, retrieved=("a", "z"))
    hook3 = ProbeRelevance(expected=expected, must_not_rank=mnr, retrieved=())

    assert grep.recall() == 1.0  # both expected pages reached
    assert grep.precision() == pytest.approx(2 / 3)  # 2 of 3 retrieved are expected
    assert grep.contamination() == 1.0  # the one must_not_rank uid, fully surfaced

    assert recall5.recall() == pytest.approx(0.5)  # only "a" of {a, b}
    assert recall5.precision() == pytest.approx(0.5)  # 1 of 2 retrieved is expected
    assert recall5.contamination() == 1.0  # "z" surfaced

    # precision "n/a": nothing retrieved at all -- never a silent 0.0.
    assert hook3.recall() == 0.0
    assert hook3.precision() is None
    assert hook3.contamination() == 0.0  # must_not_rank present but not surfaced -- a real 0.0

    # grep-reachable miss: "b" is grep-reachable but missed by recall@5 AND
    # hook@3; "a" is grep-reachable and reached by recall@5 (not a miss).
    assert grep_reachable_miss(grep, recall5) == frozenset({"b"})
    assert grep_reachable_miss(grep, hook3) == frozenset({"a", "b"})

    # contamination "n/a": a probe authored with no must_not_rank set at
    # all (issue athenaeum#1777's finding) -- never a silent 1.0.
    no_mnr = ProbeRelevance(expected=expected, must_not_rank=frozenset(), retrieved=("a", "b"))
    assert no_mnr.contamination() is None

    # recall() raises on an abstention-shaped probe (no expected_uids) --
    # callers filter those out upstream via _non_abstention_probes; this
    # pins that the method itself refuses to silently return a meaningless
    # number rather than relying on callers to remember the filter.
    abstention_shaped = ProbeRelevance(
        expected=frozenset(), must_not_rank=frozenset(), retrieved=("a",)
    )
    with pytest.raises(ValueError, match="recall is undefined"):
        abstention_shaped.recall()

    # Pooling: micro-averaged over the two probes above (p1's recall5, and
    # a second probe p2 that retrieves nothing at all so its precision is
    # excluded from the pooled numerator/denominator by construction, not
    # folded in as a 0/0).
    p2_expected = frozenset({"c"})
    p2 = ProbeRelevance(expected=p2_expected, must_not_rank=frozenset(), retrieved=())
    pooled = pool([recall5, p2])
    # hits: recall5 contributes 1 ("a"), p2 contributes 0 -- expected_total
    # 2 + 1 = 3, so pooled recall = 1/3.
    assert pooled.recall == pytest.approx(1 / 3)
    # retrieved_total: recall5 contributes 2, p2 contributes 0 -- pooled
    # precision = 1/2, unaffected by p2's empty retrieval.
    assert pooled.precision == pytest.approx(0.5)
    assert pooled.precision_na_count == 1  # p2
    # must_not_rank_total: only recall5 carries one -- p2 excluded from the
    # contamination denominator/numerator entirely (n/a, counted).
    assert pooled.contamination == 1.0
    assert pooled.contamination_na_count == 1  # p2

    # PooledRelevance.contamination is None when EVERY pooled probe has no
    # authored must_not_rank set -- never a vacuous 1.0/0.0 off an
    # all-n/a group.
    p3 = ProbeRelevance(expected=frozenset({"d"}), must_not_rank=frozenset(), retrieved=("d",))
    all_na_pooled = pool([no_mnr, p3])
    assert all_na_pooled.contamination is None
    assert all_na_pooled.contamination_na_count == 2


def test_relevance_metrics_cap_verdict() -> None:
    """eval-wave-2-spec.md section5.3's trigger, all four branches."""
    from tests.evals.relevance_metrics import cap_verdict

    # recall drops materially at hook3 while precision does not improve --
    # cap is discarding relevant pages for free.
    assert (
        cap_verdict(
            recall_hook3=0.5, recall_recall5=0.8, precision_hook3=0.4, precision_recall5=0.5
        )
        == "fixed cap is cutting signal"
    )
    # recall drops materially AND precision rises at hook3 -- the cap
    # trades recall for precision rather than buying precision for free
    # (issue athenaeum#1782/athenaeum#1783 Quine review; this is this
    # PR's own core/fts5 and medium/fts5 pooled shape).
    assert (
        cap_verdict(
            recall_hook3=0.67, recall_recall5=0.74, precision_hook3=0.41, precision_recall5=0.31
        )
        == "mixed: cutting both"
    )
    # precision rises sharply at hook3 -- cap is buying real precision.
    assert (
        cap_verdict(
            recall_hook3=0.6, recall_recall5=0.65, precision_hook3=0.7, precision_recall5=0.3
        )
        == "fixed cap is cutting noise"
    )
    # neither pattern -- inconclusive.
    assert (
        cap_verdict(
            recall_hook3=0.6, recall_recall5=0.62, precision_hook3=0.4, precision_recall5=0.41
        )
        == "inconclusive"
    )
    # a None input (empty pooled group) is inconclusive by construction.
    assert (
        cap_verdict(
            recall_hook3=None, recall_recall5=0.8, precision_hook3=0.4, precision_recall5=0.5
        )
        == "inconclusive"
    )


def test_build_name_to_uid_excludes_collisions() -> None:
    """issue athenaeum#1790: a name shared by more than one page is
    excluded from the mapping entirely, with the collision counted -- not
    silently resolved to whichever page iterated last."""
    from tests.evals.relevance_metrics import build_name_to_uid

    @dataclass(frozen=True)
    class _FakePage:
        name: str
        uid: str

    pages = [
        _FakePage(name="Unique Page", uid="uid-unique"),
        _FakePage(name="Duplicate Page", uid="uid-dup-1"),
        _FakePage(name="Duplicate Page", uid="uid-dup-2"),
    ]
    result = build_name_to_uid(pages)
    assert result.mapping == {"Unique Page": "uid-unique"}
    assert result.colliding_names == 1
    assert result.colliding_pages == 2
