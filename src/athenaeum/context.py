# SPDX-License-Identifier: Apache-2.0
"""``athenaeum context`` — the agent-neutral sidecar core (issue athenaeum#1358).

One process that takes a prompt plus a session id and returns ranked
candidates plus rendered text, replacing the 5+ subprocess fan-out per turn
the shell hooks (``examples/claude-code/user-prompt-recall.sh``) used to run:
``athenaeum query-topics``, one FTS5 ``sqlite3`` query, up to three more
``sqlite3`` description lookups, an optional vector leg, and a ``jq``
envelope build.

**Import-weight contract (the load-bearing constraint of this module):**
this module, and everything it imports AT MODULE SCOPE, must never pull in
``anthropic``, ``chromadb``, or :mod:`athenaeum.librarian`. That is what lets
``import athenaeum.context`` (and the package root it necessarily runs
first, athenaeum#1360) stay under the FTS5-path wall-clock budget this
module's own guard test pins. LLM term extraction is real functionality
here, not out of scope — but it is reached through
:func:`athenaeum.query_topics.extract_topics`, which is ITSELF import-light
(it defers ``athenaeum.provider`` — the module that actually names
``anthropic`` — to inside the function body, same discipline this file
follows for its own optional legs). Do not import ``athenaeum.provider``,
``athenaeum.tiers``, ``athenaeum.batch``, or ``athenaeum.librarian`` at this
module's top level, directly or transitively, for any reason.

**Host-neutral, by design:** this module knows nothing about any host's
wrapper keys for its per-turn hook payload — Claude Code's included. It
returns one plain dict (:func:`build_context`'s return value, "the
envelope" — schema owned and versioned by athenaeum#1359, not here).
Wrapping that envelope for a specific host is an ADAPTER's job
(:mod:`athenaeum.claude_code_adapter`, since the athenaeum#1361 cutover;
``examples/claude-code/user-prompt-recall.sh`` is a thin launcher for it and
wraps nothing itself — athenaeum#1363) — never this module's. (Deliberately not named
literally here: a `grep` of this file for either of the two forbidden
wrapper-key strings must return nothing — see this issue's own acceptance
criteria and ``tests/test_context_core.py``'s literal-grep guard.)

**Selection and ranking are by relevance alone.** Issue athenaeum#1345
established this as an invariant while ``memory_tier`` was still carried on
each candidate as metadata; issue athenaeum#1514 retired that vocabulary and
removed the field from the envelope entirely (schema v2), so the invariant is
now structural rather than merely observed — there is no tier value left to
appear in a ``WHERE``/``ORDER BY`` clause or to adjust a score.

**The relevance-cap overflow breadcrumb lives here (issue athenaeum#1905).**
:func:`build_context` fetches each backend past the ceiling, to
:data:`CANDIDATE_WINDOW`, so it can count what the cap and the push-token
budget withheld and append one line saying so — "memory has N more matching
results (...) that were withheld by the relevance cap — call ``recall`` to
see them." The extra rows are counted and discarded; they are never
rendered, never scored, and never reordered, so athenaeum#1345's
relevance-alone invariant above is untouched.

Why the core and not the adapter: athenaeum#1783 put this line on the MCP
``recall`` surface (Python) and on the shell hook (awk) at once, and when
athenaeum#1361/athenaeum#1887 made :mod:`athenaeum.claude_code_adapter` the
shipped ``UserPromptSubmit`` hook the awk copy simply stopped running —
silently, since nothing asserted it. athenaeum#1894 priced the silence at
9.5 points of ``push_breadcrumb_pull``. Rendering it here, through
:mod:`athenaeum.recall_overflow` (which the MCP surface also renders
through), means every Tier-1 caller gets it by reading the value this
module already hands them, rather than by carrying a fourth copy of the
rule.

Layering: L3 service, same tier as :mod:`athenaeum.search` and
:mod:`athenaeum.push_metrics`, which this module deliberately does not
import at module scope (see the import-weight contract above).
:mod:`athenaeum.recall_overflow` IS imported at module scope, and is L1 and
stdlib-only precisely so it can be.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.context_schema import SCHEMA_VERSION
from athenaeum.recall_overflow import render_overflow_line
from athenaeum.storage import BackendKeyError, dir_view, local

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade
    from athenaeum.turn_context import PreviousTurn

log = logging.getLogger(__name__)

# Single-sourced from athenaeum.context_schema (issue athenaeum#1359 review
# finding, Seer/Sentry HIGH): this module's envelope version and the
# schema module's SCHEMA_VERSION were previously two independent literals
# both hand-set to 1, with nothing keeping them equal — a future schema
# bump in one file without the matching edit in the other would silently
# desync, and every envelope this module builds would then fail
# `context_schema.validate_envelope()`'s version check.
#
# This import adds NO marginal cost against this module's import-weight
# contract, but not for the reason `_recall_disabled`'s docstring might
# suggest at a glance: `context.py` IS `athenaeum.context`, a submodule, so
# simply reaching this line has ALREADY forced Python to run
# `athenaeum/__init__.py` (a submodule import always initializes its parent
# package first) — that cost is paid unconditionally by anyone who does
# `import athenaeum.context`, before this module's own body even starts.
# `context_schema.py` then adds nothing further: it has zero athenaeum
# imports of its own (stdlib-only, see its module docstring), so loading it
# is just reading one more small file, not a second trip through the
# package root. Contrast `_recall_disabled` below, whose avoided
# `athenaeum.killswitch` import would have added REAL marginal cost —
# killswitch.py's own chain (`athenaeum.storage.filestore`, `athenaeum.config` ->
# `yaml`) — on top of the already-paid package-root cost, on every single
# call.
ENVELOPE_VERSION = SCHEMA_VERSION

DEFAULT_BUDGET_TOKENS = 1200

#: The shipped ``search_backend`` default, duplicated here as a same-module
#: constant (issue athenaeum#2458). Same reasoning as
#: :data:`_FALLBACK_STOPWORDS` below and :func:`_recall_disabled`'s docstring:
#: a ``from athenaeum.config import resolve_search_backend`` reached on EVERY
#: call adds real marginal cost on top of the already-paid package-root cost
#: (``config.py`` pulls in ``yaml`` and ``athenaeum.models``), and this
#: module's wall-clock budget cannot afford it. Measured at ~15ms per call --
#: 30% of the 50ms delta budget
#: ``tests/test_context_core.py::test_fts5_path_wall_clock_budget`` pins,
#: enough to red that guard on a CI runner on its own.
#:
#: :func:`build_context` therefore imports the resolver ONLY when there is a
#: ``config`` to resolve from. With ``config=None`` there is nothing to
#: honour, so the resolver's default is the only answer it could return and
#: this constant is it -- identical behaviour, no import.
#:
#: This is a deliberate second copy of a value, so it is pinned:
#: ``tests/test_recall_backend_resolution.py``'s
#: ``test_context_default_backend_constant_matches_the_resolver`` asserts it
#: equals BOTH ``config_core._DEFAULTS["search_backend"]`` and
#: ``resolve_search_backend(None)``, so it cannot drift from either.
_DEFAULT_SEARCH_BACKEND = "vector"

# Baked-in minimal fallback, used ONLY when the caller supplies no stopword
# set at all (e.g. a fresh cache dir with no cached list yet). Callers that
# have `athenaeum.search.STOPWORDS` available (the canonical list, issue
# athenaeum#46) should pass it in via `stopwords=`; this module does not
# import `athenaeum.search` itself to stay import-minimal — `search.py`
# pulls in `athenaeum.storage.filestore`/`athenaeum.pii`/`athenaeum.authority`, none of
# which are needed for the read-only query this module runs.
_FALLBACK_STOPWORDS = frozenset(
    "the and for are but not you all can had was one our out has from with "
    "this that they will have been what when which while".split()
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")

#: Filename ``session-start-recall.sh`` caches the canonical stopword list
#: under, once per session (see that script's ``stopwords.txt`` mktemp+mv
#: block). Named here rather than inlined so the reader of
#: :func:`_resolve_stopwords` can see it is the shell hook's own file, not a
#: second convention invented for the core.
_STOPWORDS_CACHE_FILE = "stopwords.txt"

#: How many query terms survive truncation. ``head -8`` on BOTH of the shell
#: hook's branches (``user-prompt-recall.sh``'s LLM branch and its regex
#: branch); the core applies it after the same ``sort -u``.
_MAX_TERMS = 8

#: Shortest token either hook keeps — the shell's ``grep -E '.{3,}'``.
_MIN_TERM_LENGTH = 3


def _resolve_stopwords(cache_dir: Path) -> frozenset[str]:
    """The stopword list this call should filter with (issue athenaeum#1912).

    Mirrors ``user-prompt-recall.sh``'s own rule exactly: read the canonical
    list ``session-start-recall.sh`` caches at
    ``${CACHE_DIR}/stopwords.txt`` — written from
    ``athenaeum.search.STOPWORDS``, and rewritten every session so list
    updates propagate — and fall back to :data:`_FALLBACK_STOPWORDS` only
    when that file is missing or EMPTY (the shell's ``[ -s ... ]``).

    Reading the cached FILE is what lets this module apply the canonical list
    without importing :mod:`athenaeum.search`, whose own chain
    (``athenaeum.storage.filestore`` / ``athenaeum.pii`` / ``athenaeum.authority``) this
    module's import-weight contract (see :data:`_FALLBACK_STOPWORDS`) forbids
    on the per-turn path. The cost is one ``read_text`` of a ~1 KB file
    already in the page cache, inside the same ``cache_dir`` this call is
    about to open an SQLite index in.

    Never raises: an unreadable file degrades to the fallback, the same way
    every other best-effort read on this path does. Returning the fallback is
    always a valid answer — it is what the shell does under the identical
    condition — so there is nothing here a caller could handle better.
    """
    try:
        raw = local.text("stopwords_cache", cache_dir=cache_dir).read()
    except (OSError, local.LocalRefusal):
        # UnicodeDecodeError as well as OSError: a truncated or non-UTF-8
        # cache file is a decode failure, not an I/O one, and it must not be
        # allowed to escape. Nothing above this call has a try/except, so an
        # exception here would abort the whole retrieval -- and the packaged
        # adapter would swallow it (its own fail-safe), leaving the turn with
        # no context at all rather than a degraded one.
        return _FALLBACK_STOPWORDS
    if raw is None:
        return _FALLBACK_STOPWORDS
    words = frozenset(line.strip() for line in raw.splitlines() if line.strip())
    return words or _FALLBACK_STOPWORDS


# The single-query description render (issue athenaeum#1344, carried
# forward per athenaeum#1358's scope note): collapses any embedded
# tab/newline/CR to a space BEFORE the value leaves SQL, and clamps to 200
# *characters* (SQLite's substr/length are UTF-8-codepoint-aware for TEXT,
# not byte-aware) on a character boundary. Both must happen in SQL, in this
# order (sanitise-then-clamp), not in Python after the fact: doing it in
# Python risks reading the value with a different codec than the DB used,
# and doing clamp-then-sanitise (instead of sanitise-then-clamp) can cut a
# multi-byte sequence in half at the 200-char boundary before the collapse
# ever runs. Reused verbatim for every row read below, so the FTS5 branch
# can never disagree with itself about what a description renders as.
_DESC_EXPR = (
    "substr(replace(replace(replace(description, char(9), ' '), "
    "char(10), ' '), char(13), ' '), 1, 200)"
)


# Kill switch (issue athenaeum#379), reimplemented inline rather than
# imported from :mod:`athenaeum.killswitch`. Not a duplication of
# convenience: `athenaeum.killswitch` is a submodule of the `athenaeum`
# package, and Python must run `athenaeum/__init__.py` before any submodule
# import can complete — even athenaeum#1360's lazy-librarian fix leaves that
# `__init__.py` pulling in `athenaeum.models`/`athenaeum.storage.filestore` (pydantic +
# yaml), which alone costs most of this module's ≤127ms FTS5-path budget.
# The kill-switch check runs on EVERY call (it is the very first thing
# `build_context` does), so importing `athenaeum.killswitch` here would
# force that cost unconditionally on the hot path this module exists to
# keep lean. `killswitch.py`'s own module docstring already anticipates
# exactly this: "The shell hooks in `examples/claude-code/` reimplement
# `is_disabled` with `aspect='recall'` in a few lines of bash; keep the two
# in sync." This is that same reimplementation, in Python instead of bash,
# for the same reason. Keep in sync with `athenaeum.killswitch.is_disabled`
# / `current_state` / `_env_scope` / `_read_file_state`.
_KILLSWITCH_ENV_VAR = "ATHENAEUM_DISABLED"
_KILLSWITCH_ALL = frozenset({"1", "true", "yes", "on", "all"})
_KILLSWITCH_COMPILE = frozenset({"compile"})


def _recall_disabled(cache_dir: Path) -> bool:
    """Mirrors ``athenaeum.killswitch.is_disabled("recall", cache_dir=...)``:
    disabled only when the effective scope is ``all`` (``compile`` leaves
    recall on). Env override wins over the state file."""
    raw = os.environ.get(_KILLSWITCH_ENV_VAR)
    if raw is not None:
        val = raw.strip().lower()
        if val in _KILLSWITCH_COMPILE:
            return False  # compile-only scope leaves recall on
        if val in _KILLSWITCH_ALL:
            return True
        # unrecognised/empty -> defer to the file, same as killswitch.py
    try:
        raw_text = local.text("kill_switch", cache_dir=cache_dir).read()
    except (OSError, local.LocalRefusal):
        return False
    if raw_text is None:
        return False
    stripped = raw_text.strip()
    if not stripped:
        return True  # bare `touch $cache/disabled` -> scope "all"
    scope = "all"
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        token = str(data.get("scope", "all")).strip().lower()
        scope = token if token in ("all", "compile") else "all"
    else:
        token = stripped.splitlines()[0].strip().lower()
        scope = token if token in ("all", "compile") else "all"
    return scope == "all"


def estimate_tokens(text: str) -> int:
    """Same estimator as :func:`athenaeum.push_metrics.estimate_tokens`
    (``max(0, len(text) // 4)``), duplicated here rather than imported so
    this module never has to import :mod:`athenaeum.push_metrics` just for
    one arithmetic expression. Issue athenaeum#1362 is what wires this
    module's output *into* ``push_metrics.record_push`` for telemetry; it
    does not need this module to import that module in the other
    direction.
    """
    return max(0, len(text) // 4)


@dataclass
class Candidate:
    """One ranked page, as it will appear in the envelope's ``candidates``."""

    filename: str
    name: str
    description: str
    backend: str  # "fts5" | "vector"
    relevance: float | None  # BM25 rank for fts5; None for vector (different scale)
    audience: str
    token_cost: int = 0
    #: Issue athenaeum#1905: the page's entity ``type``, used ONLY to break
    #: the overflow breadcrumb's withheld tally down by type. Deliberately
    #: absent from :meth:`to_dict` (and therefore from the envelope's
    #: ``candidates[]``): the envelope schema is versioned, and this field
    #: is an input to one rendered line, not a new published candidate
    #: attribute. An empty value folds to ``"page"`` at tally time, the
    #: same convention :func:`athenaeum.search.apply_relevance_cap` and the
    #: shell hook's awk tally both use.
    page_type: str = ""
    #: Issue athenaeum#2538 (AC8): this candidate's parent page's display
    #: name, resolved by :func:`_resolve_parent_names` -- ``""`` (the
    #: default) for a candidate with no parent, or when no *store* was
    #: supplied to :func:`build_context` (the pre-existing "no I/O beyond
    #: the index" contract for any caller that does not opt in). Deliberately
    #: absent from :meth:`to_dict` for the SAME reason ``page_type`` is: it
    #: is an input to the rendered bullet, not a new published candidate
    #: attribute, and the envelope schema is versioned separately.
    parent_name: str = ""
    #: Issue athenaeum#2978: the score the push-path relevance floor judges
    #: this candidate by, and the backend whose floor and direction apply
    #: (:func:`athenaeum.search.meets_relevance_floor`). For a vector
    #: candidate this is its cosine DISTANCE (lower is better), kept here
    #: because :attr:`relevance` stays ``None`` for vector. For an FTS5
    #: candidate it is the BM25 rank. A vector-leg hit that was answered by
    #: the FTS5 fallback (chromadb not installed) carries an FTS5 rank, so it
    #: is judged as ``"fts5"``. Both are deliberately absent from
    #: :meth:`to_dict`, for the same reason ``page_type`` is: the envelope
    #: schema is versioned, and a distance is a different scale from the BM25
    #: ``relevance`` it would sit beside.
    floor_score: float | None = None
    floor_backend: str = ""

    @property
    def bullet(self) -> str:
        # Issue athenaeum#2538 (AC8): a child candidate's bullet names its
        # parent, UNLESS the candidate's own name already contains it (e.g.
        # "Acme Finance" under parent "Acme" -- naming "Acme" again would
        # be pure noise). Case-insensitive containment check.
        name = self.name
        if self.parent_name and self.parent_name.lower() not in name.lower():
            name = f"{name} (under {self.parent_name})"
        return f"{name} — {self.description}" if self.description else name

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "name": self.name,
            "description": self.description,
            "backend": self.backend,
            "relevance": self.relevance,
            "audience": self.audience,
            "token_cost": self.token_cost,
        }


@dataclass
class _Schema:
    has_description: bool
    #: Issue athenaeum#1905: schema v6's ``type`` column, probed for the
    #: same legacy-DB reason ``has_description`` is. A DB without it simply
    #: tallies every withheld candidate as ``"page"``.
    has_type: bool = False

    @property
    def fts_match_columns(self) -> str:
        """The FTS5 column-filter list the per-turn MATCH is scoped to.

        Issue athenaeum#1361 (parity with the shell hook's ``FTS_MATCH_COLS``,
        athenaeum#1789): schema v6 added an indexed ``body`` column, and an
        unscoped ``wiki MATCH ?`` spreads bm25 ``rank`` over it, so long-body
        pages outrank name/tags/aliases/description hits. ``body`` is
        deliberately excluded; ``description`` is named only when the probe
        found it, since FTS5 rejects an unknown column in a filter.
        """
        cols = ["filename", "name", "tags", "aliases"]
        if self.has_description:
            cols.append("description")
        return " ".join(cols)


def _open_ro(cache_dir: Path) -> sqlite3.Connection:
    """Open the index read-only, with a busy timeout.

    Read-only (``mode=ro``) so this reader never itself becomes the lock
    contender. The busy timeout matters more than it looks: an index build
    (``build_fts5_index``, or the CLI ``repair``/``ingest`` paths) can hold
    a write lock for real work, and a per-turn query racing that write is
    the NORMAL case for a background sidecar, not an edge case. Retrying
    for up to 2s inside sqlite (rather than raising immediately) absorbs
    that ordinary contention; 2s is well over this module's own FTS5-path
    wall-clock budget, but it is a bounded worst case for an uncommon race,
    not the common path — see the callers' own ``OperationalError`` handling
    for what happens if contention still outlasts it.
    """
    return local.sqlite("wiki_index", cache_dir=cache_dir, read_only=True, busy_timeout_ms=2000)


def _wiki_folder(store: StorageFacade | None) -> str | None:
    """The wiki folder this turn reads, as the index builders name it, or ``None``
    when no store is given (athenaeum#4389).

    The path is compared as a name and no page is read through it, so this asks the
    store for its folder: no record or location object carries that name."""
    if store is None:
        return None
    named = os.environ.get("KNOWLEDGE_WIKI_PATH")
    try:
        folder = Path(named).expanduser() if named else store.directory("wiki")
    except (AttributeError, TypeError, ValueError):  # no usable store: nothing to compare
        log.debug("context: index source not checked, no usable store", exc_info=True)
        return None
    return str(local.probe(folder).resolved)


def _recorded_source(conn: sqlite3.Connection) -> str | None:
    """:func:`athenaeum.search.index_source`, without importing that module."""
    if not conn.execute("PRAGMA table_info(index_source)").fetchall():
        return None
    row = conn.execute("SELECT wiki_root FROM index_source").fetchone()
    return None if row is None else str(row[0])


def _vector_is_of(cache_dir: Path, wiki: str, fts_source: str | None) -> bool:
    """Whether the vector index may answer for *wiki*. One that records no folder,
    beside an FTS5 index that does, is older than that build (athenaeum#4389)."""
    try:
        found = local.state("vector_manifest", cache_dir=cache_dir).get()
    except (OSError, ValueError, local.LocalRefusal):
        return False
    manifest = found.value if found is not None and isinstance(found.value, dict) else {}
    recorded = manifest.get("wiki_root")
    return recorded == wiki if recorded else fts_source is None


def _probe_schema(conn: sqlite3.Connection) -> _Schema:
    """Issue athenaeum#1344 / athenaeum#1358 — legacy-DB safety, probed ONCE per
    connection. A DB built by an older athenaeum predates the ``description``
    column; selecting a column that doesn't exist raises
    ``sqlite3.OperationalError``. (It used to probe ``memory_tier`` too, until
    issue athenaeum#1514 removed that column — a v4 DB that still HAS the
    column is simply not selected from, which needs no probe.) A naive
    implementation that lets that propagate (or swallows it into an empty
    result) degrades to a total recall outage every turn for anyone on an
    un-rebuilt index — the counter-example athenaeum#1358's acceptance
    criteria names explicitly. Probing first and adapting the SELECT list
    degrades to a working, if narrower, push instead.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(wiki)").fetchall()}
    return _Schema(has_description="description" in cols, has_type="type" in cols)


def _query_fts5(
    conn: sqlite3.Connection,
    schema: _Schema,
    fts_query: str,
    *,
    n: int,
    exclude: frozenset[str],
) -> list[Candidate]:
    desc_col = _DESC_EXPR if schema.has_description else "''"
    # Issue athenaeum#1905: `type` joins the SAME select list, no new
    # lookup — mirroring the shell hook's own athenaeum#1783 widening
    # (`examples/claude-code/user-prompt-recall.sh`'s FTS5 SELECT). It
    # feeds the withheld-by-type tally only; it plays no part in selection
    # or ordering (`ORDER BY rank` alone, unchanged).
    type_col = "type" if schema.has_type else "''"
    # One query, no per-row follow-up lookup — the counter-example this
    # issue's wall-clock criterion names explicitly ("an implementation
    # that re-spawns a query per result rather than selecting `description`
    # in the same query"). `wiki MATCH ?` and the exclude list are both
    # bound parameters, never string-interpolated, so a term containing a
    # SQL metacharacter can't break out of the query.
    exclude_list = sorted(exclude)
    placeholders = ",".join("?" for _ in exclude_list)
    exclude_clause = f"AND filename NOT IN ({placeholders})" if exclude_list else ""
    sql = (
        f"SELECT filename, name, rank, audience, {desc_col}, {type_col} "
        f"FROM wiki WHERE wiki MATCH ? {exclude_clause} ORDER BY rank LIMIT ?"
    )
    # Parenthesised: an FTS5 column filter binds only to the single
    # phrase/group after the colon, so `{cols}: "a" OR "b"` would leave
    # `"b"` unscoped (see `athenaeum.search.FTS5Backend.query`'s
    # `metadata_only`, which hit that exact bug).
    scoped_query = f"{{{schema.fts_match_columns}}}: ({fts_query})"
    params: list[Any] = [scoped_query, *exclude_list, n]
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        # Belt-and-suspenders beyond the PRAGMA probe above (e.g. an FTS5
        # query-syntax edge case, or lock contention that outlasted
        # `_open_ro`'s busy_timeout) — degrade to no FTS5 candidates rather
        # than raising out of the whole context build. Logged, not silently
        # swallowed: a silent empty-result here for "database is locked" is
        # exactly the "reads as zero forever" hazard athenaeum#1343's
        # telemetry motivation exists to catch — it must at least be
        # observable, even though this module doesn't write telemetry
        # itself (that's issue athenaeum#1362).
        log.warning("FTS5 query failed, degrading to no candidates: %s", exc)
        return []
    out: list[Candidate] = []
    for filename, name, rank, audience, description, page_type in rows:
        out.append(
            Candidate(
                filename=filename,
                name=name,
                description=description or "",
                backend="fts5",
                relevance=float(rank) if rank is not None else None,
                audience=audience or "",
                page_type=page_type or "",
                floor_score=float(rank) if rank is not None else None,
                floor_backend="fts5",
            )
        )
    return out


def _query_vector(
    cache_dir: Path,
    query_text: str,
    *,
    n: int,
    exclude: frozenset[str],
    conn: sqlite3.Connection | None,
    schema: _Schema | None,
) -> list[Candidate]:
    """Optional vector leg. Import-deferred: :mod:`athenaeum.search`'s
    :class:`VectorBackend` (and the embedding backend it drives) is heavier
    than this module wants to pay for FTS5-only callers, so the import
    lives here, inside the function, reached only when the caller actually
    asks for the vector backend.
    """
    if not local.dir_info("wiki_vectors", cache_dir=cache_dir).exists:
        return []
    try:
        from athenaeum.search import query_vector_index
    except ImportError:
        return []
    try:
        hits = query_vector_index(query_text, cache_dir, n=n, exclude=set(exclude))
    except Exception:  # noqa: BLE001 — vector leg is best-effort, never fatal
        return []
    if not hits:
        return []
    # Issue athenaeum#2978: `VectorBackend.query` answers from the FTS5 index
    # when chromadb cannot be imported, so these scores are BM25 ranks, not
    # distances, and the floor must judge them as FTS5. A real vector query
    # has imported chromadb by now; the fallback's import failed.
    floor_backend = "vector" if "chromadb" in sys.modules else "fts5"
    out: list[Candidate] = []
    filenames = [h[0] for h in hits if h[0]]
    meta: dict[str, tuple[str, str, str]] = {}
    if conn is not None and schema is not None and filenames:
        desc_col = _DESC_EXPR if schema.has_description else "''"
        # Issue athenaeum#1905: `type` added to this SAME bounded lookup,
        # same reasoning as the FTS5 SELECT above — it feeds the
        # withheld-by-type tally and nothing else. Mirrors the shell hook's
        # own `VECTOR_META` query, which carries the identical extra column.
        type_col = "type" if schema.has_type else "''"
        placeholders = ",".join("?" for _ in filenames)
        try:
            rows = conn.execute(
                f"SELECT filename, audience, {desc_col}, {type_col} "
                f"FROM wiki WHERE filename IN ({placeholders})",
                filenames,
            ).fetchall()
            meta = {r[0]: (r[1] or "", r[2] or "", r[3] or "") for r in rows}
        except sqlite3.OperationalError as exc:
            log.warning("vector-hit metadata lookup failed, degrading to name-only: %s", exc)
            meta = {}
    for filename, name, distance in hits:
        audience, description, page_type = meta.get(filename, ("", "", ""))
        out.append(
            Candidate(
                filename=filename,
                name=name,
                description=description,
                backend="vector",
                # A vector-similarity score is not a BM25 rank — a
                # different scale entirely. Recording it as `relevance`
                # would silently mix two incomparable scores, so it is
                # left None (issue athenaeum#1358 scope: "one implementation
                # the epic converges on" inherits this distinction from
                # the shell hook it replaces).
                relevance=None,
                audience=audience,
                page_type=page_type,
                # Issue athenaeum#2978: kept internally (never in the
                # envelope) so the push-path floor can judge this candidate.
                floor_score=_as_score(distance),
                floor_backend=floor_backend,
            )
        )
    return out


def _as_score(raw: object) -> float | None:
    """A numeric score as ``float``, anything else as ``None``."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _apply_relevance_floor(
    candidates: list[Candidate], floors: Mapping[str, float | None]
) -> list[Candidate]:
    """Drop candidates whose score fails their own backend's floor (issue
    athenaeum#2978). Never re-orders, never scores, and never tallies a
    dropped candidate into the overflow breadcrumb: a page below the floor
    is not a relevant result, so it must not be advertised as one withheld.

    Each candidate is judged by :func:`athenaeum.search.meets_relevance_floor`
    against ``floors[c.floor_backend]``, using :attr:`Candidate.floor_score`,
    in that backend's direction. A backend with no floor (``None`` or
    absent) keeps every candidate, and so does a candidate with no score to
    compare: the floor removes candidates shown to be below it, never ones
    it cannot judge.
    """
    from athenaeum.search import meets_relevance_floor

    kept: list[Candidate] = []
    for c in candidates:
        backend = c.floor_backend or c.backend
        floor = floors.get(backend)
        score = c.floor_score
        if floor is None or score is None or meets_relevance_floor(backend, score, floor):
            kept.append(c)
    return kept


def _dedupe(candidates: list[Candidate]) -> list[Candidate]:
    """Drop blank and repeat filenames, preserving relevance order.

    Issue athenaeum#1905 removed this function's own ``n`` cut-off: the
    cap is now applied by :func:`_apply_cap` one step later, so the
    candidates BEYOND it survive long enough to be counted into the
    overflow breadcrumb's withheld tally instead of vanishing here. Same
    predicate the shell hook's merge step uses
    (``!seen[$1]++`` over a non-empty ``$1``), which likewise dedupes the
    whole widened window and caps afterwards.
    """
    seen: set[str] = set()
    out: list[Candidate] = []
    for c in candidates:
        if not c.filename or c.filename in seen:
            continue
        seen.add(c.filename)
        out.append(c)
    return out


def _tally_withheld(withheld: list[Candidate], into: dict[str, int]) -> None:
    """Add *withheld* to the ``{type: count}`` map *into*, in place.

    A candidate with no resolvable type counts as ``"page"`` -- the same
    convention :func:`athenaeum.search.apply_relevance_cap` documents and
    the shell hook's awk tally applies (``typ = ($7 != "") ? $7 : "page"``).
    Cap-withheld and budget-withheld candidates go into the SAME map, again
    matching the shell hook: the breadcrumb says how many results the caller
    is not seeing, not why each one was dropped.
    """
    for c in withheld:
        key = c.page_type or "page"
        into[key] = into.get(key, 0) + 1


def _apply_cap(
    candidates: list[Candidate], ceiling: int, withheld_by_type: dict[str, int]
) -> list[Candidate]:
    """Keep the first *ceiling* candidates; tally the rest into
    *withheld_by_type* (issue athenaeum#1905). Never re-orders."""
    _tally_withheld(candidates[ceiling:], withheld_by_type)
    return candidates[:ceiling]


#: Which extractor produced a push's query terms (issue athenaeum#2916).
EXTRACTOR_MODEL = "model"
EXTRACTOR_REGEX_FALLBACK = "regex_fallback"
EXTRACTOR_REGEX_ONLY = "regex_only"

#: Bounds on the terms recorded in a ledger row (issue athenaeum#2916).
_RECORDED_TERMS_MAX = 12
_RECORDED_TERM_CHARS = 64


#: Issue athenaeum#3731: how many withheld candidates a push record lists
#: (the full count rides in ``withheld_total``).
_RECORDED_WITHHELD_MAX = 10


def _candidate_score(c: Candidate) -> float | None:
    """The score the ranking path judged *c* by, in its backend's native
    scale: BM25 rank for ``fts5`` (more negative is better), cosine distance
    for ``vector`` (lower is better)."""
    return c.floor_score if c.floor_score is not None else c.relevance


def _attributed_terms(c: Candidate, terms: Sequence[str]) -> list[str]:
    """The *terms* that appear as whole words in the page's name or
    description -- the two columns the FTS5 query is scoped to
    (:func:`_query_fts5`). Empty for a vector hit: an embedding match has no
    term to attribute, and a fabricated one is worse than none. A stemmed
    FTS5 match (``run`` against ``running``) is not attributed either; the
    list is a lower bound, never a guess."""
    if c.floor_backend != "fts5":
        return []
    haystack = f"{c.name} {c.description}".lower()
    words = set(re.findall(r"\w+", haystack))
    return [t for t in terms if t.lower() in words]


def _trace_push_detail(
    trace: dict[str, Any],
    terms: Sequence[str],
    packed: list[Candidate],
    capped: list[Candidate],
    merged: list[Candidate],
    pre_floor: list[Candidate],
) -> None:
    """Record per-item score/rank/matched terms and the withheld set into
    *trace* for :func:`record_context_push` (issue athenaeum#3731). Keyed by
    filename: the envelope's ``candidates`` carry neither the score nor the
    terms, and are a versioned schema."""
    # Function-local, like this module's other push_metrics imports: the
    # caller records the push right after, so the import is paid either way.
    from athenaeum.push_metrics import WITHHELD_BELOW_FLOOR, WITHHELD_BUDGET, WITHHELD_CAP

    pushed = {c.filename for c in packed}
    trace["push_items"] = {
        c.filename: {
            "score": _candidate_score(c),
            "rank": rank,
            "matched_terms": _attributed_terms(c, terms),
        }
        for rank, c in enumerate(packed, 1)
    }
    kept = {c.filename for c in merged}
    withheld: list[dict[str, Any]] = []
    for c in merged:
        if c.filename in pushed:
            continue
        # A candidate past the cap never reached the budget; one that made
        # the cap and still missed the push was skipped for its token cost.
        reason = WITHHELD_BUDGET if c in capped else WITHHELD_CAP
        withheld.append({"filename": c.filename, "score": _candidate_score(c), "reason": reason})
    for c in pre_floor:
        if c.filename not in kept:
            withheld.append(
                {
                    "filename": c.filename,
                    "score": _candidate_score(c),
                    "reason": WITHHELD_BELOW_FLOOR,
                }
            )
    trace["withheld"] = withheld


def _extract_terms(
    prompt: str,
    *,
    timeout: float,
    stopwords: frozenset[str],
    config: dict[str, Any] | None,
    use_llm: bool,
    trace: dict[str, Any] | None = None,
    previous_turn: PreviousTurn | None = None,
) -> list[str]:
    """Term extraction: LLM (via the already import-light
    :func:`athenaeum.query_topics.extract_topics`) with a regex+stopword
    fallback. The LLM path is reached lazily — nothing above this function
    call imports :mod:`athenaeum.query_topics` at module scope.

    *trace*, when given, receives ``extractor`` (issue athenaeum#2916):
    :data:`EXTRACTOR_MODEL` when the model's terms were used,
    :data:`EXTRACTOR_REGEX_FALLBACK` when the model was tried and yielded
    nothing, :data:`EXTRACTOR_REGEX_ONLY` when the model was not tried.

    *previous_turn* (issue athenaeum#3105), when given, is passed to the model
    as context for what the prompt refers to. The regex fallback never sees
    it: without the model there is no way to tell which earlier words the
    prompt still means, so the fallback stays prompt-only.
    """
    terms: list[str] = []
    if use_llm:
        try:
            from athenaeum.query_topics import extract_topics

            if previous_turn is not None:
                raw_terms = extract_topics(
                    prompt,
                    timeout=timeout,
                    config=config,
                    previous_user=previous_turn.user_message,
                    assistant_reply=previous_turn.assistant_reply,
                )
            else:
                raw_terms = extract_topics(prompt, timeout=timeout, config=config)
        except Exception:  # noqa: BLE001 — LLM path is best-effort
            raw_terms = []
        # No stopword filter on this branch, deliberately: the shell applies
        # its own only on the regex branch below, so an extractor that
        # returns "the Return Path" keeps every token of it on both sides.
        terms = _canonical_terms(raw_terms)

    if terms:
        if trace is not None:
            trace["extractor"] = EXTRACTOR_MODEL
        return terms

    if trace is not None:
        trace["extractor"] = EXTRACTOR_REGEX_FALLBACK if use_llm else EXTRACTOR_REGEX_ONLY
    return _canonical_terms([prompt], stopwords=stopwords)


def _canonical_terms(sources: list[str], *, stopwords: frozenset[str] = frozenset()) -> list[str]:
    """``sort -u | head -8`` over the alphanumeric tokens of *sources*
    (issue athenaeum#1912).

    The shell hook pipes BOTH of its branches through
    ``tr '[:upper:]' '[:lower:]' | tr -cs '[:alnum:]' '\\n' | grep -E '.{3,}'
    | sort -u | head -8``; this is that pipeline. The core used to keep the
    first eight tokens in PROMPT order instead, which changes two things at
    once: the vector query is the space-joined term list on both sides, so a
    different order is a different embedding query — and past eight candidate
    terms the two rules truncate to different SETS, so the FTS5 ``OR`` query
    differs too.

    Sorting is plain codepoint order (:func:`sorted` over lowercase
    alphanumeric tokens), which is what ``sort`` yields under ``LC_ALL=C``.
    """
    tokens = {
        tok
        for source in sources
        for tok in _TOKEN_RE.findall(source.lower())
        if len(tok) >= _MIN_TERM_LENGTH and tok not in stopwords
    }
    return sorted(tokens)[:_MAX_TERMS]


def build_fts_query(terms: list[str]) -> str:
    """``"term1" OR "term2" OR ...`` — quoted so each term is matched as a
    phrase (relevant for multi-word LLM-extracted topics too)."""
    return " OR ".join(f'"{t}"' for t in terms)


def render_text(candidates: list[Candidate]) -> str:
    """Host-neutral rendered text: one bullet per candidate, name-only when
    a candidate has no description (no dangling separator)."""
    if not candidates:
        return ""
    lines = [f"  - {c.bullet}" for c in candidates]
    return "\n".join(lines)


def _apply_budget(
    candidates: list[Candidate],
    budget: int,
    preamble: str,
    withheld_by_type: dict[str, int] | None = None,
) -> list[Candidate]:
    """Greedy pack over already relevance-ordered, deduped candidates: a
    candidate is included, and its cost added to the running total, ONLY if
    doing so keeps the total within budget. A candidate that would exceed
    it is SKIPPED (never truncated) — later, smaller candidates are still
    considered.

    Issue athenaeum#1905: a skipped candidate is now tallied into
    *withheld_by_type* when one is supplied, so a budget drop shows up in
    the overflow breadcrumb exactly as a cap drop does ("budget drops are
    counted, not silent" -- the shell hook's own wording for the same
    behaviour). Passing ``None`` keeps the pre-athenaeum#1905 contract for
    a caller that only wants the packing.
    """
    total = estimate_tokens(preamble)
    out: list[Candidate] = []
    for c in candidates:
        block = f"  - {c.bullet}\n"
        cost = estimate_tokens(block)
        if total + cost > budget:
            if withheld_by_type is not None:
                _tally_withheld([c], withheld_by_type)
            continue
        total += cost
        c.token_cost = cost
        out.append(c)
    return out


PREAMBLE = (
    "[Knowledge context] Wiki pages relevant to this message "
    "(use `recall` MCP tool for full details):"
)


# ---------------------------------------------------------------------------
# Top-hit excerpt (issue athenaeum#3032)
# ---------------------------------------------------------------------------
#
# The per-turn push can carry a short excerpt of its top hit -- the passage of
# that page which matched the turn's terms -- under the bullets, so a turn that
# needs only that passage is answered without a `recall` round trip. The
# athenaeum#3061 measurement (arm PE, 600 characters) kept correctness equal
# and cut cost per correct answer by about 11% on Sonnet and 13% on Opus.
#
# Off unless the caller passes a positive `excerpt_chars` to `build_context`.
# `build_context_for_turn` resolves one from
# `athenaeum.recall_settings.resolve_push_excerpt_chars`, so every Tier-1 push (the
# Claude Code adapter, `athenaeum context`, the Codex adapter) gets the same
# excerpt and they cannot drift apart.

#: Claude Code caps the per-turn context a hook injects at 10,000 characters; past
#: that it writes the text to a file and shows the agent only a path and a
#: 2,000-character preview (https://code.claude.com/docs/en/hooks). The
#: excerpt is shrunk, or dropped, so the rendered push (preamble, newline,
#: text) never crosses this cap. It never trims a bullet: bullets were already
#: bounded by the token budget before this feature existed.
HOOK_OUTPUT_CAP_CHARS = 10_000

#: First line of the excerpt block. The same wording the athenaeum#3061 arm
#: PE measured.
EXCERPT_HEADER = 'Top match, excerpt of "{name}":'

#: An excerpt that the budget or the cap would cut below this many characters
#: is dropped rather than rendered: a sentence fragment is noise, not a passage.
EXCERPT_MIN_CHARS = 80

_ELLIPSIS = "\u2026"
_BLANK_LINE_RE = re.compile(r"\n\s*\n")


def _fetch_body(cache_dir: Path, filename: str) -> str:
    """The indexed body of *filename* (frontmatter already stripped by the
    indexer), or ``""``. One bounded read-only lookup; any failure, including a
    legacy index with no ``body`` column, degrades to no excerpt."""
    try:
        conn = _open_ro(cache_dir)
    except (sqlite3.Error, OSError, local.LocalRefusal):
        return ""
    try:
        row = conn.execute(
            "SELECT body FROM wiki WHERE filename = ? LIMIT 1", (filename,)
        ).fetchone()
    except sqlite3.Error as exc:
        log.debug("excerpt body lookup failed, no excerpt this turn: %s", exc)
        return ""
    finally:
        conn.close()
    return str(row[0]) if row and row[0] else ""


def _is_heading(block: str) -> bool:
    return all(line.lstrip().startswith("#") for line in block.splitlines() if line.strip())


def _section_label(blocks: list[str], i: int) -> str:
    """The section heading (``##`` or deeper) directly above block *i*, or
    ``""``. A page's ``#`` title is not a label: the bullet already names the
    page, and every block sits under it."""
    if i > 0 and _is_heading(blocks[i - 1]) and blocks[i - 1].lstrip().startswith("##"):
        return blocks[i - 1]
    return ""


def select_excerpt(body: str, terms: Sequence[str], max_chars: int) -> str:
    """The passage of *body* that best matches *terms*, at most *max_chars*
    characters long.

    *body* is split into blank-line-separated blocks. Heading-only blocks are
    never chosen as the start. The block that contains the most distinct term
    words (case-insensitive), counting the section heading directly above it,
    wins, the earliest on a tie, and that heading is kept as its label. With no
    term word in any block the first non-heading block is used: the page's
    opening, the shape the measurement ran, without the title the bullet
    already names. The excerpt runs on from there through following blocks and
    is cut at a word boundary, with an ellipsis, when it would exceed
    *max_chars*. Returns ``""`` when *max_chars* is not positive or *body* has
    no text.
    """
    if max_chars <= 0:
        return ""
    blocks = [b.strip() for b in _BLANK_LINE_RE.split(body) if b.strip()]
    if not blocks:
        return ""
    # Terms can be multi-word topics ("supply chain"); match their words, so
    # a passage naming either word counts. Substring match, so a term also
    # finds its inflections ("supply" in "supplying").
    words = {
        w for t in terms for w in _TOKEN_RE.findall(t.lower()) if len(w) >= _MIN_TERM_LENGTH
    }
    start = None
    best = 0
    for i, block in enumerate(blocks):
        if _is_heading(block):
            continue
        if start is None:
            start = i
        if words:
            # A section heading counts toward its passage's match: a
            # "## Supply" section matches "supply".
            text = f"{_section_label(blocks, i)}\n{block}".lower()
            hits = sum(1 for w in words if w in text)
            if hits > best:
                best, start = hits, i
    if start is None:
        start = 0
    if best and _section_label(blocks, start):
        start -= 1
    text = "\n\n".join(blocks[start:])
    if len(text) <= max_chars:
        return text
    cut = text[: max(0, max_chars - len(_ELLIPSIS))]
    space = max(cut.rfind(" "), cut.rfind("\n"))
    if space > len(cut) // 2:
        cut = cut[:space]
    return cut.rstrip() + _ELLIPSIS


def _render_excerpt(name: str, excerpt: str) -> str:
    return f"{EXCERPT_HEADER.format(name=name)}\n{excerpt}"


def _build_excerpt(
    top: Candidate,
    *,
    cache_dir: Path,
    terms: Sequence[str],
    excerpt_chars: int,
    tokens_left: int,
    chars_left: int,
) -> str:
    """The rendered excerpt block for *top*, or ``""``.

    The excerpt is cut to whichever is smallest: *excerpt_chars*, what the
    push-token budget has left (*tokens_left*, by :func:`estimate_tokens`'s
    four characters per token), and what the hook output cap has left
    (*chars_left*). The header and the separating newline count against both
    limits. Below :data:`EXCERPT_MIN_CHARS` it is dropped.
    """
    header = EXCERPT_HEADER.format(name=top.name)
    # One newline before the block (it follows the bullets) and one after the
    # header.
    overhead = len(header) + 2
    room = min(excerpt_chars, tokens_left * 4 - overhead, chars_left - overhead)
    if room < EXCERPT_MIN_CHARS:
        return ""
    body = _fetch_body(cache_dir, top.filename)
    excerpt = select_excerpt(body, terms, room)
    if not excerpt:
        return ""
    return _render_excerpt(top.name, excerpt)


def _resolve_parent_names(
    candidates: list[Candidate],
    store: StorageFacade | None = None,
) -> None:
    """Fill in each candidate's :attr:`Candidate.parent_name`, in place
    (issue athenaeum#2538 AC8).

    A no-op -- zero file reads, including of a candidate's own page --
    when *store* is ``None`` (the default): this preserves the module
    docstring's "no I/O beyond the FTS5/vector index" contract for every
    caller that does not opt in by passing one. ``athenaeum.page_relations``
    and ``athenaeum.models`` are imported LAZILY, here, rather than at this
    module's top level, for the same reason every other optional leg in
    this file defers its heavier imports (see the module docstring's
    import-weight contract) -- a caller that never passes *store* never
    pays for either import.

    Bounded by ``len(candidates)`` (at most :data:`CANDIDATE_WINDOW`, the
    same small ceiling the FTS5/vector fetch already widens to): one read
    of the candidate's own page (to learn whether it has a ``parent:``) and,
    only when it does, one more read of the parent's page (to learn its
    ``name:``) -- memoized per parent uid within this one call, so several
    siblings sharing a parent pay for that second read once.
    """
    if store is None or not candidates:
        return
    try:
        wiki_dir = store.directory("wiki")
    except (AttributeError, TypeError, ValueError):  # no usable store: no parent names
        log.debug("context: parent names skipped, no usable store", exc_info=True)
        return
    from athenaeum.models import parse_frontmatter
    from athenaeum.page_relations import read_relations, resolve_page_meta_by_uid

    parent_name_cache: dict[str, str | None] = {}
    for c in candidates:
        try:
            raw = dir_view(wiki_dir).pages.read(c.filename)
            if raw is None:
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, BackendKeyError, local.LocalRefusal):
            continue
        meta, _body = parse_frontmatter(text)
        if not meta:
            continue
        rel = read_relations(meta)
        if rel.parent is None:
            continue
        parent_uid = rel.parent.uid
        if parent_uid not in parent_name_cache:
            parent_meta = resolve_page_meta_by_uid(store, parent_uid)
            name = parent_meta.get("name") if parent_meta else None
            parent_name_cache[parent_uid] = (
                name.strip() if isinstance(name, str) and name.strip() else None
            )
        resolved = parent_name_cache[parent_uid]
        if resolved:
            c.parent_name = resolved


# ---------------------------------------------------------------------------
# Linked neighbours of the hits (issue athenaeum#3070)
# ---------------------------------------------------------------------------
#
# On tasks that never mention memory, the page that answers is usually one
# `related` link away from the pages the breadcrumb names. The athenaeum#3066
# measurement (docs/measurements/native-vs-push-at-scale-2026-11-21.md, arm
# PLA) pushed the pooled `related` pages of every hit as one block of
# `name — description` lines and went from 0 of 36 to 13-14 of 36 at 1,000 and
# 3,000 pages, at a lower cost per correct answer. This is that block, in the
# shape that arm measured.

#: Most neighbour lines one push carries, pooled across every hit -- the
#: athenaeum#3066 arm PLA's ``NEIGHBOUR_LIMIT_ALL``.
NEIGHBOUR_LINE_CAP = 6

#: First line of the neighbour block. It marks the pages as linked from the
#: matches, not matched themselves. The wording the athenaeum#3066 arm measured.
NEIGHBOUR_HEADER = "Linked from the matches above:"

#: Most ``related`` targets one push tries to resolve, so a hub page with
#: dozens of edges, or a run of dangling ones, cannot stretch the per-turn
#: hook's wall clock. Each try is one targeted glob plus one page read.
NEIGHBOUR_LOOKUP_LIMIT = 24


@dataclass(frozen=True)
class _Neighbour:
    name: str
    description: str

    @property
    def line(self) -> str:
        # Same shape as a candidate bullet, name-only without a description.
        return f"  - {self.name} — {self.description}" if self.description else f"  - {self.name}"


def _flat_description(raw: object) -> str:
    """A frontmatter ``description`` as one line of at most 200 characters --
    the same tab/newline collapse and clamp :data:`_DESC_EXPR` applies to a
    bullet's description in SQL, so a neighbour line and a bullet render a
    description identically."""
    if not isinstance(raw, str):
        return ""
    flat = raw.replace("\t", " ").replace("\n", " ").replace("\r", " ")
    return flat[:200].strip()


def _collect_neighbours(
    hits: Sequence[Candidate],
    store: StorageFacade | None = None,
    *,
    limit: int,
    lookup_limit: int = NEIGHBOUR_LOOKUP_LIMIT,
) -> list[_Neighbour]:
    """The pages the ``related`` edges of *hits* point to, at most *limit*.

    Walks *hits* in rank order and each hit's ``related`` rows in their
    frontmatter order, so the neighbours of a higher-ranked hit come first and
    the same push always yields the same list. A target is dropped when it is
    one of *hits* itself, already listed, dangling (no page has its uid),
    inactive (tombstoned, retired or superseded:
    :func:`athenaeum.page_relations.is_inactive_relation_target`) or has no
    ``name``. A hit whose page cannot be read, or that has no ``related``
    rows, adds nothing. At most *lookup_limit* targets are resolved.

    Reads the hits' own pages and, per target, one page found by
    :func:`athenaeum.page_relations.resolve_page_meta_by_uid` (the one
    uid-to-page resolver). Imports are lazy, like
    :func:`_resolve_parent_names`, so a caller that never asks for neighbours
    never pays for them.
    """
    if limit <= 0 or not hits or store is None:
        return []
    try:
        wiki_dir = store.directory("wiki")
    except (AttributeError, TypeError, ValueError):  # no usable store: no neighbours
        log.debug("context: neighbours skipped, no usable store", exc_info=True)
        return []
    from athenaeum.models import parse_frontmatter
    from athenaeum.page_relations import (
        is_inactive_relation_target,
        resolve_page_meta_by_uid,
    )

    hit_uids: set[str] = set()
    hit_stems = [Path(c.filename).stem for c in hits]
    edges: list[str] = []
    for c in hits:
        try:
            raw = dir_view(wiki_dir).pages.read(c.filename)
            if raw is None:
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, BackendKeyError, local.LocalRefusal):
            continue
        meta, _body = parse_frontmatter(text)
        if not meta:
            continue
        uid = meta.get("uid")
        if isinstance(uid, str) and uid:
            hit_uids.add(uid)
        rows = meta.get("related")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get("uid"), str) and row["uid"]:
                edges.append(row["uid"])

    def _is_hit(uid: str) -> bool:
        # A hit whose page has no `uid:` is still recognised by its filename,
        # which the writer names `<uid>-<slug>.md` (or `<uid>.md`).
        return uid in hit_uids or any(s == uid or s.startswith(f"{uid}-") for s in hit_stems)

    out: list[_Neighbour] = []
    tried: set[str] = set()
    for uid in edges:
        if len(out) >= limit or len(tried) >= lookup_limit:
            break
        if uid in tried or _is_hit(uid):
            continue
        tried.add(uid)
        target = resolve_page_meta_by_uid(store, uid)
        if not target or is_inactive_relation_target(target):
            continue
        name = target.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        out.append(
            _Neighbour(name=name.strip(), description=_flat_description(target.get("description")))
        )
    return out


