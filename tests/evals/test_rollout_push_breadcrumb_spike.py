# SPDX-License-Identifier: Apache-2.0
"""Byte-equivalence proof for the PUSH_BREADCRUMB arm (issue athenaeum#1574
AC1).

AC1 is deliberately the sharp one: "A breadcrumb PUSH arm delivers
byte-equivalent context to what ``examples/claude-code/user-prompt-recall.sh``
injects for the same query on the same materialized corpus, pinned by a
test that RUNS THE REAL HOOK against the corpus and DIFFS." So this module
invokes the real, shipped ``examples/claude-code/user-prompt-recall.sh``
(after ``session-start-recall.sh`` builds its index) and diffs against
:func:`tests.evals.rollout.build_push_breadcrumb_context`'s own output for
the identical query on the identical materialized corpus.

**What the diff proves, after issue athenaeum#1363.** AC1's "must not
reimplement the hook's SQL ranking / awk 200-character clamp / ``LIMIT 3``
in Python" is satisfied structurally now rather than by vigilance: the hook
has no SQL, no awk and no slot cap of its own — it is a thin launcher for
:mod:`athenaeum.claude_code_adapter`, and
:func:`~tests.evals.rollout.build_push_breadcrumb_context` reaches the same
core. What this test still pins is therefore worth keeping and worth
stating precisely: that the eval harness's context builder and the SHIPPED
launcher agree byte-for-byte, so the arm measures what a user's hook
actually injects rather than something only the harness can produce.

The two hook invocations below are constructed INDEPENDENTLY (this module
builds its own env dict, mirroring ``tests/test_shell_hooks.py``'s
``hook_env`` fixture shape by hand, rather than calling
``tests.evals.rollout.build_breadcrumb_hook_env``) so a bug in that shared
env-building helper cannot make this test pass by construction — the two
sides genuinely differ in everything except the corpus, the query and the
hook scripts themselves. Each invocation gets its own throwaway ``HOME``
and a distinct ``session_id`` (real Claude Code session ids are unique per
session; reusing one across the two invocations would trip the hook's own
session-dedup ``SEEN_FILE`` logic and bias the SECOND call's results,
which is not what "same query on the same corpus" means).

Requires ``bash`` and a SQLite build with FTS5 (probed through the
``sqlite3`` module, which is what builds the index — the hook example runs
no SQL of its own since issue athenaeum#1363) — skips cleanly (never
fails) when either is absent, same idiom ``tests/test_shell_hooks.py``
uses throughout.

**Both arms must compare the same kind of index.** Each arm has its own
``HOME``, so each used to download the embedding model for itself, and
``session-start-recall.sh --run-background-build`` exits 0 when the vector
build fails. One failed download therefore left one arm answering from FTS5
alone and the other from FTS5 plus vector, which surfaced as a byte diff
with no cause in the output (athenaeum#1363 makes both arms the same code, so
only their index state can differ). The model is now fetched once per module
and copied into both homes, a build that leaves no vector index fails with
``rebuild.log``'s tail, and a mismatch prints both arms' index state.

No API client, no ``claude`` binary, no token spend — NOT ``rollout``-marked
(issue athenaeum#1742); runs in the default selection.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests.environ_support import child_environ
from tests.evals.corpus import build_corpus
from tests.evals.rollout import (
    HOOK_INDEX_BUILD_TIMEOUT_SECONDS,
    HOOK_QUERY_TIMEOUT_SECONDS,
    SESSION_START_HOOK,
    SHELL_USER_PROMPT_HOOK,
    build_hook_index,
    build_push_breadcrumb_context,
    query_hook,
)


def _require(tool: str) -> None:
    if shutil.which(tool) is None:
        pytest.skip(f"{tool} not available on this runner")


def _require_fts5_sqlite() -> None:
    """A SQLite build can exist without FTS5 compiled in — the index build
    and this test's corpus both need the real extension. Skip cleanly
    rather than fail on a stripped-down build.

    Probes the ``sqlite3`` MODULE, not the CLI (issue athenaeum#1363): the
    index is built by ``athenaeum.search.build_fts5_index`` and the hook
    example no longer runs any SQL of its own, so the CLI's presence proves
    nothing about this path — and requiring it would skip the whole test on
    a runner that can in fact run it.
    """
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(a);")
    except _sqlite3.OperationalError as exc:  # pragma: no cover - env-dependent
        pytest.skip(f"sqlite3 module lacks FTS5: {exc}")
    finally:
        conn.close()


def _chromadb_importable() -> bool:
    try:
        import chromadb  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.fixture(scope="module")
def embedding_model_cache(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    """chromadb's model cache, fetched once and shared by every hook home.

    ``None`` without chromadb: both arms are then FTS5-only alike.
    """
    if not _chromadb_importable():
        return None
    home = tmp_path_factory.mktemp("embedding_model_home")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from chromadb.utils import embedding_functions as e; "
            "e.DefaultEmbeddingFunction()(['warm'])",
        ],
        env=child_environ({
            "HOME": str(home),
            "ATHENAEUM_CACHE_DIR": str(home / ".cache" / "athenaeum"),
            "PATH": os.environ.get("PATH", ""),
        }),
        capture_output=True,
        text=True,
        timeout=HOOK_INDEX_BUILD_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, (
        f"could not fetch the embedding model: {result.stderr[-1500:]}"
    )
    return home / ".cache" / "chroma"


def _seed_embedding_model(home: Path, model_cache: Path | None) -> None:
    if model_cache is not None:
        shutil.copytree(model_cache, home / ".cache" / "chroma")


def _rebuild_log_tail(home: Path) -> str:
    log = home / ".cache" / "athenaeum" / "rebuild.log"
    return log.read_text(errors="replace")[-1500:] if log.is_file() else "<no rebuild.log>"


def _require_vector_index(home: Path) -> None:
    """Fail where the build failed, not later as an unexplained diff."""
    if not _chromadb_importable():
        return
    assert (home / ".cache" / "athenaeum" / "wiki-vectors").is_dir(), (
        f"no vector index was built under {home}; rebuild.log tail:\n"
        f"{_rebuild_log_tail(home)}"
    )


def _arm_state(home: Path) -> str:
    """What decides one arm's candidates: its indexes, model and push ledger
    (the ledger row names each candidate and its score)."""
    cache = home / ".cache" / "athenaeum"
    ledger = cache / "_push_records.jsonl"
    rows = ledger.read_text().splitlines() if ledger.is_file() else []
    model = any((home / ".cache" / "chroma").glob("onnx_models/*/onnx/model.onnx"))
    return (
        f"--- {home.name}\n"
        f"vector index: {(cache / 'wiki-vectors').is_dir()}; "
        f"embedding model: {model}\n"
        f"last push record: {rows[-1] if rows else '<none>'}\n"
        f"rebuild.log tail:\n{_rebuild_log_tail(home)}"
    )


def _hand_built_hook_env(knowledge_root: Path, home: Path) -> dict[str, str]:
    """An INDEPENDENT env construction (not
    ``tests.evals.rollout.build_breadcrumb_hook_env``) — same field shape
    as ``tests/test_shell_hooks.py``'s ``hook_env`` fixture, built by hand
    so this test's "expected" side cannot share a bug with the
    implementation under test."""
    athenaeum_src = Path(__file__).resolve().parent.parent.parent
    return child_environ({
        "HOME": str(home),
        "ATHENAEUM_CACHE_DIR": str(home / ".cache" / "athenaeum"),
        "PATH": os.environ.get("PATH", ""),
        "KNOWLEDGE_ROOT": str(knowledge_root),
        "ATHENAEUM_SRC": str(athenaeum_src),
        "ATHENAEUM_PYTHON": sys.executable,
        "ATHENAEUM_CLI": str(home / "no-such-athenaeum-binary"),
        # Issue athenaeum#2204: the default foreground budget (10s) is
        # sized for a WARM production interpreter; this harness's cold
        # venv -- first-ever `athenaeum.search` import, on a shared CI box
        # under concurrent load -- can occasionally exceed it on the
        # FTS5-build step alone, which would then be skipped (graceful by
        # design) and leave this AC comparing two empty strings. This
        # harness has no interactive host timeout to respect at all, so a
        # generous budget costs nothing here; matches the SessionStart
        # timeout `settings-snippet.json` ships.
        "ATHENAEUM_HOOK_BUDGET_SECONDS": "60",
        # Issue athenaeum#2204: a key-less SessionStart now records a
        # `no_api_key` degradation every run (the `[ -z ... ]` check this
        # mirrors treats an EMPTY value the same as absent), which the
        # per-turn adapter surfaces as a once-per-session notice on the
        # first turn of a fresh session id. Deliberately the SAME empty
        # string `tests/evals/rollout.py`'s own `_hook_env` uses for this
        # exact variable (never a live-looking key: see that module's
        # comment on why a fake key must never reach `query_topics`'s real
        # network call) -- matching it here keeps BOTH sides of this
        # byte-equivalence check ending every run on the identical
        # `no_api_key` degradation, rather than one side showing it and
        # the other not.
        "ANTHROPIC_API_KEY": "",
        # Issue athenaeum#2204: the vector rebuild (and credential refresh)
        # now run in a DETACHED background job, not synchronously inside
        # session-start-recall.sh -- suppress the real fork here so
        # `_build_hook_index_directly` below can drive that build itself,
        # synchronously, and know for certain the index is complete before
        # the query half runs.
        "ATHENAEUM_TEST_NO_AUTOFORK": "1",
    })


def _build_hook_index_directly(
    knowledge_root: Path, home: Path, extra_env: dict[str, str] | None = None
) -> None:
    """Hand-rolled ``session-start-recall.sh`` run: build the hook's own
    index under *home* as a throwaway ``HOME``.

    Issue athenaeum#2023: this is the COLD half, and it is far heavier than
    the query half. The materialized corpus carries no ``athenaeum.yaml``,
    so the hook resolves ``SEARCH_BACKEND=vector`` (its default) and
    builds a vector index with chromadb's REAL default embedder -- which,
    under a fresh ``HOME``, first downloads the 79 MB ONNX model into
    ``$HOME/.cache/chroma`` and then embeds every page with it. Measured
    locally at 14-21 s per cold build (12-core machine, 13 MB/s link);
    on a 4-vCPU CI runner that is a coin flip against the 30 s this
    helper used to share with the query. It therefore gets the SAME
    budget the implementation under test gives its own one-time build
    (:data:`HOOK_INDEX_BUILD_TIMEOUT_SECONDS`, issue athenaeum#1834) --
    a budget constant, not ranking logic, so sharing it cannot let a bug
    in the implementation leak into the expected side.
    """
    env = child_environ({**_hand_built_hook_env(knowledge_root, home), **(extra_env or {})})
    start = subprocess.run(
        ["bash", str(SESSION_START_HOOK)],
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=HOOK_INDEX_BUILD_TIMEOUT_SECONDS,
    )
    assert start.returncode == 0, f"session-start-recall.sh failed: {start.stderr}"

    # Issue athenaeum#2204: the vector build the comment above measures is
    # now a DETACHED background job (the real fork is suppressed by
    # `_hand_built_hook_env`'s `ATHENAEUM_TEST_NO_AUTOFORK`) -- drive it
    # directly and synchronously here, sharing the SAME budget the
    # foreground call above shares, so the query half below always runs
    # against a COMPLETE index rather than racing the old synchronous
    # build this helper used to get for free.
    background = subprocess.run(
        ["bash", str(SESSION_START_HOOK), "--run-background-build"],
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=HOOK_INDEX_BUILD_TIMEOUT_SECONDS,
    )
    assert background.returncode == 0, (
        f"session-start-recall.sh --run-background-build failed: {background.stderr}"
    )
    _require_vector_index(home)


def _query_hook_directly(knowledge_root: Path, home: Path, query: str, session_id: str) -> str:
    """Hand-rolled ``user-prompt-recall.sh`` run against an index
    :func:`_build_hook_index_directly` already built under *home*; returns
    ``hookSpecificOutput.additionalContext`` verbatim. Measured at 1.5-4 s
    warm, so :data:`HOOK_QUERY_TIMEOUT_SECONDS` (30 s) is real headroom
    once the build is no longer inside it (issue athenaeum#2023)."""
    env = _hand_built_hook_env(knowledge_root, home)
    result = subprocess.run(
        ["bash", str(SHELL_USER_PROMPT_HOOK)],
        input=json.dumps({"prompt": query, "session_id": session_id}),
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=HOOK_QUERY_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, f"user-prompt-recall.sh failed: {result.stderr}"
    assert result.stdout, "expected hookSpecificOutput JSON on stdout"
    payload = json.loads(result.stdout)
    return str(payload["hookSpecificOutput"]["additionalContext"])


def _consume_notice_slot(home: Path, session_id: str) -> None:
    """Pre-claim the issue athenaeum#2204 AC9 once-per-session notice slot
    for *session_id* under *home*'s cache dir, WITHOUT running a real
    recall query against it.

    A cold build always ends on at least one degradation (``no_api_key``
    is unconditional with this module's key-less env; a vector rebuild
    adds ``index_not_ready`` too), and the per-turn adapter's
    ``hook_status.maybe_session_notice`` would attach a one-line notice to
    the FIRST turn of any session id that has never consumed it -- a
    per-SESSION concern, orthogonal to the ranking/clamp/budget byte
    equivalence this module's tests check, and ``build_push_breadcrumb_
    context`` (the "actual" side) never attaches one at all.

    Deliberately NOT a throwaway query with the same session id: this
    module's own docstring already explains why reusing a session id
    across two real hook calls biases the SECOND one through the hook's
    session-dedup bookkeeping -- a second call would silently come back
    empty, exactly the bug this helper avoids by calling
    :mod:`athenaeum.hook_status` directly instead. That module has no
    awareness of recall/dedup state at all, so calling it standalone burns
    ONLY the notice slot.
    """
    from athenaeum.hook_status import maybe_session_notice

    maybe_session_notice(home / ".cache" / "athenaeum", session_id)


def _run_hook_directly(knowledge_root: Path, home: Path, query: str, session_id: str) -> str:
    """Hand-rolled hook invocation: run ``session-start-recall.sh`` then
    ``user-prompt-recall.sh`` directly via ``subprocess``, exactly the
    two-step shape ``tests/test_shell_hooks.py::TestUserPromptRecall``
    uses, and return ``hookSpecificOutput.additionalContext`` verbatim."""
    _build_hook_index_directly(knowledge_root, home)
    _consume_notice_slot(home, session_id)
    return _query_hook_directly(knowledge_root, home, query, session_id)


def test_hook_index_build_without_a_vector_index_fails_loudly(tmp_path: Path) -> None:
    """A model download that fails must stop the build here. The hook script
    itself exits 0, so without this check the arm goes on FTS5-only."""
    _require("bash")
    _require_fts5_sqlite()
    pytest.importorskip("chromadb", exc_type=ImportError)
    knowledge_root = tmp_path / "knowledge"
    build_corpus("core").materialize(knowledge_root)
    refused = "http://127.0.0.1:9"

    with pytest.raises(AssertionError, match="no vector index was built"):
        _build_hook_index_directly(
            knowledge_root,
            tmp_path / "offline_home",
            extra_env={"HTTP_PROXY": refused, "HTTPS_PROXY": refused},
        )


def test_push_breadcrumb_arm_is_byte_equivalent_to_the_real_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    embedding_model_cache: Path | None,
) -> None:
    """AC1: runs the REAL shipped hook against the REAL materialized
    rollout corpus (``tests.evals.corpus.build_corpus``), and separately
    calls :func:`build_push_breadcrumb_context` — the exact function
    :func:`tests.evals.rollout.run_push_breadcrumb` uses to assemble its
    context — against the SAME corpus and query, then asserts the two
    strings are byte-identical.

    Issue athenaeum#1887 pinned ``ATHENAEUM_EVAL_HOOK=shell``: this AC is
    specifically about the shell hook's own ranking/clamp/budget logic, so
    it must keep exercising that implementation regardless of which hook
    the harness spawns by default now (the packaged adapter — a DIFFERENT
    implementation this AC says nothing about).
    """
    monkeypatch.setenv("ATHENAEUM_EVAL_HOOK", "shell")
    _require("bash")
    _require_fts5_sqlite()

    corpus = build_corpus("core")
    probe = next(p for p in corpus.probes if p.id == "pto_allowance")
    knowledge_root = tmp_path / "knowledge"
    corpus.materialize(knowledge_root)

    hand_built_home = tmp_path / "hand_built_home"
    _seed_embedding_model(hand_built_home, embedding_model_cache)
    expected = _run_hook_directly(
        knowledge_root,
        hand_built_home,
        probe.query,
        session_id=f"expected-{uuid.uuid4().hex}",
    )
    # Issue athenaeum#2204: same reasoning as `_run_hook_directly`'s own
    # `_consume_notice_slot` call -- a cold build always ends on a
    # `no_api_key` degradation (`rollout.py`'s own key-less hook env), and
    # the first turn in a fresh session id would otherwise surface a
    # once-per-session notice that `build_push_breadcrumb_context`'s
    # "expected" counterpart does not carry. Split the single-call
    # convenience wrapper into its two halves (same two calls it makes
    # internally) so the notice slot can be burned in between, WITHOUT a
    # throwaway query that would bias the real one through session-dedup
    # (see this module's own top-of-file docstring on exactly that trap).
    actual_session_id = f"actual-{uuid.uuid4().hex}"
    actual_home = tmp_path / "implementation_home"
    _seed_embedding_model(actual_home, embedding_model_cache)
    build_hook_index(knowledge_root, actual_home)
    _require_vector_index(actual_home)
    _consume_notice_slot(actual_home, actual_session_id)
    actual = query_hook(
        knowledge_root, actual_home, probe.query, session_id=actual_session_id
    )

    # Sanity: the corpus/query combination must actually produce a
    # non-empty breadcrumb, or a diff of two empty strings would prove
    # nothing about the ranking/clamp/budget logic this AC is about.
    assert expected != "", "test setup bug: the probe query matched nothing in the FTS5 index"
    assert expected.startswith("[Knowledge context] Wiki pages relevant to this message")

    assert actual == expected, "\n".join(
        [_arm_state(hand_built_home), _arm_state(actual_home)]
    )


# Nightly tier: the single-probe test above stays in the default selection
# and proves the same byte-equivalence. Since athenaeum#1363 both sides reach
# the same adapter, so repeating it over more probes is a sweep, not a gate.
# Function-level marker only: the module itself must carry no deselecting
# marker (tests/evals/test_containment_ci_wiring.py pins that by name).
@pytest.mark.nightly
def test_push_breadcrumb_arm_matches_the_real_hook_across_multiple_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    embedding_model_cache: Path | None,
) -> None:
    """The same proof as above, repeated over several probes so the
    byte-equivalence claim is not an artifact of one lucky query — a
    ranking/clamp divergence that only shows up on ties, on a
    description-bearing page, or on zero-hit queries would otherwise slip
    through a single-probe test.

    Issue athenaeum#1887: same ``ATHENAEUM_EVAL_HOOK=shell`` pin as the
    single-probe test above, and for the same reason.

    Issue athenaeum#2023: each side's hook index is built ONCE, before the
    probe loop, and the probes then query that warm index. The previous
    shape gave every probe its own fresh ``HOME`` on both sides, which
    meant ten cold index builds per run -- each a model download plus a
    full re-embed (see :func:`_build_hook_index_directly`) -- with the
    hand-built side's build sharing a 30 s budget with its query; that
    tripped once on CI. Sharing one ``HOME`` per side across probes is
    safe for what this test asserts: the hook's session-dedup bookkeeping
    is keyed on ``session_id``, which stays unique per probe AND per side
    below, and the implementation under test already memoizes its build
    per knowledge root the same way (``rollout.build_hook_index``).
    """
    monkeypatch.setenv("ATHENAEUM_EVAL_HOOK", "shell")
    _require("bash")
    _require_fts5_sqlite()

    corpus = build_corpus("core")
    knowledge_root = tmp_path / "knowledge"
    corpus.materialize(knowledge_root)

    probe_ids = [p.id for p in corpus.probes[:5]]
    assert probe_ids, "test setup bug: core corpus has no probes"

    hand_built_home = tmp_path / "hand_built_home"
    implementation_home = tmp_path / "implementation_home"
    _seed_embedding_model(hand_built_home, embedding_model_cache)
    _seed_embedding_model(implementation_home, embedding_model_cache)
    _build_hook_index_directly(knowledge_root, hand_built_home)
    build_hook_index(knowledge_root, implementation_home)
    _require_vector_index(implementation_home)

    for probe_id in probe_ids:
        probe = next(p for p in corpus.probes if p.id == probe_id)
        expected = _query_hook_directly(
            knowledge_root,
            hand_built_home,
            probe.query,
            session_id=f"expected-{uuid.uuid4().hex}",
        )
        actual = build_push_breadcrumb_context(
            knowledge_root,
            implementation_home,
            probe.query,
            session_id=f"actual-{uuid.uuid4().hex}",
        )
        assert actual == expected, "\n".join(
            [
                f"byte-equivalence diverged for probe {probe_id!r}",
                _arm_state(hand_built_home),
                _arm_state(implementation_home),
            ]
        )