def _render_neighbours(
    neighbours: Sequence[_Neighbour], *, tokens_left: int, chars_left: int
) -> tuple[str, int]:
    """``(the rendered neighbour block, how many lines it carries)``.

    Greedy over *neighbours* in order, the same rule :func:`_apply_budget`
    uses for bullets: a line goes in only if the block, with the newline that
    joins it to the push, still fits both what the push-token budget has left
    (*tokens_left*) and what the hook output cap has left (*chars_left*). A
    line that does not fit is skipped, never cut; a later, shorter one is
    still tried. With no line fitting, the header is not rendered either.
    """
    lines: list[str] = []
    for nb in neighbours:
        block = "\n".join([NEIGHBOUR_HEADER, *lines, nb.line])
        if estimate_tokens(f"\n{block}") > tokens_left or len(block) + 1 > chars_left:
            continue
        lines.append(nb.line)
    if not lines:
        return "", 0
    return "\n".join([NEIGHBOUR_HEADER, *lines]), len(lines)


#: Issue athenaeum#1905: how far past the cap each backend fetches, so the
#: cap has real withheld candidates to count. Same width as
#: ``athenaeum.recall_service._HYBRID_CANDIDATE_POOL`` and the shell hook's own
#: ``WINDOW``, reused here for the same reason both of those give: "how wide
#: is a widened fetch" should be ONE answer across every surface. Widened to
#: ``n`` when a caller asks for a ceiling above it, so the window can never
#: be narrower than what the caller actually wants rendered.
CANDIDATE_WINDOW = 15


def build_context(
    prompt: str,
    session_id: str,
    *,
    cache_dir: Path,
    n: int = 3,
    budget: int | None = None,
    search_backend: str | None = None,
    exclude: frozenset[str] = frozenset(),
    stopwords: frozenset[str] | None = None,
    use_llm: bool = True,
    llm_timeout: float = 3.0,
    config: dict[str, Any] | None = None,
    store: StorageFacade | None = None,
    trace: dict[str, Any] | None = None,
    relevance_floor: Mapping[str, float | None] | None = None,
    excerpt_chars: int = 0,
    neighbour_lines: int = 0,
    previous_turn: PreviousTurn | None = None,
) -> dict[str, Any]:
    """Build one context envelope: ranked candidates plus rendered text.

    Returns the envelope dict directly (schema owned/versioned by issue
    athenaeum#1359) — this function does no I/O beyond reading the FTS5/vector
    index under ``cache_dir``; it does not write a session-dedup file, a
    push-telemetry record, or anything else. Callers (the CLI wiring in
    ``_cmd_context.py``, or an adapter) own those side effects, using
    ``exclude`` (input) and the returned ``candidates`` (output) as the
    seam. A Tier-1 (per-turn push) caller that wants those side effects
    without reimplementing them should call :func:`build_context_for_turn`
    instead of this function directly — see that function's docstring.

    ``store`` (issue athenaeum#2538 AC8): optional, and ``None`` by
    default -- preserving this function's own "no I/O beyond the FTS5/
    vector index" contract for a caller that does not pass it. When
    supplied, each final candidate's bullet names its parent page (unless
    the candidate's own name already contains it) via
    :func:`_resolve_parent_names`, called BEFORE the relevance cap and
    budget pack below so the metered :attr:`Candidate.token_cost` reflects
    the bullet actually rendered (never a shorter, pre-resolution estimate).

    ``search_backend=None`` (the default, issue athenaeum#2458) means
    "whatever the deployment configured": it is resolved from ``config``
    through :func:`athenaeum.recall_settings.resolve_search_backend` — the same
    yaml-over-shipped-default rule every other recall surface applies —
    rather than silently pinning ``fts5``. Pass an explicit name to
    override it (a ``--backend`` flag still wins over the config). With
    ``config=None`` as well, the answer is :data:`_DEFAULT_SEARCH_BACKEND`
    without importing the resolver at all — identical value, no import
    cost; see that constant's own comment.

    ``trace`` (issue athenaeum#2916): an optional out-parameter. When given
    it is filled with ``terms`` and ``extractor`` for the caller to record;
    it keeps the pinned envelope schema untouched. Absent, nothing changes.

    ``relevance_floor`` (issue athenaeum#2978): an optional per-backend floor,
    ``{"fts5": ..., "vector": ...}``, applied by :func:`_apply_relevance_floor`
    to each leg before the merge, and so before the cap. ``None`` (the default, and what every
    caller except the per-turn push passes) skips the step entirely, so the
    envelope is exactly what it was before this parameter existed. Only
    :func:`build_context_for_turn` resolves and passes one; the static-refresh
    adapter and other direct callers never do.

    ``excerpt_chars`` (issue athenaeum#3032): when positive, the rendered text
    ends with an excerpt of the top candidate's matching passage (see
    :func:`select_excerpt`), at most this many characters, and further cut to
    fit what the token budget and :data:`HOOK_OUTPUT_CAP_CHARS` leave after the
    preamble and bullets. Its token cost is added to the top candidate's
    ``token_cost``, so ``budget.used`` and the push ledger meter it. ``0`` (the
    default for a direct caller) renders no excerpt, so the envelope is exactly
    what it was before this parameter existed; :func:`build_context_for_turn`
    resolves the per-turn value.

    ``neighbour_lines`` (issue athenaeum#3070): when positive and *store*
    is given, the rendered text ends with a block of the pages the final
    candidates' ``related`` edges point to, under :data:`NEIGHBOUR_HEADER`:
    pooled, deduplicated, never a page the bullets already name, the
    neighbours of higher-ranked candidates first, at most this many lines
    (see :func:`_collect_neighbours`). It goes after the excerpt and takes
    only what the token budget and :data:`HOOK_OUTPUT_CAP_CHARS` leave after
    it; a line that does not fit is skipped, never cut. Its token cost is added
    to the top candidate's ``token_cost``, as the excerpt's is. When
    requested, the number of lines pushed is written to *trace* as
    ``neighbour_lines`` for the push ledger. ``0`` (the default for a direct
    caller) renders no block; :func:`build_context_for_turn` passes
    :data:`NEIGHBOUR_LINE_CAP`.
    """
    t0 = time.monotonic()
    budget = budget if budget is not None else DEFAULT_BUDGET_TOKENS

    # Issue athenaeum#2458: `search_backend=None` means "whatever is
    # configured" and is resolved HERE, through the one resolver every
    # other recall surface uses (yaml `search_backend` > the shipped
    # default). It was a hardcoded `"fts5"` default, which silently
    # overrode a `search_backend: vector` deployment for `athenaeum
    # context`, `athenaeum codex-context` and every library caller that
    # did not pass the argument.
    #
    # The `config is None` arm is NOT an optimization to be tidied away: it
    # IS this module's import-weight contract (see the module docstring and
    # `_DEFAULT_SEARCH_BACKEND`). With no config there is nothing to resolve
    # FROM, so the resolver could only return its own default -- and
    # reaching for `athenaeum.config` to be told that costs ~15ms per call
    # against a 50ms delta budget. A caller that passes either a config or
    # an explicit backend name (the per-turn adapter passes a name) never
    # touches `athenaeum.config` here at all.
    if search_backend is None:
        if config is None:
            search_backend = _DEFAULT_SEARCH_BACKEND
        else:
            from athenaeum.recall_settings import resolve_search_backend

            search_backend = resolve_search_backend(config)

    # Kill switch (issue athenaeum#379), honoured at entry. See
    # `_recall_disabled`'s own docstring for why this is a same-module
    # reimplementation rather than `from athenaeum.killswitch import
    # is_disabled` — that import would force the package-root cost this
    # module's wall-clock budget cannot afford, on every single call.
    if _recall_disabled(cache_dir):
        return _empty_envelope(prompt, session_id, budget, search_backend, t0)

    index_present = local.probe(cache_dir / "wiki-index.db").is_file
    # Issue athenaeum#1912: an explicit `stopwords=` still wins (the CLI and
    # the unit tests pass one), but the DEFAULT is now the canonical list the
    # SessionStart hook caches beside this very index — not the baked-in
    # fallback, which left roughly a hundred canonical stopwords alive as
    # FTS5 OR terms and vector-query words on the adapter side only.
    stopwords = stopwords if stopwords is not None else _resolve_stopwords(cache_dir)

    terms = _extract_terms(
        prompt,
        timeout=llm_timeout,
        stopwords=stopwords,
        config=config,
        use_llm=use_llm,
        trace=trace,
        previous_turn=previous_turn,
    )
    if trace is not None:
        trace["terms"] = list(terms)

    # Issue athenaeum#1905: both legs fetch to the WINDOW, not to `n`. The
    # extra rows are never rendered — `_apply_cap` below cuts back to `n`
    # immediately — they exist so the overflow breadcrumb can say how many
    # relevant pages the caller is NOT being shown. Same two-step
    # (widen-then-cap) the shell hook has done since athenaeum#1783.
    window = max(CANDIDATE_WINDOW, n)

    fts_candidates: list[Candidate] = []
    vector_candidates: list[Candidate] = []
    conn: sqlite3.Connection | None = None
    schema: _Schema | None = None

    # athenaeum#4389: an index that records another wiki folder answers nothing. One
    # from an earlier version records none and still answers, so that recall does not
    # stop on upgrade; the next session start replaces it.
    wiki = _wiki_folder(store)

    if terms and index_present:
        conn = _open_ro(cache_dir)
        try:
            schema = _probe_schema(conn)
            fts_query = build_fts_query(terms)
            fts_source = None if wiki is None else _recorded_source(conn)
            if fts_source is None or fts_source == wiki:
                fts_candidates = _query_fts5(conn, schema, fts_query, n=window, exclude=exclude)

            if search_backend == "vector" and (
                wiki is None or _vector_is_of(cache_dir, wiki, fts_source)
            ):
                vector_query = " ".join(terms) or prompt
                vector_candidates = _query_vector(
                    cache_dir,
                    vector_query,
                    n=window,
                    exclude=exclude,
                    conn=conn,
                    schema=schema,
                )
        finally:
            conn.close()
    elif (
        terms
        and search_backend == "vector"
        and local.dir_info("wiki_vectors", cache_dir=cache_dir).exists
        and (wiki is None or _vector_is_of(cache_dir, wiki, None))
    ):
        vector_query = " ".join(terms) or prompt
        vector_candidates = _query_vector(
            cache_dir, vector_query, n=window, exclude=exclude, conn=None, schema=None
        )

    # Merge: FTS5 first (lexical precision), then vector, dedupe, cap n.
    # Selection/ordering are relevance-alone here (issue athenaeum#1345's
    # invariant; see module docstring) — the athenaeum#1905 widening below
    # changes neither: it fetches FURTHER down the same relevance order and
    # throws the extra rows away after counting them.
    # Issue athenaeum#2978: the push-path relevance floor removes candidates
    # BEFORE the cap, so a below-floor page neither takes a slot nor counts
    # into the withheld tally below. Each leg is floored before the merge, so
    # a page found by both legs is kept when either leg's hit clears its own
    # backend's floor. Skipped outright when no floor is set.
    # Issue athenaeum#3731: the pre-floor merge, kept only to name what the
    # floor removed in the push record's `withheld` list.
    pre_floor = (
        _dedupe([*fts_candidates, *vector_candidates])
        if trace is not None and relevance_floor is not None
        else []
    )
    if relevance_floor is not None:
        fts_candidates = _apply_relevance_floor(fts_candidates, relevance_floor)
        vector_candidates = _apply_relevance_floor(vector_candidates, relevance_floor)

    merged = _dedupe([*fts_candidates, *vector_candidates])

    # Issue athenaeum#2538 (AC8): resolve parent names BEFORE the cap/budget
    # below -- a no-op when `store` is unset (see that parameter's own
    # docstring note above).
    _resolve_parent_names(merged, store)

    # Issue athenaeum#1905: cap and budget both feed ONE withheld tally, and
    # the count is a LOWER BOUND ("at least N") when the widened fetch was
    # itself exhausted — past `window` deduped candidates there may be more
    # this turn never fetched at all. Identical rule to the shell hook's
    # `count_str = (idx >= window) ? "at least " withheld : withheld`.
    withheld_by_type: dict[str, int] = {}
    capped = _apply_cap(merged, n, withheld_by_type)
    packed = _apply_budget(capped, budget, PREAMBLE, withheld_by_type)
    overflow = render_overflow_line(withheld_by_type, at_least=len(merged) >= window)
    if trace is not None:
        _trace_push_detail(trace, terms, packed, capped, merged, pre_floor)

    # Issue athenaeum#3032: the top hit's excerpt, inside whatever the token
    # budget and the hook output cap leave after the preamble and bullets.
    excerpt = ""
    if excerpt_chars > 0 and packed and index_present:
        base_text = render_text(packed)
        if overflow:
            base_text = f"{base_text}\n{overflow}"
        used_tokens = estimate_tokens(PREAMBLE) + sum(c.token_cost for c in packed)
        excerpt = _build_excerpt(
            packed[0],
            cache_dir=cache_dir,
            terms=terms,
            excerpt_chars=excerpt_chars,
            tokens_left=budget - used_tokens,
            chars_left=HOOK_OUTPUT_CAP_CHARS - len(f"{PREAMBLE}\n{base_text}"),
        )
        if excerpt:
            packed[0].token_cost += estimate_tokens(f"\n{excerpt}")

    # Issue athenaeum#3070: the linked neighbours of every hit, in what the
    # token budget and the hook output cap leave after the excerpt.
    neighbours = ""
    neighbour_count = 0
    if neighbour_lines > 0 and packed and store is not None:
        so_far = "\n".join(t for t in (render_text(packed), overflow, excerpt) if t)
        used_tokens = estimate_tokens(PREAMBLE) + sum(c.token_cost for c in packed)
        neighbours, neighbour_count = _render_neighbours(
            _collect_neighbours(packed, store, limit=neighbour_lines),
            tokens_left=budget - used_tokens,
            chars_left=HOOK_OUTPUT_CAP_CHARS - len(f"{PREAMBLE}\n{so_far}"),
        )
        if neighbours:
            packed[0].token_cost += estimate_tokens(f"\n{neighbours}")
    if trace is not None and neighbour_lines > 0:
        trace["neighbour_lines"] = neighbour_count

    return _make_envelope(
        prompt,
        session_id,
        budget,
        search_backend,
        packed,
        t0,
        overflow=overflow,
        excerpt=excerpt,
        neighbours=neighbours,
    )


def _make_envelope(
    prompt: str,
    session_id: str,
    budget: int,
    search_backend: str,
    candidates: list[Candidate],
    t0: float,
    *,
    overflow: str = "",
    excerpt: str = "",
    neighbours: str = "",
) -> dict[str, Any]:
    """Assemble the envelope. *overflow* is the rendered overflow-breadcrumb
    line (issue athenaeum#1905), or ``""``. *excerpt* is the rendered top-hit
    excerpt block (issue athenaeum#3032), or ``""``; it goes last in
    ``render.text``, after the overflow line, for the same reason the overflow
    line lives in that field (below), and in the order the athenaeum#3061 arm
    measured. *neighbours* is the rendered linked-neighbour block (issue
    athenaeum#3070), or ``""``; it follows the excerpt, the order the
    athenaeum#3066 arm measured.

    It rides inside ``render.text``, appended after the last
    bullet, rather than arriving as a sibling ``render`` key: ``text`` is
    the string every Tier-1 caller actually injects (the packaged adapter
    renders ``preamble + "\n" + text`` verbatim), and the envelope's field
    set is pinned exactly — ``tests/test_sidecar_envelope_schema.py``'s
    ``test_golden_envelope_field_set_matches_schema`` exists to catch the
    core growing an undocumented key, and a new one here would mean a
    ``SCHEMA_VERSION`` bump and a migration note for a line that has a
    perfectly good home in the field that already carries the render.

    Never emitted without bullets to decorate: a turn that renders nothing
    stays silent, overflow included — the shell hook's own "empty"
    behaviour (``exit 0``, no output at all, even when candidates were
    withheld).
    """
    text = render_text(candidates)
    if text and overflow:
        text = f"{text}\n{overflow}"
    if text and excerpt:
        text = f"{text}\n{excerpt}"
    if text and neighbours:
        text = f"{text}\n{neighbours}"
    return {
        "v": ENVELOPE_VERSION,
        "query": prompt,
        "session_id": session_id,
        "candidates": [c.to_dict() for c in candidates],
        "budget": {
            "tokens": budget,
            "used": sum(c.token_cost for c in candidates),
        },
        "render": {
            "text": text,
            "preamble": PREAMBLE,
        },
        "backend": search_backend,
        "elapsed_ms": (time.monotonic() - t0) * 1000,
    }


def _empty_envelope(
    prompt: str, session_id: str, budget: int, search_backend: str, t0: float
) -> dict[str, Any]:
    """Issue athenaeum#379 kill-switch short-circuit: same envelope shape,
    zero candidates, so a caller never has to special-case a disabled turn.
    """
    return _make_envelope(prompt, session_id, budget, search_backend, [], t0)


# ---------------------------------------------------------------------------
# Push telemetry (issue athenaeum#1362)
# ---------------------------------------------------------------------------


def record_context_push(
    envelope: dict[str, Any],
    *,
    cache_dir: Path,
    store: StorageFacade | None = None,
    config: dict[str, Any] | None = None,
    trace: dict[str, Any] | None = None,
) -> bool:
    """Route one rendered envelope's push into the durable push-metrics
    ledger, tagged ``"source": "sidecar"`` (issue athenaeum#1362,
    ``docs/extending/sidecar-adapter-contract.md`` §2.1's planned function, now
    landed).

    Re-homes the push-telemetry requirement issue athenaeum#1343 shipped as a
    bash reimplementation in ``examples/claude-code/user-prompt-recall.sh``
    (retired by athenaeum#1363; that file is now a thin launcher for
    :mod:`athenaeum.claude_code_adapter`) into the converged core, by calling the SAME
    :func:`athenaeum.push_metrics.record_push` / :class:`PushRecord` /
    :class:`PushedItem` the MCP ``recall`` path already writes through — so
    the two paths can never drift onto independently-shaped ledger rows.

    Callers: an adapter, after rendering — never :func:`build_context`
    itself (see that function's own docstring: it does no I/O beyond
    reading the index). ``_cmd_context.py`` is the one production caller
    today, immediately after building the envelope it is about to print.

    Best-effort, like :func:`athenaeum.push_metrics.record_push` itself:
    catches everything, including a failure of the import below, and
    NEVER raises — a telemetry failure must never fail or delay the turn
    this envelope is part of (issue athenaeum#1362 AC3). Returns ``False``
    (never raises) when instrumentation is disabled, the envelope has no
    session id or no candidates, or the write itself fails.

    ``push_metrics`` and ``athenaeum.models`` are imported HERE, function-
    local, never at this module's top level — this module's import-weight
    contract (see the module docstring) is paid by every ``build_context``
    caller on the hot path; this function is not on that path.

    ``trace`` (issue athenaeum#2916): the dict :func:`build_context` filled.
    When it carries terms and
    :func:`athenaeum.recall_settings.resolve_push_record_query_terms` is on, the row
    records the extracted terms and the extractor name; the prompt itself is
    still never stored.
    """
    try:
        candidates = envelope.get("candidates") or []
        session_id = envelope.get("session_id") or ""
        if not session_id or not candidates:
            return False

        from athenaeum import push_metrics
        from athenaeum.models import parse_audience_index_string

        items: list[Any] = []
        from athenaeum.recall_settings import resolve_push_record_query_terms

        record_terms = resolve_push_record_query_terms(config)
        for c in candidates:
            filename = str(c.get("filename", ""))
            roles, is_public = parse_audience_index_string(str(c.get("audience", "") or ""))
            if roles:
                scope = ",".join(roles)
            elif is_public:
                scope = "open"
            else:
                scope = "owner"
            detail = (trace or {}).get("push_items", {}).get(filename) or {}
            # `matched_terms` are prompt terms, so the query-terms opt-out
            # covers them exactly as it covers the row's `query_terms`.
            matched = detail.get("matched_terms") if record_terms else None
            items.append(
                push_metrics.PushedItem(
                    id=push_metrics.opaque_push_id_from_filename(filename),
                    # Always "internal": the FTS5 `wiki` table this module
                    # queries has no `access` column to read a real value
                    # from (docs/reference/configuration.md, "Known limitation" —
                    # same default `build_push_record` assigns when
                    # frontmatter carries no `access`).
                    tier="internal",
                    scope=scope,
                    token_cost=int(c.get("token_cost", 0) or 0),
                    # Issue athenaeum#3731: why this page was pushed.
                    score=detail.get("score"),
                    rank=detail.get("rank"),
                    matched_terms=[str(t)[:_RECORDED_TERM_CHARS] for t in matched] or None
                    if matched
                    else None,
                )
            )

        # `push_metrics._query_hash` is called directly rather than
        # reimplemented here, DESPITE the leading underscore: this issue's
        # own second acceptance criterion names "two independent
        # serializers drifting apart" as the hazard it closes by
        # construction, and a second copy of the hash construction is
        # exactly that hazard at a smaller scale — a later change to the
        # digest or its truncation would silently decorrelate sidecar rows
        # from recall rows written the same day. Same-package private
        # access, one call site, in preference to a duplicate. The
        # envelope's `query` field is the RAW prompt
        # (`docs/extending/sidecar-adapter-contract.md` §1.1) — only its hash is ever
        # retained here, same as the MCP path.
        query_hash = push_metrics._query_hash(str(envelope.get("query", "")))

        record = push_metrics.PushRecord(
            session_id=session_id,
            ts=push_metrics.now_iso(),
            query_hash=query_hash,
            backend=str(envelope.get("backend", "")),
            items=items,
            source="sidecar",
        )
        if trace and "terms" in trace:
            if record_terms:
                record.query_terms = [
                    str(t)[:_RECORDED_TERM_CHARS] for t in trace["terms"][:_RECORDED_TERMS_MAX]
                ]
                record.extractor = str(trace.get("extractor", ""))
        # Issue athenaeum#3070: how many linked-neighbour lines this push
        # carried. Present only when the caller asked for neighbours, so a
        # row with `0` means "asked, none fit or none linked", and a row
        # without the key predates the field or did not ask.
        if trace and isinstance(trace.get("neighbour_lines"), int):
            record.neighbour_lines = int(trace["neighbour_lines"])
        # Issue athenaeum#3731: the candidates this push did NOT carry, top N
        # by rank (ids from the same opaque-id function as the pushed items),
        # and the full count. Only written when the caller knew the set.
        if trace and isinstance(trace.get("withheld"), list):
            all_withheld = trace["withheld"]
            record.withheld = [
                push_metrics.WithheldItem(
                    id=push_metrics.opaque_push_id_from_filename(str(w["filename"])),
                    score=w.get("score"),
                    reason=str(w["reason"]),
                )
                for w in all_withheld[:_RECORDED_WITHHELD_MAX]
            ]
            record.withheld_total = len(all_withheld)
        return push_metrics.record_push(record, cache_dir=cache_dir, store=store, config=config)
    except Exception:  # must never break the turn this envelope serves
        log.debug("context: push-metrics instrumentation failed", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Per-turn (Tier-1) composition: session dedup + push telemetry
# ---------------------------------------------------------------------------
#
# Everything below was, until issue athenaeum#1621, private to
# ``_cmd_context.py`` — the CLI wiring was the only caller of
# ``build_context()`` that also needed session-dedup bookkeeping and
# push-telemetry recording, so it owned that sequence itself. athenaeum#1621
# added a second Tier-1 caller, the Claude Code adapter
# (:mod:`athenaeum.claude_code_adapter`), which needs the identical
# sequence to make its own acceptance criterion true "by construction": its
# rendered output must equal what ``athenaeum context --stdin-json`` prints
# for the same input, and the only way that equality can never drift is for
# both callers to run the SAME code, not two independently-written copies
# of it. Moved here rather than duplicated.


#: Skip reason recorded when a submission is wholly harness-injected text
#: (issue athenaeum#2914).
SKIP_REASON_HARNESS_INJECTED = "harness_injected"

#: Skip reason recorded when the caller declared the per-turn push off for
#: this run (``AUTO_RECALL`` set to anything but ``true``; issue
#: athenaeum#2976). The row keeps a declared-off turn in the push-metrics
#: denominator instead of reading as a turn that never ran the hook.
SKIP_REASON_DECLARED = "declared"


def split_injected_text(prompt: str, patterns: Sequence[str]) -> tuple[str, bool]:
    """Remove harness-injected spans from *prompt*.

    *patterns* are regular expressions supplied by the host adapter (the
    engine knows no host's markup). Returns ``(user_text, matched)``:
    ``user_text`` is the prompt with every matching span removed and
    whitespace trimmed; ``matched`` says whether anything was removed. With
    no patterns the prompt is returned unchanged. A malformed pattern is
    ignored rather than raised, so a bad adapter pattern degrades to
    "push as before".
    """
    user_text = prompt
    for pattern in patterns:
        try:
            user_text = re.sub(pattern, " ", user_text, flags=re.DOTALL)
        except re.error:
            continue
    matched = user_text != prompt
    return (user_text.strip() if matched else prompt), matched


def record_context_skip(
    prompt: str,
    session_id: str,
    reason: str,
    *,
    cache_dir: Path,
    store: StorageFacade | None = None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Write one skip row (no items, ``skip_reason`` set) to the push ledger.

    An empty *prompt* writes an empty ``query_hash`` rather than the digest
    of the empty string, so a row written without any prompt in hand (the
    declared skip, issue athenaeum#2976) carries nothing derived from one.

    Best-effort like :func:`record_context_push`: never raises.
    """
    try:
        if not session_id:
            return False
        from athenaeum import push_metrics

        record = push_metrics.PushRecord(
            session_id=session_id,
            ts=push_metrics.now_iso(),
            query_hash=push_metrics._query_hash(prompt) if prompt else "",
            backend="",
            items=[],
            source="sidecar",
            skip_reason=reason,
        )
        return push_metrics.record_push(record, cache_dir=cache_dir, store=store, config=config)
    except Exception:  # must never break the turn
        log.debug("context: skip-row instrumentation failed", exc_info=True)
        return False


def record_declared_skip(
    session_id: str,
    *,
    cache_dir: Path,
    config: dict[str, Any] | None = None,
) -> bool:
    """Record one ``declared`` skip row for a turn whose caller turned the
    per-turn push off (issue athenaeum#2976).

    The row carries the reason, the session id and the timestamp only: no
    prompt text, no query hash, no query terms and no page ids. Like the
    harness-injected skip, nothing is written while the recall kill switch
    is on. Best-effort: never raises.
    """
    if _recall_disabled(cache_dir):
        return False
    return record_context_skip(
        "", session_id, SKIP_REASON_DECLARED, cache_dir=cache_dir, config=config
    )


class HookStepTimer:
    """Starts on construction; :meth:`elapsed_ms` is the wall time since.

    Exists so a host adapter that forbids arithmetic in its own source
    (``claude_code_adapter``) can still report elapsed time (issue
    athenaeum#3732).
    """

    def __init__(self) -> None:
        self._start = time.monotonic()

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self._start) * 1000)


def record_budget_skip(
    session_id: str,
    step: str,
    timer: HookStepTimer | None,
    budget_seconds: int | float,
    *,
    cache_dir: Path,
    config: dict[str, Any] | None = None,
) -> bool:
    """Record one ``budget`` skip row: hook step *step* ran out of its
    foreground budget (issue athenaeum#3732).

    The row carries the reason, session id, timestamp and
    ``skipped: {step, elapsed_ms, budget_ms}`` only -- no prompt text, no
    query hash. Nothing is written while the recall kill switch is on.
    Best-effort: never raises.
    """
    try:
        if _recall_disabled(cache_dir) or not session_id:
            return False
        from athenaeum import push_metrics

        elapsed_ms = timer.elapsed_ms() if timer is not None else 0
        record = push_metrics.PushRecord(
            session_id=session_id,
            ts=push_metrics.now_iso(),
            query_hash="",
            backend="",
            items=[],
            source="sidecar",
            skip_reason=push_metrics.SKIP_REASON_BUDGET,
            skipped={
                "step": step,
                "elapsed_ms": elapsed_ms,
                "budget_ms": int(budget_seconds * 1000),
            },
        )
        return push_metrics.record_push(record, cache_dir=cache_dir, config=config)
    except Exception:  # must never break the turn
        log.debug("context: budget-skip instrumentation failed", exc_info=True)
        return False


def _seen_file(cache_dir: Path, session_id: str) -> local.Text:
    """Session-dedup bookkeeping (issue athenaeum#1358 scope: "session dedup").

    Mirrors the pre-convergence shell hook's ``/tmp/knowledge-seen-<session_id>``
    convention, but under ``cache_dir`` rather than ``/tmp`` — this file
    persists for the life of the cache, not just the OS's tmp-cleanup
    window, and stays alongside the rest of athenaeum's per-session state
    rather than in a world-writable shared directory. A page pushed once in
    a session is excluded from every later push in that same session, so a
    turn's context never repeats a candidate the session already saw.
    """
    safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id) or "unknown"
    return local.text("context_seen", cache_dir=cache_dir, key=safe_id)


def _read_seen(seen: local.Text) -> frozenset[str]:
    try:
        raw = seen.read()
    except (OSError, local.LocalRefusal):
        return frozenset()
    if raw is None:
        return frozenset()
    return frozenset(line.strip() for line in raw.splitlines() if line.strip())


def _append_seen(seen: local.Text, filenames: list[str]) -> None:
    if not filenames:
        return
    try:
        seen.append_line("\n".join(filenames))
    except OSError:
        pass  # best-effort — a dedup-bookkeeping failure must never break the push


#: The candidate backends ``build_context`` can return, each with its own
#: push-path floor (issue athenaeum#2978).
_FLOOR_BACKENDS = ("fts5", "vector")


def _resolve_push_relevance_floor(
    config: dict[str, Any] | None,
) -> dict[str, float | None] | None:
    """Resolve the push-path floor for each candidate backend via
    :func:`athenaeum.recall_settings.resolve_recall_relevance_floor` with
    ``unprompted=True`` (issue athenaeum#2978). Returns ``None`` when no
    backend has a floor, so the caller passes nothing and the push is
    unchanged.
    """
    from athenaeum.recall_settings import resolve_recall_relevance_floor

    floors = {
        backend: resolve_recall_relevance_floor(config, backend, unprompted=True)
        for backend in _FLOOR_BACKENDS
    }
    if all(v is None for v in floors.values()):
        return None
    return floors


def build_context_for_turn(
    prompt: str,
    session_id: str,
    *,
    cache_dir: Path,
    n: int = 3,
    budget: int | None = None,
    search_backend: str | None = None,
    use_llm: bool = True,
    llm_timeout: float = 3.0,
    config: dict[str, Any] | None = None,
    store: StorageFacade | None = None,
    injected_patterns: Sequence[str] = (),
    excerpt_chars: int | None = None,
    neighbour_lines: int = NEIGHBOUR_LINE_CAP,
    previous_turn: PreviousTurn | None = None,
) -> dict[str, Any]:
    """The full per-turn (Tier-1) sequence: session-dedup exclude-set read,
    :func:`build_context`, seen-list append, then push-telemetry recording
    via :func:`record_context_push` — in that order, matching what
    ``athenaeum context``'s CLI wiring has always done. Every Tier-1 caller
    (a per-turn push adapter) should call THIS function, not
    :func:`build_context` directly, so the bookkeeping around it is shared
    rather than reimplemented per caller (issue athenaeum#1621).

    A Tier-2 (periodic/static-refresh) adapter must NOT use this function —
    see ``docs/extending/sidecar-adapter-contract.md`` §3's worked design:
    a periodic refresh calls :func:`build_context` directly with
    ``exclude=frozenset()`` and keeps no seen-file, because accumulating
    exclusions across refreshes (rather than per-turn) would converge a
    snapshot file to empty after a few cycles.

    Never raises on the bookkeeping side: :func:`record_context_push` is
    itself best-effort (see its own docstring), and a failure to read or
    write the seen-file degrades to "no dedup this call" rather than an
    exception (see :func:`_read_seen` / :func:`_append_seen`). A failure
    inside :func:`build_context` itself is NOT caught here — that is a
    genuine retrieval error a caller may want to see; a per-turn adapter
    that must never let such a failure reach its own caller (issue
    athenaeum#1621 AC3) wraps ITS call to this function, not the other way
    around.

    ``search_backend=None`` is forwarded as-is and resolved inside
    :func:`build_context` (issue athenaeum#2458) — see that function's
    docstring for the one resolution rule.

    ``store`` is forwarded as-is to :func:`build_context` (issue
    athenaeum#2538 AC8) — ``None`` by default, so a caller that does not
    pass it sees no behavior change at all.

    ``injected_patterns`` (issue athenaeum#2914): regexes the host adapter
    supplies for text its harness injects into the prompt channel. A
    submission that is wholly such text (a *pseudo-prompt*) is not pushed:
    an empty envelope is returned and one skip row
    (``skip_reason="harness_injected"``) is written to the push ledger. A
    submission mixing injected and user text is queried on the user text
    only. ``()`` (the default) leaves behavior unchanged.

    Push-path relevance floor (issue athenaeum#2978): the floor resolved by
    ``resolve_recall_relevance_floor(config, backend, unprompted=True)`` for
    each candidate backend is passed to :func:`build_context`, which drops
    candidates that fail it before the count cap. Unset (the default), no
    floor is passed and the envelope is unchanged.

    Top-hit excerpt (issue athenaeum#3032): ``excerpt_chars=None`` (the
    default) resolves the length through
    :func:`athenaeum.recall_settings.resolve_push_excerpt_chars` (env > yaml > 600), so
    every Tier-1 caller renders the same excerpt. Pass ``0`` to turn it off.

    Linked neighbours (issue athenaeum#3070): ``neighbour_lines`` (default
    :data:`NEIGHBOUR_LINE_CAP`) is forwarded to :func:`build_context`, so every
    Tier-1 caller that passes a *store* pushes the same neighbour block,
    and the push ledger row records how many lines it carried
    (``neighbour_lines``). Pass ``0`` to turn it off. Neighbours are never
    added to the session seen-list: a page shown only as a neighbour can
    still be pushed as a match on a later turn.

    Previous turn (issue athenaeum#3105): ``previous_turn`` (read by the host
    adapter with :func:`athenaeum.turn_context.previous_turn_for_hook`) is
    forwarded to :func:`build_context`, which gives it to the topic model as
    context for the prompt. ``None`` (the default) is prompt-only extraction.
    """
    if injected_patterns:
        user_text, matched = split_injected_text(prompt, injected_patterns)
        if matched:
            if not user_text:
                if not _recall_disabled(cache_dir):
                    record_context_skip(
                        prompt,
                        session_id,
                        SKIP_REASON_HARNESS_INJECTED,
                        cache_dir=cache_dir,
                        store=store,
                        config=config,
                    )
                return _empty_envelope(
                    prompt,
                    session_id,
                    budget if budget is not None else DEFAULT_BUDGET_TOKENS,
                    search_backend or _DEFAULT_SEARCH_BACKEND,
                    time.monotonic(),
                )
            prompt = user_text

    seen = _seen_file(cache_dir, session_id)
    exclude = _read_seen(seen)

    # Issue athenaeum#2978: the push path's own relevance floor, resolved per
    # candidate backend (FTS5 and vector each in their own units and
    # direction). `None` everywhere -- the shipped default -- passes no floor
    # at all, so `build_context` runs exactly as before.
    relevance_floor = _resolve_push_relevance_floor(config)

    if excerpt_chars is None:
        from athenaeum.recall_settings import resolve_push_excerpt_chars

        excerpt_chars = resolve_push_excerpt_chars(config)

    trace: dict[str, Any] = {}
    envelope = build_context(
        prompt,
        session_id,
        cache_dir=cache_dir,
        n=n,
        budget=budget,
        search_backend=search_backend,
        exclude=exclude,
        use_llm=use_llm,
        llm_timeout=llm_timeout,
        config=config,
        store=store,
        trace=trace,
        relevance_floor=relevance_floor,
        excerpt_chars=excerpt_chars,
        neighbour_lines=neighbour_lines,
        previous_turn=previous_turn,
    )
    _append_seen(seen, [c["filename"] for c in envelope["candidates"]])

    # Issue athenaeum#1362: route this turn's push through the same durable
    # ledger the MCP `recall` path writes, tagged `"source":"sidecar"`.
    # Best-effort — never raises, never affects the envelope this function
    # returns.
    record_context_push(envelope, cache_dir=cache_dir, config=config, trace=trace)

    return envelope
