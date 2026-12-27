# SPDX-License-Identifier: Apache-2.0
"""Durable LLM-spend ledger (issue athenaeum#378).

Athenaeum runs on two cost models that must never be blended:

* the ``claude-cli`` **subscription** path — no invoice; consumes the
  operator's Claude Code subscription quota. Constrained in TOKENS.
* the metered ``anthropic`` **API** path (contradiction resolver on the api
  backend, batch mode, and the per-turn ``query-topics`` recall extractor —
  which, like every other call site, routes through the provider seam
  (:func:`athenaeum.provider.build_llm_client`) and is metered only when the
  resolved provider is ``api``). Constrained in real DOLLARS.

The in-memory :class:`~athenaeum.models.TokenUsage` accumulator is logged at
end-of-run and then DISCARDED — nothing persists spend across runs, so
"how much has athenaeum spent, and is any of it real money?" is unanswerable
from data (a code audit once mis-answered exactly this — see issue athenaeum#378).

This module appends **one JSONL record per pipeline run** to
``~/.cache/athenaeum/spend.jsonl``. Each record carries:

* ``provider`` — ``claude-cli`` vs ``anthropic``. This field is the whole
  point: it makes "are we spending real money?" an empirical question rather
  than a grep over the code.
* ``run_type`` — ``librarian`` / ``answers`` / ``query-topics`` / ... A shared
  constant set lives below (``RUN_TYPE_*``); a scheduled nightly compile
  tags itself ``librarian-nightly`` (issue athenaeum#1136) rather than the
  bare ``librarian`` an interactive/session run keeps using, so
  ``athenaeum spend --by-provider`` (:func:`summarize`'s ``by_provider``)
  can attribute burn to one apart from the other. Both belong to the SAME
  librarian *family* — see :func:`is_librarian_run_type`, which
  :mod:`athenaeum.drain_advisor` matches against instead of the exact
  ``"librarian"`` literal so a nightly row still counts toward observed
  drain throughput.
* ``models`` — the serving model-id(s).
* the FOUR token counters kept **separate** (cache-read is ~10x cheaper than
  input; collapsing them destroys the cost signal).
* ``estimated_cost_usd`` — provider-tagged: always ``0.0`` on the
  subscription path so subscription rows can never be summed into the dollar
  total.

Schema v2 (issue athenaeum#487, conforming to the shared accounting contract) adds,
additively — pre-v2 readers keep working:

* ``billing_mode`` — ``subscription`` | ``api``. The canonical vocabulary
  alongside ``subscription_covered``; real ``api`` dollars and ``subscription``
  notional are two metrics that are NEVER summed.
* ``tokens_by_model`` — per-model token attribution (``tokens x model`` is the
  fact; dollars are derived). A mixed-model row stays repriceable per model
  instead of collapsing into an unrepriceable blended total. A superset of
  hestia's ``cost-ledger.ts`` ``{input, output, total}`` shape (one reader
  serves both) plus athenaeum's cache/batch splits.
* ``notional_usd`` — the counterfactual API-rate cost of the run's tokens,
  so a subscription row reports utilization instead of reading as $0.

Pre-v2 rows (and any row with no per-model attribution) stay readable and are
counted as *unpriceable* by :func:`summarize` — never silently dropped.

Schema v3 (issue athenaeum#781) adds, additively — pre-v3 readers keep working:

* ``tokens_by_knob`` — per-KNOB token attribution, a SIBLING of
  ``tokens_by_model`` (same bucket shape), keyed by the model-knob string
  (``classify`` / ``write`` / ``resolve`` / ``topic`` / ``reasoning_t1`` /
  ``reasoning_t2`` — see ``prompt_registry._META_ROWS``, the single source of
  truth). ``tokens_by_model`` is deliberately NOT reshaped to carry this —
  it stays a superset of hestia's ``cost-ledger.ts`` shape so that cross-repo
  reader keeps working (see the ``tokens_by_model`` docstring above). A knob
  has no hestia counterpart, so it is athenaeum-only.

Pre-v3 rows (and any row with no per-knob attribution) stay readable and are
counted as *knob-unattributed* by :func:`summarize` — mirroring the
pre-v2/*unpriceable* treatment exactly: never dropped, still counted in
``record_count`` and their billing bucket.

Schema v5 (issue athenaeum#3146) adds, additively — pre-v5 readers keep working:

* ``account`` — an OPTIONAL opaque label naming who paid for the run
  (``ATHENAEUM_SPEND_ACCOUNT`` env > ``spend.account`` yaml; see
  :func:`athenaeum.config.resolve_spend_account`). Present only when
  configured — an unconfigured installation writes no ``account`` key at all.
  It lets an external reader split athenaeum's spend from other tools that
  share the same API key or subscription. It is never derived from the
  credential.

The record fields an EXTERNAL reader may rely on are pinned in
:data:`READER_CONTRACT_FIELDS` (and documented in
``docs/reference/data-formats.md``); everything else is internal detail.

The ledger is append-only and crash-safe: each record is a single
``O_APPEND`` write of one small line, and the reader tolerates a torn
trailing line. It records ONLY counts, model ids, run type, provider,
session id and timestamp — never prompt/response content, environment
values, or credentials.

**Repricing (issue athenaeum#788).** ``tokens_by_model`` exists so a historical row
can be repriced when a rate is corrected or made config-owned (athenaeum#783) —
:func:`reprice` is that door. It recomputes each row from its per-model
attribution against the CURRENT rate table and reports the delta against the
stored figure. It is **read-only**: the ledger is append-only by design, so
repricing reports a corrected number and never rewrites history. Rows with no
per-model attribution stay *unpriceable* — counted and reported, never dropped
and never priced at zero.

**Layering:** L3 service. Module scope imports :mod:`athenaeum.config` (L2)
and, as of issue athenaeum#980 (S5), :mod:`athenaeum.storage.filestore` (L0/L1, for the
shared :func:`~athenaeum.storage.filestore.append_line_durable` primitive — strictly
DOWNWARD, so no cycle). ``athenaeum.models.TokenUsage`` is a
``TYPE_CHECKING``-only import
(the type is never constructed here — callers pass their own accumulator in)
so this module carries no MODULE-SCOPE runtime dependency on
:mod:`athenaeum.models`. The athenaeum#788 reprice path takes a FUNCTION-level
import of :func:`athenaeum.models.cost_for_token_bucket` — the same
convention this module already uses for the :mod:`athenaeum.config` resolvers
— so that a reprice reuses the writer's own pricing arithmetic instead of
reimplementing (and drifting from) it. :mod:`athenaeum.models` imports nothing
from athenaeum, so no cycle is possible.
Consumed by the L4 pipeline (:mod:`athenaeum.librarian`, :mod:`athenaeum.drain`)
at the end of a run — never imports either back.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from athenaeum import run_overrides
from athenaeum.clock import now_iso
from athenaeum.clock import parse_ts_utc as _parse_ts
from athenaeum.config import (
    DEFAULT_SPEND_MAX_USD_PER_DAY,
    SPEND_SOURCE_ENV,
    SPEND_SOURCE_RUN,
    SPEND_SOURCE_SKIPPED,
    SpendLimit,
    resolve_cache_dir,
)
from athenaeum.request_context import current_caller
from athenaeum.storage import (
    BackendError,
    StorageFacade,
    dir_view,
    local,
)

if TYPE_CHECKING:  # avoid an import cycle at runtime (models imports nothing here)
    from athenaeum.models import TokenUsage

log = logging.getLogger(__name__)

#: Schema version stamped on every record so a future reader can migrate.
#: v2 (issue athenaeum#487) adds per-model token attribution (``tokens_by_model``),
#: the ``billing_mode`` vocabulary, and the ``notional_usd`` counterfactual —
#: all ADDITIVE. Pre-v2 rows stay readable and are counted as *unpriceable*
#: (they lack per-model attribution, so they cannot be repriced), never
#: dropped. v3 (issue athenaeum#781) adds per-KNOB token attribution
#: (``tokens_by_knob``), a SIBLING field alongside ``tokens_by_model`` —
#: also ADDITIVE. Pre-v3 rows stay readable and are counted as
#: *knob-unattributed*, never dropped. v4 (issue athenaeum#1289) adds per-SURFACE
#: input-token attribution (``tokens_by_surface``), a SIBLING field alongside
#: ``tokens_by_knob`` — also ADDITIVE. Unlike ``tokens_by_knob``, it always
#: carries a synthesized ``"unattributed"`` entry (see :func:`tokens_by_surface`)
#: so an un-tagged call site's spend is a visible remainder rather than a gap.
#: Pre-v4 rows stay readable and are counted as *surface-unattributed*, never
#: dropped. v5 (issue athenaeum#3146) adds an optional ``account`` label — an
#: opaque operator-chosen name for who paid (see
#: :func:`athenaeum.config.resolve_spend_account`). ADDITIVE and OPTIONAL: the
#: key is written only when a label is configured and is otherwise ABSENT
#: (never ``null``), so "not configured" stays distinct from every real value.
#: Pre-v5 rows read exactly as before. See the module docstring and
#: :func:`summarize`.
LEDGER_VERSION = 5

#: The record fields an EXTERNAL reader of ``spend.jsonl`` may rely on (issue
#: athenaeum#3146). A reader that reads anything else is reading internal
#: detail that may change without a schema bump. ``account`` is optional
#: (schema v5, present only when configured); every other field is written
#: on every v5 record. The rules a reader must follow — ``estimated_cost_usd``
#: is money only on ``billing_mode: "api"`` rows, ``notional_usd`` is never
#: money, and one record is one RUN (``api_calls`` carries the call count) —
#: are documented with this list in ``docs/reference/data-formats.md``.
#: ``tests/test_spend_reader_contract.py`` pins that every name here, and
#: every name the doc lists, is a member of a built record's keys.
READER_CONTRACT_FIELDS: tuple[str, ...] = (
    "ts",
    "v",
    "provider",
    "billing_mode",
    "run_type",
    "models",
    "api_calls",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "tokens_by_model",
    "estimated_cost_usd",
    "notional_usd",
    "account",
)

#: The two billing modes, in the shared accounting vocabulary. ``subscription`` notional
#: dollars and ``api`` real dollars are two metrics that are NEVER summed.
BILLING_MODE_SUBSCRIPTION = "subscription"
BILLING_MODE_API = "api"

#: Ledger filename under the cache dir.
LEDGER_FILENAME = "spend.jsonl"

#: The two transports, in the terms the ledger uses. ``resolve_provider``
#: returns ``api`` / ``claude-cli``; the ledger records the SDK path as
#: ``anthropic`` (the metered, real-dollar transport) to read naturally in a
#: report ("API $0.42") and ``claude-cli`` unchanged (the subscription path).
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_CLAUDE_CLI = "claude-cli"
#: Jev (TypeSafe AI) typed-decision backend (issue athenaeum#1997). Routed
#: through ``decision_provider.py``, NOT ``provider.resolve_provider`` — see
#: that module's docstring for why the two provider vocabularies stay
#: separate. Mapped explicitly in :func:`ledger_provider` so a Jev-routed
#: call is never mislabeled as Anthropic API spend.
PROVIDER_JEV = "jev"

#: The ``run_type`` vocabulary (issue athenaeum#1136). Previously every call
#: site passed a bare string literal with no shared source of truth — the
#: module docstring's ``run_type`` line above was the only place the
#: vocabulary was written down. ``RUN_TYPE_LIBRARIAN`` is UNCHANGED: every
#: pre-athenaeum#1136 caller (and every non-nightly ``athenaeum run``
#: invocation today) keeps writing this exact value, so an operator who
#: never touches ``--run-type``/``ATHENAEUM_RUN_TYPE`` sees byte-identical
#: ledger rows. ``RUN_TYPE_LIBRARIAN_NIGHTLY`` is the new value a scheduled
#: nightly compile declares itself with, so ``athenaeum spend
#: --by-provider`` can attribute burn to it separately from an interactive
#: session — see :func:`is_librarian_run_type` for why this is a FAMILY
#: (matched by prefix) rather than a second exact literal.
RUN_TYPE_LIBRARIAN = "librarian"
RUN_TYPE_LIBRARIAN_NIGHTLY = "librarian-nightly"
#: A librarian compile started by ``athenaeum ingest --if-triggered`` when a
#: configured trigger fired (issue athenaeum#3146), so triggered spend is
#: attributable apart from interactive/session-end runs (``librarian``) and
#: the scheduled nightly (``librarian-nightly``). A member of the librarian
#: FAMILY — :func:`is_librarian_run_type` matches it by prefix.
RUN_TYPE_LIBRARIAN_TRIGGERED = "librarian-triggered"
RUN_TYPE_ANSWERS = "answers"
RUN_TYPE_QUERY_TOPICS = "query-topics"
RUN_TYPE_MEMORY_CLASS_BACKFILL = "memory-class-backfill"
RUN_TYPE_DESCRIPTION_BACKFILL = "description-backfill"
RUN_TYPE_AUDIT = "audit"
#: The athenaeum#188 reresolve pass's Jev-routed decision calls (issue
#: athenaeum#1997). Separate from RUN_TYPE_ANSWERS/RUN_TYPE_LIBRARIAN so a
#: Jev ledger row is distinguishable from the text-provider resolver calls
#: it stands in for.
RUN_TYPE_RERESOLVE = "reresolve"
#: ``athenaeum triage run`` with the page reader (athenaeum#4355).
RUN_TYPE_TRIAGE = "triage"


def is_librarian_run_type(run_type: object) -> bool:
    """True for ``RUN_TYPE_LIBRARIAN`` and every member of its FAMILY (athenaeum#1136).

    A family member is ``RUN_TYPE_LIBRARIAN`` itself, or any value prefixed
    ``"librarian-"`` (currently :data:`RUN_TYPE_LIBRARIAN_NIGHTLY` and
    :data:`RUN_TYPE_LIBRARIAN_TRIGGERED`, but
    written as a prefix match rather than a second exact literal so a future
    librarian-family run_type doesn't need a THIRD call site updated to
    match it). :mod:`athenaeum.drain_advisor` uses this — NOT an exact
    ``== RUN_TYPE_LIBRARIAN`` comparison — to decide whether a ledger row
    informs the observed files-per-night drain rate: matching only the bare
    literal would silently drop every nightly row from that calculation the
    moment the nightly started tagging itself distinctly, degrading drain
    advice with no error (the exact trap this function exists to close).
    Non-string input (missing/malformed ``run_type`` field on a hand-edited
    or pre-v1 ledger row) returns ``False`` rather than raising.
    """
    if not isinstance(run_type, str):
        return False
    return run_type == RUN_TYPE_LIBRARIAN or run_type.startswith(
        RUN_TYPE_LIBRARIAN + "-"
    )


def ledger_provider(resolved_provider: str | None) -> str:
    """Map a :func:`resolve_provider` (or Jev decision-provider, athenaeum#1997)
    value to the ledger's provider term.

    ``"jev"`` is handled explicitly — without this branch a Jev-routed call
    would fall through to the ``else`` and be mislabeled as Anthropic API
    spend (the exact AC athenaeum#1997 calls out).
    """
    if resolved_provider == "claude-cli":
        return PROVIDER_CLAUDE_CLI
    if resolved_provider == "jev":
        return PROVIDER_JEV
    return PROVIDER_ANTHROPIC


def default_cache_dir() -> Path:
    """Default athenaeum cache dir (``ATHENAEUM_CACHE_DIR`` env, else
    ``~/.cache/athenaeum``).

    Issue athenaeum#521: routes through the shared resolver so the spend ledger lands
    under the same cache dir the rest of athenaeum honours, instead of ignoring
    ``ATHENAEUM_CACHE_DIR``.
    """
    return local.probe(resolve_cache_dir()).resolved


def default_ledger_path(cache_dir: Path | None = None) -> Path:
    """Resolve the ledger path: ``<cache_dir>/spend.jsonl`` (cache dir default)."""
    base = cache_dir if cache_dir is not None else default_cache_dir()
    return Path(base) / LEDGER_FILENAME


def _has_migrated_content(path: Path) -> bool:
    """``True`` only when *path* exists AND carries at least one byte.

    Originally mirrored a near-identical copy in ``athenaeum.llm_schemas``
    and ``athenaeum.push_metrics`` (issue athenaeum#1512 audit: all three
    modules' two-branch rule shared the same defect). Bare ``exists()``
    treats a stray ``touch``, a partially-written file from a crashed run,
    or an empty file some other process created as proof of a completed
    migration — permanently repointing every subsequent read/write away
    from a populated legacy ledger with no rows actually moved.
    ``is_file()`` (not ``exists()``) so a *directory* at the path, which
    ``stat().st_size`` reports as non-zero on most filesystems, is not
    mistaken for rows.

    Since issue athenaeum#1601 this no longer gates resolution for
    :func:`durable_ledger_path` — that ledger always resolves to the cache
    dir now. It still gates resolution for :func:`reservation_ledger_path`
    below, a separate out-of-scope artifact (the batch-reservation ledger)
    whose own legacy-fallback migration rule still needs this predicate.
    Issue athenaeum#2467 removed the ``llm_schemas``/``push_metrics``
    copies along with the one-time stranded-ledger warnings they existed
    solely to gate (neither had any other caller); this copy is kept for
    that reason.
    """
    try:
        stamp = dir_view(path.parent).files.stamp(path.name)
    except (OSError, BackendError, local.LocalRefusal):
        return False
    return stamp is not None and stamp.size > 0


def _ledger_kind_for(path: Path) -> str:
    """The registered cache ledger kind whose file is named like *path*."""
    for name, registered in local.kinds().items():
        if (
            registered.anchor == "cache"
            and registered.shape == "file"
            and "ledger" in registered.apis
            and registered.relpath == path.name
        ):
            return name
    raise local.LocalRefusal(f"no registered ledger kind for {path.name!r}")


def _migrate_legacy_ledger(legacy_path: Path, new_path: Path) -> None:
    """One-time, concurrency-safe migration of *legacy_path*'s records into
    *new_path* (issue athenaeum#2469).

    Called from a ledger's own path resolver on every resolution. The common
    case — no legacy file, or a previous call already migrated and removed
    it — is a single :func:`_has_migrated_content` check (``is_file`` +
    ``stat``), which gates everything below it; this is a no-op whenever that
    check is ``False``.

    **Concurrency.** Two processes racing this function at the same instant
    must neither lose nor duplicate a record. The exclusivity primitive is
    ``os.rename`` within *legacy_path*'s own directory, which POSIX
    guarantees is atomic: at most one of two concurrent ``rename`` calls can
    see *legacy_path* still present, because whichever succeeds first removes
    it out from under the other. The loser's ``rename`` raises ``OSError``
    (typically ``FileNotFoundError``) and returns immediately, trusting the
    winner (or, if the winner crashed mid-migration, a future attempt once a
    legacy file reappears) to finish the merge. Each line of the claimed file
    is appended individually through
    :func:`athenaeum.storage.filestore.append_line_durable` — the same ``O_APPEND`` +
    ``fsync`` primitive every writer in this module already uses — so a
    record a live writer appends to *new_path* at the same moment interleaves
    safely instead of being lost or overwritten. The claimed file is removed
    only after every line has been appended.

    This function copies LINES, not records: it never parses JSON. A legacy
    file holding no parseable records — a non-empty file whose lines are not
    valid ledger rows, or a lone header/blank line — costs nothing extra and
    raises nothing; every reader of these ledgers already tolerates an
    unparseable line (see e.g.
    :func:`athenaeum.batch_state.read_reconcile_ledger`). A zero-byte file is
    excluded upfront by :func:`_has_migrated_content` and is left in place,
    untouched. For the same reason the read uses ``errors="replace"``: one
    corrupt byte must not strand the whole file in the knowledge root
    forever, which is precisely what this issue exists to prevent, and a
    replaced character is a line those readers already skip.

    **Failure paths** (raised as a bug prediction on PR athenaeum#2511).
    The claimed file is never left under a name nothing looks at again when
    that is avoidable: a read failure hands the claim BACK to *legacy_path*
    intact, so a later call retries it. A failure part-way through the
    append loop cannot be handed back — a retry would duplicate the lines
    already written — so the claim stays put, intact and named, and is
    logged loudly. Either way this function does not raise: it sits on the
    read path of every ledger access, so a migration that cannot finish
    degrades to "the cache dir is still the answer" rather than breaking
    the caller.
    """
    if not _has_migrated_content(legacy_path):
        return
    claim_path = legacy_path.with_name(legacy_path.name + ".migrating")
    # athenaeum#3865: the steps below run under the open store of the knowledge
    # root (the wiki root's parent), so they are gated and screened. Only reached
    # when a populated legacy file exists; the common no-op path above never opens
    # a store. Behaviour is unchanged, so no store is opened where opening one
    # would make this migration fail where it used to succeed: with no ambient
    # caller the store refuses every call, and a cache dir inside the knowledge
    # root cannot share it with an open store (a machine-local ledger may not
    # live inside a store location). There the steps run as they always did.
    knowledge_root = os.path.abspath(legacy_path.parent.parent)
    if current_caller() is not None and not os.path.abspath(new_path).startswith(
        knowledge_root + os.sep
    ):
        try:
            from athenaeum.storage import facade_for

            facade_for(knowledge_root)
        except (OSError, BackendError, local.LocalRefusal, ValueError) as exc:
            log.warning(
                "could not open the store for the legacy ledger %s (%s: %s) — "
                "migrating without one",
                legacy_path,
                type(exc).__name__,
                exc,
            )
    files = dir_view(legacy_path.parent).files
    try:
        files.move(legacy_path.name, claim_path.name, overwrite=True)
    except (OSError, BackendError, local.LocalRefusal):
        # Lost the race to another process, or nothing left to claim.
        return
    try:
        claimed = files.read(claim_path.name)
        if claimed is None:
            raise FileNotFoundError(f"{claim_path} vanished after it was claimed")
        text = claimed.decode("utf-8", errors="replace")
    except (OSError, BackendError, local.LocalRefusal) as exc:
        # Nothing has been appended yet, so the claim can be handed back
        # intact and a later call will retry it. Renaming it back is what
        # keeps a transient read error from stranding the records under a
        # `.migrating` name no code path ever looks at again.
        log.warning(
            "could not read the claimed legacy ledger %s during migration "
            "(%s: %s) — returning it to %s for a later attempt",
            claim_path,
            type(exc).__name__,
            exc,
            legacy_path,
        )
        try:
            files.move(claim_path.name, legacy_path.name, overwrite=True)
        except (OSError, BackendError, local.LocalRefusal) as undo_exc:
            log.warning(
                "could not return the claimed legacy ledger %s to %s "
                "(%s: %s) — its records are intact at %s and need moving by hand",
                claim_path,
                legacy_path,
                type(undo_exc).__name__,
                undo_exc,
                claim_path,
            )
        return
    try:
        destination = local.ledger(_ledger_kind_for(new_path), cache_dir=new_path.parent)
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            destination.append_line(line + "\n")
    except (OSError, local.LocalRefusal) as exc:
        # A partial append has already happened, so the claim CANNOT be
        # handed back — a retry would duplicate the lines already written.
        # Leave it where it is, intact and named, and say so loudly. This
        # resolver is on the read path of every ledger access, so it must
        # not raise: a migration that cannot finish degrades to "the new
        # path is still the answer", never to a broken caller.
        log.warning(
            "could not finish migrating %s into %s (%s: %s) — the remaining "
            "records are intact at %s; it is left in place rather than "
            "retried, because a retry would duplicate what was already "
            "appended",
            legacy_path,
            new_path,
            type(exc).__name__,
            exc,
            claim_path,
        )
        return
    try:
        files.delete(claim_path.name)
    except (OSError, BackendError, local.LocalRefusal) as exc:
        log.warning(
            "migrated %s into %s but could not remove the claimed legacy "
            "file %s (%s: %s)",
            legacy_path,
            new_path,
            claim_path,
            type(exc).__name__,
            exc,
        )


def durable_ledger_path(
    store: StorageFacade | None = None,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Always ``<cache_dir>/spend.jsonl`` — NEVER ``<wiki_root>/``.

    *store* is retained (every caller passes
    it) but is unused here, so it is not resolved: it
    is no longer a write target, and — since issue athenaeum#2467 removed
    the one-time stranded-ledger warning this function used to emit — it is
    no longer read either. A ``spend.jsonl`` left over at the withdrawn
    wiki-root location from before issue athenaeum#1601 moved this ledger is
    now simply ignored.

    **Docstring rewrite, issue athenaeum#1601 (2026-09-15) — supersedes the
    ruling below.** This function used to read issue athenaeum#980 AC4 as
    "move it to ``wiki_root``" and, unlike
    :func:`athenaeum.push_metrics.durable_push_records_path`, kept doing so:
    the prior text here concluded "no equivalent acceptance was found for
    ``spend.jsonl``" (unlike the push-records ledger's explicit
    athenaeum#749 "outside the wiki corpus" AC) and left it resolving into
    ``wiki_root`` once populated.

    **The athenaeum#749-equivalence finding, recorded 2026-09-15:** that conclusion
    tested the wrong thing — whether *this specific ledger* carried
    identical AC wording — rather than whether the *substance* of
    athenaeum#749 (telemetry must stay "outside the wiki corpus (so they
    never become claims and never enter the embedded index)") applies here
    too. It does: ``spend.jsonl`` is append-only cost telemetry with the same
    shape and the same hazard as ``_push_records.jsonl`` —
    :meth:`athenaeum.storage.filestore.FilesystemStore.snapshot` is ``git add -A`` over
    ``knowledge_root``, so a populated ledger anywhere inside it is committed
    into corpus history on every librarian snapshot regardless of whether its
    governing issue used those exact words. The operator decision recorded in
    issue athenaeum#1601 (2026-09-15) makes that equivalence explicit for
    both ``spend.jsonl`` and ``_llm_schema_observations.jsonl``, and directs
    both to the cache dir — the same fix issue athenaeum#1591 already made
    for ``_push_records.jsonl``. This ledger now mirrors
    :func:`athenaeum.push_metrics.durable_push_records_path` exactly again;
    the "do not restore symmetry" instruction the prior text left here is
    withdrawn along with the ruling it protected. R3's class/scope
    declaration is unchanged (``operational``/``store-durable``) — see
    :data:`athenaeum.storage.filestore.ARTIFACT_REGISTRY`'s ``spend-ledger`` entry;
    "store-durable" never implied "wiki root" (§5.2's post-athenaeum#1591
    correction note, generalized by athenaeum#1601).
    """
    canonical_path = default_ledger_path(cache_dir)
    return canonical_path


def resolve_ledger_path(
    config: dict[str, Any] | None = None,
    *,
    cache_dir: Path | None = None,
    store: StorageFacade | None = None,
) -> Path:
    """Resolve the active ledger path: explicit override else the default.

    Honours ``spend.ledger_path`` / ``ATHENAEUM_SPEND_LEDGER`` (a full file
    path) first. Otherwise: when *store* is supplied, resolves via
    :func:`durable_ledger_path` — since issue athenaeum#1601 that is always
    ``<cache_dir>/spend.jsonl``, and *store* is otherwise unused (issue
    athenaeum#2467 removed the one-time stranded-file warning it used to
    feed); when *store* is omitted, resolution is the same
    ``<cache_dir>/spend.jsonl``. A caller either way gets the identical
    answer for a given ``cache_dir`` — there is no longer a wiki-root branch
    to diverge on.
    """
    from athenaeum.config import resolve_spend_ledger_path

    override = resolve_spend_ledger_path(config)
    if override is not None:
        return override
    if store is not None:
        return durable_ledger_path(store, cache_dir=cache_dir)
    return default_ledger_path(cache_dir)


# ---------------------------------------------------------------------------
# Record construction + append
# ---------------------------------------------------------------------------


def _now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


#: Per-model counters carried on ``tokens_by_model`` beyond hestia's core
#: ``{input, output, total}`` — athenaeum's cache/batch splits (athenaeum#487 keeps
#: them; athenaeum#239/#236 make them cost-relevant). A hestia-shaped reader that only
#: reads ``input``/``output``/``total`` ignores these extra keys, so one reader
#: serves both ledgers.
_PER_MODEL_DETAIL_KEYS: tuple[str, ...] = (
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "batch_input_tokens",
    "batch_output_tokens",
    "batch_cache_creation_input_tokens",
    "batch_cache_read_input_tokens",
)


def tokens_by_model(usage: "TokenUsage") -> dict[str, dict[str, int]]:
    """Per-model token attribution for a ledger row (issue athenaeum#487).

    Keyed by model-id, each value is a SUPERSET of hestia's
    ``cost-ledger.ts`` ``CostLedgerTokens`` shape — the core
    ``{input, output, total}`` (``total`` excludes cache, matching hestia so
    one reader serves both ledgers) plus athenaeum's cache/batch
    detail. Sourced from :attr:`TokenUsage.per_model`, which the tier/batch
    call sites populate with the ``model=`` kwarg (athenaeum#247). Empty when the run
    tagged no model — such a row carries no per-model attribution and is
    therefore *unpriceable* (see :func:`summarize`).
    """
    out: dict[str, dict[str, int]] = {}
    for model, bucket in usage.per_model.items():
        inp = int(bucket.get("input_tokens", 0) or 0)
        outp = int(bucket.get("output_tokens", 0) or 0)
        entry = {"input": inp, "output": outp, "total": inp + outp}
        for key in _PER_MODEL_DETAIL_KEYS:
            entry[key] = int(bucket.get(key, 0) or 0)
        out[model] = entry
    return out


def tokens_by_knob(usage: "TokenUsage") -> dict[str, dict[str, int]]:
    """Per-knob token attribution for a ledger row (issue athenaeum#781).

    Same bucket shape as :func:`tokens_by_model` — a SIBLING field, not a
    reshape of it (``tokens_by_model`` keeps its existing shape so the
    hestia ``cost-ledger.ts`` reader is unaffected; a knob has no hestia
    counterpart). Sourced from :attr:`TokenUsage.per_knob`, which each call
    site populates with the same ``knob=`` string it already passes to
    :func:`athenaeum.config.resolve_model`. Empty when the run tagged no
    knob — such a row carries no per-knob attribution and is therefore
    *knob-unattributed* (see :func:`summarize`), mirroring how an
    untagged-model row is *unpriceable*.
    """
    out: dict[str, dict[str, int]] = {}
    for knob, bucket in usage.per_knob.items():
        inp = int(bucket.get("input_tokens", 0) or 0)
        outp = int(bucket.get("output_tokens", 0) or 0)
        entry = {"input": inp, "output": outp, "total": inp + outp}
        for key in _PER_MODEL_DETAIL_KEYS:
            entry[key] = int(bucket.get(key, 0) or 0)
        out[knob] = entry
    return out


def tokens_by_surface(usage: "TokenUsage") -> dict[str, dict[str, int]]:
    """Per-surface INPUT-token attribution for a ledger row (issue athenaeum#1289).

    A SIBLING of :func:`tokens_by_knob` — same bucket shape, sourced from
    :attr:`TokenUsage.per_surface`, which the six declared non-batched
    surfaces (``athenaeum.models.SURFACE_*`` — see that module for the
    citation and the batch.py source each name traces to) tag via the
    ``surface=`` kwarg threaded through ``add()``/``add_tokens()``/
    ``add_batch_tokens()``.

    UNLIKE ``tokens_by_knob``/``tokens_by_model``, this is never simply
    empty when a run tagged no surface: it always carries a synthesized
    ``"unattributed"`` entry (:data:`athenaeum.models.SURFACE_UNATTRIBUTED`)
    equal to the run's totals minus the sum of every explicitly-tagged
    surface — batched tier-2/tier-3, and every other knob this issue does
    not attribute (reasoning tiers, topic, rule_proposals, the freetext-edit
    resolver path, ...) land there rather than silently vanishing. This is
    what makes the conservation property true BY CONSTRUCTION: summing every
    entry's ``"input"`` here always equals ``usage.input_tokens`` exactly,
    whether or not any of the six surfaces fired this run.
    """
    from athenaeum.models import SURFACE_UNATTRIBUTED

    out: dict[str, dict[str, int]] = {}
    attributed_input = 0
    attributed_output = 0
    for surface, bucket in usage.per_surface.items():
        inp = int(bucket.get("input_tokens", 0) or 0)
        outp = int(bucket.get("output_tokens", 0) or 0)
        entry = {"input": inp, "output": outp, "total": inp + outp}
        for key in _PER_MODEL_DETAIL_KEYS:
            entry[key] = int(bucket.get(key, 0) or 0)
        out[surface] = entry
        attributed_input += inp
        attributed_output += outp
    remainder_input = usage.input_tokens - attributed_input
    remainder_output = usage.output_tokens - attributed_output
    out[SURFACE_UNATTRIBUTED] = {
        "input": remainder_input,
        "output": remainder_output,
        "total": remainder_input + remainder_output,
    }
    return out


def build_record(
    usage: "TokenUsage",
    *,
    run_type: str,
    provider: str,
    session_id: str | None = None,
    files_processed: int | None = None,
    ts: datetime | None = None,
    account: str | None = None,
) -> dict[str, Any]:
    """Build one ledger record from a :class:`TokenUsage` accumulator.

    *provider* is a :func:`resolve_provider` value (``api`` / ``claude-cli``);
    it is mapped to the ledger term via :func:`ledger_provider`. The USD figure
    is provider-tagged — ``0.0`` on the subscription path regardless of the
    accumulator's ``subscription_covered`` flag — so subscription rows can
    never be summed into a dollar total downstream.

    *files_processed* (issue athenaeum#470) is the count of raw intake files the run
    actually drained (compiled + removed from the queue). Added only when given
    so pre-athenaeum#470 readers and non-file run types (``answers`` / ``query-topics``)
    are unaffected; the backlog-drain advisor reads it to derive observed
    files-per-run throughput across runs.

    *account* (issue athenaeum#3146, schema v5) is the optional operator label
    for who paid — already validated by
    :func:`athenaeum.config.resolve_spend_account`. Added only when given:
    ``None`` leaves the key out entirely rather than writing ``null``.
    """
    prov = ledger_provider(provider)
    is_subscription = prov == PROVIDER_CLAUDE_CLI
    usd = 0.0 if is_subscription else round(usage.estimated_cost_usd, 6)
    record = {
        "v": LEDGER_VERSION,
        "ts": now_iso(ts),
        "run_type": run_type,
        "provider": prov,
        # ``billing_mode`` (issue athenaeum#487) is the canonical vocabulary;
        # ``subscription_covered`` is retained ADDITIVELY so pre-v2 readers keep
        # working. Real ``api`` dollars and ``subscription`` notional are never
        # summed.
        "billing_mode": BILLING_MODE_SUBSCRIPTION if is_subscription else BILLING_MODE_API,
        "subscription_covered": is_subscription,
        "session_id": session_id,
        "models": sorted(usage.per_model.keys()),
        # Per-model token attribution (issue athenaeum#487): the fact is
        # tokens x model x timestamp, so a mixed-model row stays repriceable per
        # model instead of collapsing into an unrepriceable blended total.
        "tokens_by_model": tokens_by_model(usage),
        # Per-knob token attribution (issue athenaeum#781): a SIBLING of
        # tokens_by_model, not a reshape — answers "what does the
        # contradiction resolver / write / classify / ... knob cost me?",
        # which run_type/models cannot answer on their own (see the module
        # docstring's v3 note).
        "tokens_by_knob": tokens_by_knob(usage),
        # Per-surface INPUT-token attribution (issue athenaeum#1289): a SIBLING
        # of tokens_by_knob, not a reshape — answers "of my non-batched
        # spend, how much went to the C4 resolver / a same-page merge / a
        # truncation retry / the full-echo fallback?" (the six surfaces
        # batch.py's module docstring declares out of the Batch API's
        # scope), which knob/model cannot answer on their own since several
        # of the six share a knob with ordinary batched traffic. Always
        # carries an "unattributed" remainder — see tokens_by_surface's
        # docstring.
        "tokens_by_surface": tokens_by_surface(usage),
        "api_calls": usage.api_calls,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_creation_input_tokens": usage.cache_creation_input_tokens,
        "cache_read_input_tokens": usage.cache_read_input_tokens,
        "batch_input_tokens": usage.batch_input_tokens,
        "batch_output_tokens": usage.batch_output_tokens,
        "total_tokens": usage.total_tokens,
        # ``estimated_cost_usd`` stays provider-tagged (0 on the subscription
        # path — never summed into a dollar total). ``notional_usd`` (issue
        # athenaeum#487) is the counterfactual API-rate cost of the same tokens: it
        # equals ``estimated_cost_usd`` on an api row and reveals a subscription
        # row's utilization instead of leaving it reading as $0 of activity.
        "estimated_cost_usd": usd,
        "notional_usd": round(usage.notional_cost_usd, 6),
    }
    if usage.batch_ids:
        # athenaeum#4188: which batches this row accounts for, so an
        # interrupted run's cost is booked exactly once.
        record["batch_ids"] = sorted(usage.batch_ids)
    if files_processed is not None:
        record["files_processed"] = int(files_processed)
    if account is not None:
        record["account"] = account
    return record


def _append_line(path: Path, line: str) -> None:
    """Append one line to *path* durably (``O_APPEND`` + fsync), via
    the local ledger face, the single shared
    implementation issue athenaeum#980 (S5) collapsed this module's copy onto
    (design note §2.4 / §6.2)."""
    local.ledger("spend_ledger", override=path).append_line(line)


#: Set while this thread holds the ledger lock: a signal handler that records
#: spend meanwhile must not wait on a lock its own thread holds.
_ledger_lock_held = threading.local()


@contextmanager
def _once_per_batch(
    usage: "TokenUsage", target: Path, config: dict[str, Any] | None
) -> Iterator["TokenUsage"]:
    """Yield *usage* without the batches *target* already names, holding its lock."""
    from athenaeum.config import resolve_spend_ledger_enabled

    if not usage.batch_ids or not resolve_spend_ledger_enabled(config):
        yield usage  # nothing to dedupe, or the append writes nothing
        return

    def unbooked() -> "TokenUsage":
        named = {
            batch_id
            for row in read_ledger(target)
            for batch_id in row.get("batch_ids") or []
        }
        duplicates = set(usage.batch_ids) & named
        return usage.without_batches(duplicates) if duplicates else usage

    if getattr(_ledger_lock_held, "value", False):
        yield unbooked()
        return
    _ledger_lock_held.value = True
    try:
        with local.lock("spend_ledger_lock", override=f"{target}.lock"):
            yield unbooked()
    finally:
        _ledger_lock_held.value = False


def record_spend(
    usage: "TokenUsage",
    *,
    run_type: str,
    provider: str,
    session_id: str | None = None,
    files_processed: int | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    store: StorageFacade | None = None,
    ledger_path: Path | None = None,
    ts: datetime | None = None,
    late: bool = False,
) -> bool:
    """Append one spend record for a finished pipeline run. Best-effort.

    A collected batch that a row in the ledger already names is left out, under
    a lock on the ledger, so each batch is booked once (athenaeum#4188). *late*
    marks a row written for a run that stopped before writing its own.

    No-ops (returns ``False``) when the ledger is disabled or *usage* recorded
    nothing (no calls and no tokens). Every failure is swallowed and logged at
    debug level: a ledger write must NEVER break or slow the run it measures.
    Returns ``True`` when a record was written.

    *store*, when supplied, is passed to :func:`resolve_ledger_path` /
    :func:`durable_ledger_path`, which now ignores it (issue athenaeum#2467
    removed the stranded-ledger warning it used to feed); it never changes
    where this write lands. Resolution is the cache dir either way.
    """
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else resolve_ledger_path(config, cache_dir=cache_dir, store=store)
        )
        with _once_per_batch(usage, target, config) as unbooked:
            return _append_spend(
                unbooked,
                run_type=run_type,
                provider=provider,
                session_id=session_id,
                files_processed=files_processed,
                config=config,
                cache_dir=cache_dir,
                store=store,
                ledger_path=target,
                ts=ts,
                late=late,
            )
    except Exception as exc:  # noqa: BLE001 — ledger must never break a run
        log.warning(
            "spend ledger write FAILED (%s): %s",
            type(exc).__name__,
            exc,
        )
        return False


def _append_spend(
    usage: "TokenUsage",
    *,
    run_type: str,
    provider: str,
    session_id: str | None = None,
    files_processed: int | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    store: StorageFacade | None = None,
    ledger_path: Path | None = None,
    ts: datetime | None = None,
    late: bool = False,
) -> bool:
    """The unlocked append behind :func:`record_spend`."""
    try:
        from athenaeum.config import resolve_spend_account, resolve_spend_ledger_enabled

        if not resolve_spend_ledger_enabled(config):
            return False
        # Nothing happened — don't clutter the ledger with empty runs.
        # ``billable_tokens`` (issue athenaeum#1137), not ``total_tokens``: a
        # subscription run consisting only of cache traffic (zero input,
        # zero output) would otherwise read as "nothing happened" and be
        # silently dropped from the ledger, the same cache-blind bug one
        # layer down from the ceiling comparisons this issue fixes.
        if usage.api_calls == 0 and usage.billable_tokens == 0:
            return False
        record = build_record(
            usage,
            run_type=run_type,
            provider=provider,
            session_id=session_id,
            files_processed=files_processed,
            # Issue athenaeum#3146: one label per installation, resolved per
            # write. record_spend_per_knob_provider routes every per-provider
            # row through this function, so a split run carries the SAME
            # label on its api and subscription rows alike.
            account=resolve_spend_account(config),
            ts=ts,
        )
        if late:
            # athenaeum#4188: written after the run that collected it.
            record["booked_late"] = True
        target = (
            ledger_path
            if ledger_path is not None
            else resolve_ledger_path(config, cache_dir=cache_dir, store=store)
        )
        _append_line(target, json.dumps(record, separators=(",", ":")) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001 — ledger must never break a run
        # Issue athenaeum#568 (H1): a failed ledger write was invisible at debug level,
        # yet ``drain.run_drain``'s MANDATORY cumulative dollar ceiling is
        # computed by re-reading this ledger — a silent failure makes it read
        # $0 forever (unbounded real spend), and reports $0 to the cross-repo
        # accounting contract (athenaeum#487), indistinguishable from an idle day. Log
        # LOUDLY (WARNING) and keep returning ``False`` so callers can act.
        log.warning(
            "spend ledger write FAILED (%s): %s — cumulative spend ceilings "
            "that read this ledger will under-count; the drain guard verifies "
            "writability at startup (issue athenaeum#568)",
            type(exc).__name__,
            exc,
        )
        return False


def record_spend_per_knob_provider(
    usage: "TokenUsage",
    knob_providers: dict[str, str],
    knob_models: dict[str, str],
    *,
    run_type: str,
    default_provider: str,
    session_id: str | None = None,
    files_processed: int | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    store: StorageFacade | None = None,
    ledger_path: Path | None = None,
) -> bool:
    """Split *usage* into one ledger row PER DISTINCT PROVIDER actually used
    this run (issue athenaeum#841 AC2), instead of :func:`record_spend`'s
    single ``provider=`` assumption.

    :func:`record_spend` assumes one provider served the whole run.
    Issue athenaeum#841 threads a per-knob client through the librarian
    pipeline, so a single run can now genuinely mix providers (e.g.
    ``classify`` on ``claude-cli`` while ``write`` stays on ``api``) — no
    single ``provider=`` on one ledger row is fully correct any more, and
    ``athenaeum spend --by-knob``'s ``{subscription, api, unknown}`` split
    (derived from each ROW's ``provider`` field) would misattribute every
    knob in a mixed run to whichever provider happened to be passed.

    Groups ``usage.per_knob``'s token buckets by each knob's ACTUAL resolved
    provider (*knob_providers*, keyed by knob — see
    :func:`athenaeum.librarian._arm_run_deadline`) and writes one
    :func:`record_spend` row per distinct provider, each carrying only that
    provider's own token/knob/model attribution (*knob_models* — each
    knob resolves to exactly one model for the whole run) and the correct
    ``billing_mode``. A knob with tokens but no entry in *knob_providers* (or
    *knob_models*) falls back to *default_provider* (unmodeled) — defensive,
    should not happen for a caller that resolves every knob it tags.

    A run whose knobs all resolve to ONE provider (the common case: no
    ``llm.providers.<knob>`` override, or every override agrees with the
    global default) writes exactly the SAME single row :func:`record_spend`
    would have written — byte-identical ledger output for the default
    config (mirrors this epic's AC6 elsewhere).

    ``api_calls`` and *files_processed* are NOT split per provider — the
    accumulator tracks ``api_calls`` as one run-level counter, not
    knob-attributed, so precise per-provider call counts aren't derivable.
    Both ride on the row for *default_provider* only, so summing them across
    a run's ledger rows still equals the true run-level figure exactly once,
    never double-counted or dropped. Untagged tokens (``usage.input_tokens``
    etc. minus the per-knob-tagged subset — e.g. a call site that forgot a
    ``knob=`` tag) also ride on the *default_provider* row, so no token
    silently vanishes from the ledger.
    """
    # Cache-inclusive basis (issue athenaeum#1137) — same reasoning as
    # record_spend's identical guard above; this function short-circuits
    # BEFORE ever reaching that guard for a multi-provider run, so it needs
    # the same fix independently.
    if usage.api_calls == 0 and usage.billable_tokens == 0:
        return False

    providers_used = {
        knob_providers.get(knob, default_provider) for knob in usage.per_knob
    }
    # Always include the default provider's row — it carries api_calls,
    # files_processed, and any untagged remainder even when every tagged
    # knob happens to resolve elsewhere.
    providers_used.add(default_provider)
    if len(providers_used) <= 1:
        return record_spend(
            usage,
            run_type=run_type,
            provider=default_provider,
            session_id=session_id,
            files_processed=files_processed,
            config=config,
            cache_dir=cache_dir,
            store=store,
            ledger_path=ledger_path,
        )

    try:
        target = (
            ledger_path
            if ledger_path is not None
            else resolve_ledger_path(config, cache_dir=cache_dir, store=store)
        )
        with _once_per_batch(usage, target, config) as unbooked:
            return _append_split(
                unbooked,
                knob_providers,
                knob_models,
                providers_used,
                run_type=run_type,
                default_provider=default_provider,
                session_id=session_id,
                files_processed=files_processed,
                config=config,
                cache_dir=cache_dir,
                store=store,
                ledger_path=target,
            )
    except Exception as exc:  # noqa: BLE001 — ledger must never break a run
        log.warning(
            "spend ledger write FAILED (%s): %s",
            type(exc).__name__,
            exc,
        )
        return False


def _append_split(
    usage: "TokenUsage",
    knob_providers: dict[str, str],
    knob_models: dict[str, str],
    providers_used: set[str],
    *,
    run_type: str,
    default_provider: str,
    session_id: str | None,
    files_processed: int | None,
    config: dict[str, Any] | None,
    cache_dir: Path | None,
    store: StorageFacade | None,
    ledger_path: Path,
) -> bool:
    """One row per provider, under the lock :func:`record_spend_per_knob_provider` holds."""
    from athenaeum.models import TokenUsage as _TokenUsage

    _KEYS = (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    )
    tagged_totals = {k: 0 for k in _KEYS}
    for bucket in usage.per_knob.values():
        for k in _KEYS:
            tagged_totals[k] += int(bucket.get(k, 0) or 0)

    wrote_any = False
    for provider in sorted(providers_used):
        sub = _TokenUsage()
        sub.subscription_covered = provider == "claude-cli"
        for knob, bucket in usage.per_knob.items():
            if knob_providers.get(knob, default_provider) != provider:
                continue
            sub.batch_ids.update(
                {b: k for b, k in usage.batch_ids.items() if k == knob}
            )
            # ``add_tokens`` (not ``add``) — ``api_calls`` is set explicitly
            # below from *usage*'s own counter, not incremented once per
            # knob tagged into this row.
            sub.add_tokens(
                int(bucket.get("input_tokens", 0) or 0),
                int(bucket.get("output_tokens", 0) or 0),
                int(bucket.get("cache_creation_input_tokens", 0) or 0),
                int(bucket.get("cache_read_input_tokens", 0) or 0),
                model=knob_models.get(knob),
                knob=knob,
            )
        if provider == default_provider:
            sub.api_calls = usage.api_calls
            # Untagged remainder (a call site that never tagged a knob) —
            # attributed to the default provider so the sum across rows
            # still equals the run's true totals.
            sub.add_tokens(
                max(usage.input_tokens - tagged_totals["input_tokens"], 0),
                max(usage.output_tokens - tagged_totals["output_tokens"], 0),
                max(
                    usage.cache_creation_input_tokens
                    - tagged_totals["cache_creation_input_tokens"],
                    0,
                ),
                max(
                    usage.cache_read_input_tokens
                    - tagged_totals["cache_read_input_tokens"],
                    0,
                ),
            )
        wrote = _append_spend(
            sub,
            run_type=run_type,
            provider=provider,
            session_id=session_id,
            files_processed=files_processed if provider == default_provider else None,
            config=config,
            cache_dir=cache_dir,
            store=store,
            ledger_path=ledger_path,
        )
        wrote_any = wrote_any or wrote
    return wrote_any


# ---------------------------------------------------------------------------
# Reading + summarising (the `athenaeum spend` command + the ceilings)
# ---------------------------------------------------------------------------


def parse_since(spec: str, *, now: datetime | None = None) -> datetime:
    """Parse a ``--since`` value into a UTC lower-bound datetime.

    Accepts a relative window (``7d`` / ``24h`` / ``30m`` / ``2w``) or an
    absolute ISO-8601 date/datetime (``2026-07-01`` / ``2026-07-01T09:00``).
    A bare date is treated as UTC midnight. Raises :class:`ValueError` on an
    unparseable value.
    """
    now = (now if now is not None else _now_utc()).astimezone(timezone.utc)
    s = spec.strip().lower()
    units = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    if len(s) >= 2 and s[-1] in units and s[:-1].isdigit():
        return now - timedelta(**{units[s[-1]]: int(s[:-1])})
    # Absolute ISO date/datetime.
    iso = spec.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_undecodable_ledgers_warned: set[str] = set()


def _warn_undecodable_ledger_once(ledger_path: Path, reason: str) -> None:
    """Warn once per process per ledger path (the check reads it many times)."""
    key = str(ledger_path)
    if key in _undecodable_ledgers_warned:
        return
    _undecodable_ledgers_warned.add(key)
    log.warning(
        "spend ledger %s holds bytes that are not valid UTF-8 (%s); "
        "skipping the unreadable parts",
        ledger_path,
        reason,
    )


def read_ledger(
    ledger_path: Path,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Read ledger records, tolerating a torn/partial trailing line.

    With ``strict`` nothing is tolerated: a file that cannot be read, or a line
    (or, under a bound, a ``ts``) that cannot be parsed, raises. For a caller
    that must not mistake unread spend for no spend. An absent ledger is still
    ``[]``.

    Malformed lines (a crash mid-write, or hand-editing) are skipped, not
    fatal. Optional ``since`` / ``until`` bounds filter by ``ts`` (inclusive
    lower, exclusive upper); records with an unparseable ts are dropped when a
    bound is given.
    """
    records: list[dict[str, Any]] = []
    try:
        raw_text = local.ledger("spend_ledger", override=ledger_path).read_all()
    except (OSError, local.LocalRefusal):
        if strict:
            raise
        return []
    if "\ufffd" in raw_text:
        if strict:
            raise ValueError(f"spend ledger {ledger_path} holds undecodable bytes")
        # Same tolerance as a torn line: keep what decodes, drop what cannot
        # be read, warn once. A ledger problem must never crash the ceiling
        # check that reads it (issue athenaeum#3372: that check now runs on
        # every default install). The local face hands back text with each
        # undecodable byte replaced by U+FFFD, which is how it is told apart.
        _warn_undecodable_ledger_once(ledger_path, "invalid byte sequence")
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            if strict:
                raise
            continue  # torn trailing write or hand-edit; skip
        if not isinstance(record, dict):
            if strict:
                raise ValueError(f"spend ledger {ledger_path} holds a non-record line")
            continue
        if since is not None or until is not None:
            ts = _parse_ts(record.get("ts"))
            if ts is None:
                if strict:
                    raise ValueError(f"spend ledger {ledger_path} holds a record with no ts")
                continue
            if since is not None and ts < since:
                continue
            if until is not None and ts >= until:
                continue
        records.append(record)
    return records


def recorded_knob_spend_usd(
    knob: str,
    *,
    config: dict[str, Any] | None = None,
    since: datetime | None = None,
) -> float:
    """API dollars the ledger records for one model knob, never under-counted.

    Each API row's ``tokens_by_knob`` bucket is priced at the current rates. A
    row does not say which of its models served a knob, so the dearest one whose
    token counts could cover the bucket is used. Subscription rows cost nothing.

    Raises when the figure cannot be trusted: the ledger is off, unreadable or
    not writable (later spend would be lost), or a row cannot be priced.
    """
    from athenaeum.config import resolve_spend_ledger_enabled
    from athenaeum.models import cost_for_token_bucket, model_has_price

    if not resolve_spend_ledger_enabled(config):
        raise ValueError("the spend ledger is turned off")
    # The librarian appends at the environment/default path; ``spend.ledger_path``
    # may name another file, so both are read.
    written = resolve_ledger_path()
    total = 0.0
    for path in {written, resolve_ledger_path(config)}:
        for record in read_ledger(path, since=since, strict=True):
            bucket = (record.get("tokens_by_knob") or {}).get(knob)
            if bucket is None or resolve_billing_bucket(record) == "subscription":
                continue
            models = [
                model
                for model, used in (record.get("tokens_by_model") or {}).items()
                if used["input"] >= bucket["input"] and used["output"] >= bucket["output"]
            ]
            if not models or not all(model_has_price(m) for m in models):
                raise ValueError(f"the spend record of {record.get('ts')} cannot be priced")
            total += max(cost_for_token_bucket(m, bucket) for m in models)
    if not local.ledger("spend_ledger", override=written).ensure_writable():
        raise ValueError(f"spend ledger {written} is not writable")
    return total


def _blank_bucket() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "total_tokens": 0,
        # Cache-inclusive sibling of ``total_tokens`` (issue athenaeum#1137) —
        # ADDITIVE, never replaces it (AC2: total_tokens stays the hestia
        # cost-ledger.ts contract). input + output + cache_creation +
        # cache_read, matching TokenUsage.billable_tokens exactly so the
        # reported subscription figure agrees with the guarded one.
        "billable_tokens": 0,
        "api_calls": 0,
        "estimated_cost_usd": 0.0,
        "records": 0,
    }


def resolve_billing_bucket(record: dict[str, Any]) -> str:
    """Which cost path a ledger record belongs to: ``api`` / ``subscription`` / ``unknown``.

    ``billing_mode`` (v2, issue athenaeum#487) is authoritative when present and in
    the known vocabulary. For a pre-``billing_mode`` (pre-v2) row it is derived
    from ``provider``, which maps unambiguously (the api provider term -> api,
    the subscription CLI handle -> subscription).

    A row whose billing mode cannot be determined either way — no known
    ``billing_mode`` AND no recognized ``provider`` (a hand-edited or corrupt
    row) — resolves to ``"unknown"``, NEVER silently to ``api`` (issue
    athenaeum#694). Unknown must stay a DISTINCT state from zero so a consumer
    cannot mistake an undeterminable row for api spend, or for no activity.
    """
    billing_mode = record.get("billing_mode")
    if billing_mode == BILLING_MODE_API:
        return "api"
    if billing_mode == BILLING_MODE_SUBSCRIPTION:
        return "subscription"
    provider = record.get("provider")
    if provider == PROVIDER_CLAUDE_CLI:
        return "subscription"
    if provider == PROVIDER_ANTHROPIC:
        return "api"
    return "unknown"


def _record_billable_tokens(record: dict[str, Any]) -> int:
    """Cache-inclusive token count for one ledger ROW (issue athenaeum#1137).

    The record-dict sibling of :attr:`TokenUsage.billable_tokens` — same
    four-field sum, but reading a JSONL row's fields instead of a live
    accumulator's. :func:`build_record` has always written
    ``cache_creation_input_tokens`` / ``cache_read_input_tokens`` as their
    own top-level fields (no ledger migration needed); a pre-cache-tracking
    row simply lacks them and they default to 0, degrading gracefully to
    the row's ``input_tokens + output_tokens`` (== its ``total_tokens``).
    """
    return (
        int(record.get("input_tokens", 0) or 0)
        + int(record.get("output_tokens", 0) or 0)
        + int(record.get("cache_creation_input_tokens", 0) or 0)
        + int(record.get("cache_read_input_tokens", 0) or 0)
    )


def _accumulate(bucket: dict[str, Any], record: dict[str, Any]) -> None:
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "total_tokens",
        "api_calls",
    ):
        bucket[key] += int(record.get(key, 0) or 0)
    bucket["billable_tokens"] += _record_billable_tokens(record)
    bucket["estimated_cost_usd"] += float(record.get("estimated_cost_usd", 0.0) or 0.0)
    bucket["records"] += 1


def summarize(
    records: list[dict[str, Any]],
    *,
    by_model: bool = False,
    by_provider: bool = False,
    by_knob: bool = False,
    by_surface: bool = False,
) -> dict[str, Any]:
    """Summarise ledger records, keeping the two cost paths SEPARATE.

    Returns a dict with a ``subscription`` bucket (report its TOKENS) and an
    ``api`` bucket (report its DOLLARS) — never a blended total. ``by_model``
    adds per-model sub-buckets; ``by_provider`` adds a per-run-type breakdown
    within each path; ``by_knob`` (issue athenaeum#781) adds per-knob sub-buckets,
    mirroring ``by_model`` exactly (record-level attribution, same never-a-
    blended-total split within each knob). ``by_surface`` (issue athenaeum#1289)
    adds per-surface sub-buckets the same way, one level finer than knob for
    the six declared non-batched surfaces.
    """
    subscription = _blank_bucket()
    api = _blank_bucket()
    unknown = _blank_bucket()
    buckets = {"subscription": subscription, "api": api, "unknown": unknown}
    per_model: dict[str, dict[str, Any]] = {}
    per_run_type: dict[str, dict[str, Any]] = {}
    per_knob: dict[str, dict[str, Any]] = {}
    per_surface: dict[str, dict[str, Any]] = {}
    unpriceable = 0
    knob_unattributed = 0
    surface_unattributed = 0

    def _blank_slot() -> dict[str, Any]:
        return {
            "subscription": _blank_bucket(),
            "api": _blank_bucket(),
            "unknown": _blank_bucket(),
        }

    for record in records:
        path = resolve_billing_bucket(record)
        _accumulate(buckets[path], record)
        # A row with no per-model attribution (pre-v2, or a v2 run that tagged
        # no model) cannot be repriced at a new rate table (issue athenaeum#487).
        # Count it as unpriceable — it is NOT dropped
        # and stays in ``record_count`` and its billing bucket; the count just
        # tells a repricing consumer how many rows it must treat as opaque.
        if not record.get("tokens_by_model"):
            unpriceable += 1
        # Mirrors the unpriceable count above, one level down: a row with no
        # per-knob attribution (pre-v3, or a v3 run that tagged no knob)
        # cannot say WHERE its spend went — count it as knob-unattributed
        # (issue athenaeum#781). Never dropped; still in record_count and its
        # billing bucket.
        if not record.get("tokens_by_knob"):
            knob_unattributed += 1
        # Mirrors knob_unattributed one level finer: a PRE-v4 row has no
        # tokens_by_surface key at all (issue athenaeum#1289) — distinct from a
        # v4 row that simply has nothing but its own synthesized
        # "unattributed" entry (which IS present, so this stays False for
        # every v4+ row regardless of whether any of the six surfaces fired).
        if not record.get("tokens_by_surface"):
            surface_unattributed += 1
        if by_model:
            for model in record.get("models") or ["(untagged)"]:
                slot = per_model.setdefault(model, _blank_slot())
                _accumulate(slot[path], record)
        if by_provider:
            rt = str(record.get("run_type", "(unknown)"))
            slot = per_run_type.setdefault(rt, _blank_slot())
            _accumulate(slot[path], record)
        if by_knob:
            for knob in record.get("tokens_by_knob") or ["(unattributed)"]:
                slot = per_knob.setdefault(knob, _blank_slot())
                _accumulate(slot[path], record)
        if by_surface:
            for surface in record.get("tokens_by_surface") or ["(unattributed)"]:
                slot = per_surface.setdefault(surface, _blank_slot())
                _accumulate(slot[path], record)

    # The subscription path carries no real dollars — surface tokens only.
    subscription["estimated_cost_usd"] = 0.0
    summary: dict[str, Any] = {
        "record_count": len(records),
        # Count of rows with no per-model attribution — pre-v2 rows and any v2
        # run that tagged no model (issue athenaeum#487). Additive; the existing
        # ``subscription``/``api``/``record_count`` shape is unchanged so
        # the /good-morning section does not regress.
        "unpriceable_records": unpriceable,
        # Count of rows with no per-knob attribution — pre-v3 rows and any v3
        # run that tagged no knob (issue athenaeum#781). Additive, same treatment
        # as ``unpriceable_records`` one level down.
        "knob_unattributed_records": knob_unattributed,
        # Count of PRE-v4 rows with no tokens_by_surface key at all (issue
        # athenaeum#1289). Additive, same treatment one level finer than
        # knob_unattributed_records.
        "surface_unattributed_records": surface_unattributed,
        "subscription": subscription,
        "api": api,
        # Rows whose billing mode could not be determined (issue athenaeum#694):
        # a DISTINCT state from zero, always present (blank when none) so a
        # consumer sees an undeterminable row explicitly instead of it being
        # silently folded into ``api``. Its tokens/dollars stay isolated here and
        # are never summed into ``api`` or ``subscription``.
        "unknown": unknown,
    }
    if by_model:
        summary["by_model"] = per_model
    if by_provider:
        summary["by_run_type"] = per_run_type
    if by_knob:
        summary["by_knob"] = per_knob
    if by_surface:
        summary["by_surface"] = per_surface
    return summary


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


def format_summary(
    summary: dict[str, Any],
    *,
    since_label: str,
    by_model: bool = False,
    by_provider: bool = False,
    by_knob: bool = False,
    by_surface: bool = False,
) -> str:
    """Render a human report that never blends dollars into subscription rows."""
    sub = summary["subscription"]
    api = summary["api"]
    lines = [f"Athenaeum spend (since {since_label}):"]
    # Headline figure is the cache-inclusive ``billable_tokens`` (issue
    # athenaeum#1137), not ``total_tokens`` — this is what the subscription
    # ceilings actually gate on, so the report and the guard agree (AC5).
    lines.append(
        f"  Subscription  {_fmt_tokens(sub['billable_tokens'])} tokens"
        f"  ({sub['api_calls']} calls, {sub['records']} run(s))"
    )
    lines.append(
        f"  API           ${api['estimated_cost_usd']:.2f}"
        f"       ({api['api_calls']} calls, {api['records']} run(s))"
    )
    # Surface undeterminable rows only when present (issue athenaeum#694) — a
    # distinct state from zero, reported in TOKENS (its billing mode, and so its
    # unit, is by definition unknown), never blended into the API dollar figure.
    unknown = summary.get("unknown")
    if unknown and unknown["records"] > 0:
        lines.append(
            f"  Unknown       {_fmt_tokens(unknown['total_tokens'])} tokens"
            f"  ({unknown['api_calls']} calls, {unknown['records']} run(s)"
            f" — billing mode undeterminable)"
        )
    if by_provider and summary.get("by_run_type"):
        lines.append("  By run type:")
        for rt, slot in sorted(summary["by_run_type"].items()):
            s, a = slot["subscription"], slot["api"]
            lines.append(
                f"    {rt:<14} sub {_fmt_tokens(s['billable_tokens'])} tok"
                f"  / api ${a['estimated_cost_usd']:.2f}"
            )
    if by_model and summary.get("by_model"):
        lines.append("  By model:")
        for model, slot in sorted(summary["by_model"].items()):
            s, a = slot["subscription"], slot["api"]
            lines.append(
                f"    {model:<28} sub {_fmt_tokens(s['billable_tokens'])} tok"
                f"  / api ${a['estimated_cost_usd']:.2f}"
            )
    if by_knob and summary.get("by_knob"):
        # Mirrors the "By model:" rendering above (issue athenaeum#781) — the
        # subscription/api split stays intact within each knob, never blended.
        lines.append("  By knob:")
        for knob, slot in sorted(summary["by_knob"].items()):
            s, a = slot["subscription"], slot["api"]
            lines.append(
                f"    {knob:<28} sub {_fmt_tokens(s['billable_tokens'])} tok"
                f"  / api ${a['estimated_cost_usd']:.2f}"
            )
    if by_surface and summary.get("by_surface"):
        # Mirrors the "By knob:" rendering above (issue athenaeum#1289) — one
        # level finer, the six declared non-batched surfaces plus the
        # synthesized "unattributed" remainder (see tokens_by_surface).
        lines.append("  By surface:")
        for surface, slot in sorted(summary["by_surface"].items()):
            s, a = slot["subscription"], slot["api"]
            lines.append(
                f"    {surface:<28} sub {_fmt_tokens(s['billable_tokens'])} tok"
                f"  / api ${a['estimated_cost_usd']:.2f}"
            )
    return "\n".join(lines)


def format_budget_window(budget_window: dict[str, Any]) -> str | None:
    """Render :func:`budget_window_status` as one or two human report lines.

    Issue athenaeum#1135 (AC2/6): an ADDITIONAL line alongside
    :func:`format_summary`'s existing ``--since``-window totals — never a
    replacement for them (the ``--since`` default stays 7d; see that
    function's docstring for why narrowing it would lose information). Skips
    a path entirely when its ceiling is unconfigured (``configured=False``),
    mirroring :func:`spend_headroom_warning`'s "an unset ceiling never
    reports" contract. Returns ``None`` when NEITHER path is configured, so
    the caller can omit the section rather than print an empty header.
    """
    lines: list[str] = []
    api = budget_window["api"]
    if api["configured"]:
        lines.append(
            f"  Budget window (today, API)   ${api['consumed_usd']:.2f}"
            f" / ${api['cap_usd']:.2f}"
            f"  ({api['fraction_consumed'] * 100:.0f}%)"
        )
    sub = budget_window["subscription"]
    if sub["configured"]:
        lines.append(
            f"  Budget window (today, sub)   {_fmt_tokens(int(sub['consumed_tokens']))}"
            f" / {_fmt_tokens(int(sub['cap_tokens']))} tokens"
            f"  ({sub['fraction_consumed'] * 100:.0f}%)"
        )
    if not lines:
        return None
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Repricing (issue athenaeum#788) — recompute history at CURRENT rates, read-only
# ---------------------------------------------------------------------------


def _blank_reprice_bucket() -> dict[str, Any]:
    return {
        # Stored figures, summed over EVERY record in this billing bucket —
        # including the unpriceable ones, so the bucket's stored total still
        # reconciles against ``summarize``.
        "stored_usd": 0.0,
        "stored_notional_usd": 0.0,
        # Stored figures for the REPRICEABLE subset only. The like-for-like
        # base for the delta below — comparing a repriced subset against a
        # stored total that also covers unpriceable rows would report a
        # difference that is really just the rows repricing could not touch.
        "stored_usd_priceable": 0.0,
        "stored_notional_usd_priceable": 0.0,
        # Recomputed at the CURRENT active rate table, repriceable rows only.
        "repriced_usd": 0.0,
        "repriced_notional_usd": 0.0,
        # repriced - stored_*_priceable.
        "delta_usd": 0.0,
        "delta_notional_usd": 0.0,
        "records": 0,
        "repriced_records": 0,
        # Rows in this bucket carrying no per-model attribution, and the stored
        # dollars they account for. Reported, never dropped and never zeroed.
        "unpriceable_records": 0,
        "unpriceable_stored_usd": 0.0,
        "unpriceable_stored_notional_usd": 0.0,
    }


def reprice_record(record: dict[str, Any]) -> float | None:
    """Recompute one record's API-rate cost from ``tokens_by_model`` (athenaeum#788).

    Returns the recomputed dollar figure at the CURRENT active rate table
    (:func:`athenaeum.models.configure_model_rates` — so an operator's
    ``athenaeum.yaml`` ``pricing:`` section applies), or ``None`` when the row
    carries no per-model attribution and is therefore *unpriceable* — the same
    condition :func:`summarize` counts as ``unpriceable_records``. ``None`` is
    deliberately NOT ``0.0``: a pre-v2 row (or any run that tagged no model) has
    an unknown price, not a zero one, and a caller must be able to tell them
    apart (issue athenaeum#788's third acceptance criterion).

    This is a pure computation over the record dict — it never touches the
    ledger file. The ledger is append-only by design; repricing REPORTS a
    corrected figure, it does not rewrite history.

    The per-model arithmetic (cache multipliers, the Batch API 50% discount,
    longest-prefix rate match) is delegated to
    :func:`athenaeum.models.cost_for_token_bucket` — the same code path that
    priced the row when it was written, so a reprice can never drift from the
    writer's formula. That import is function-level to keep this module's
    MODULE-scope runtime dependency set at :mod:`athenaeum.config` alone (see
    the module docstring's layering note); :mod:`athenaeum.models` imports
    nothing from athenaeum, so there is no cycle to create.
    """
    from athenaeum.models import cost_for_token_bucket

    by_model = record.get("tokens_by_model")
    if not isinstance(by_model, dict) or not by_model:
        return None
    total = 0.0
    for model, bucket in by_model.items():
        if not isinstance(bucket, dict):
            continue
        total += cost_for_token_bucket(model, bucket)
    return total


def reprice(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Reprice ledger records at the CURRENT rates, keeping the paths SEPARATE.

    Mirrors :func:`summarize`'s contract exactly, one dimension over: a
    ``subscription`` / ``api`` / ``unknown`` split that is NEVER blended (issue
    athenaeum#487, athenaeum#694), reporting for each bucket the stored figure, the
    recomputed figure, and the delta between them.

    The UNIT differs per path, as everywhere else in this module:

    * **api** — real dollars. ``stored_usd`` is what the row recorded;
      ``repriced_usd`` is the same tokens at today's table.
    * **subscription** — real dollars are ``0.0`` on this path by construction
      and STAY ``0.0`` after repricing (a subscription row never becomes real
      money). The figure repricing actually corrects here is the counterfactual
      ``notional_usd`` (issue athenaeum#487), so the subscription bucket's signal is
      ``*_notional_usd``. Both are carried on every bucket for a uniform shape,
      but they are never summed with each other.
    * **unknown** — an undeterminable row (issue athenaeum#694) is repriced within its
      own bucket and never folded into ``api``.

    Rows with no ``tokens_by_model`` are counted as ``unpriceable_records``,
    per bucket and at the top level, and their STORED dollars are reported as
    ``unpriceable_stored_usd``. They are never dropped from ``record_count``,
    never contribute to ``repriced_usd``, and never silently price at zero.
    The delta is computed against ``stored_usd_priceable`` — the stored value of
    exactly the rows that were repriced — so it is a like-for-like comparison.

    Read-only: like :func:`reprice_record`, this only reads the records handed
    to it. Nothing in the reprice path opens the ledger for writing.
    """
    buckets = {
        "subscription": _blank_reprice_bucket(),
        "api": _blank_reprice_bucket(),
        "unknown": _blank_reprice_bucket(),
    }
    unpriceable = 0

    for record in records:
        bucket = buckets[resolve_billing_bucket(record)]
        is_subscription = bucket is buckets["subscription"]
        stored_usd = float(record.get("estimated_cost_usd", 0.0) or 0.0)
        stored_notional = float(record.get("notional_usd", 0.0) or 0.0)
        bucket["records"] += 1
        bucket["stored_usd"] += stored_usd
        bucket["stored_notional_usd"] += stored_notional

        recomputed = reprice_record(record)
        if recomputed is None:
            unpriceable += 1
            bucket["unpriceable_records"] += 1
            bucket["unpriceable_stored_usd"] += stored_usd
            bucket["unpriceable_stored_notional_usd"] += stored_notional
            continue

        bucket["repriced_records"] += 1
        bucket["stored_usd_priceable"] += stored_usd
        bucket["stored_notional_usd_priceable"] += stored_notional
        # The subscription path is not billed, so its recomputed REAL dollars
        # stay 0.0 exactly as ``build_record`` writes them — repricing must
        # never turn subscription notional into money owed. Its recomputed
        # figure lands on ``notional`` alone.
        bucket["repriced_usd"] += 0.0 if is_subscription else recomputed
        bucket["repriced_notional_usd"] += recomputed

    for bucket in buckets.values():
        bucket["delta_usd"] = bucket["repriced_usd"] - bucket["stored_usd_priceable"]
        bucket["delta_notional_usd"] = (
            bucket["repriced_notional_usd"] - bucket["stored_notional_usd_priceable"]
        )

    return {
        "record_count": len(records),
        "unpriceable_records": unpriceable,
        "repriced_records": sum(b["repriced_records"] for b in buckets.values()),
        **buckets,
    }


def format_reprice(reprice_summary: dict[str, Any], *, since_label: str) -> str:
    """Render a repricing report: stored vs recomputed vs delta, never blended."""
    sub = reprice_summary["subscription"]
    api = reprice_summary["api"]
    unknown = reprice_summary["unknown"]
    lines = [
        f"Athenaeum spend reprice (since {since_label}) "
        f"— recomputed at CURRENT rates; ledger NOT modified:"
    ]
    lines.append(
        f"  API           stored ${api['stored_usd_priceable']:.4f}"
        f"  ->  repriced ${api['repriced_usd']:.4f}"
        f"  (delta {api['delta_usd']:+.4f}, {api['repriced_records']} row(s))"
    )
    # Subscription real dollars are $0 stored and $0 repriced by construction —
    # report the NOTIONAL, which is the figure repricing actually corrects here.
    lines.append(
        f"  Subscription  notional ${sub['stored_notional_usd_priceable']:.4f}"
        f"  ->  ${sub['repriced_notional_usd']:.4f}"
        f"  (delta {sub['delta_notional_usd']:+.4f}, {sub['repriced_records']} row(s))"
    )
    if unknown["records"] > 0:
        lines.append(
            f"  Unknown       notional ${unknown['stored_notional_usd_priceable']:.4f}"
            f"  ->  ${unknown['repriced_notional_usd']:.4f}"
            f"  (delta {unknown['delta_notional_usd']:+.4f},"
            f" {unknown['repriced_records']} row(s)"
            f" — billing mode undeterminable)"
        )
    tail = (
        f"  Repriced {reprice_summary['repriced_records']} of "
        f"{reprice_summary['record_count']} row(s); "
        f"{reprice_summary['unpriceable_records']} unpriceable "
        f"(no per-model attribution — reported, not dropped, not zeroed)"
    )
    # Name the stored dollars repricing could NOT touch, not just the row
    # count: a reader who sees only a count has no way to tell whether the
    # opaque rows are a rounding error or most of the bill, and "not zeroed"
    # should be legible in the human report, not only in --json.
    stranded = sum(
        b["unpriceable_stored_usd"]
        for b in (sub, api, unknown)
    )
    if reprice_summary["unpriceable_records"]:
        tail += f", holding ${stranded:.4f} of stored API cost"
    lines.append(tail + ".")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Spend ceiling (issue athenaeum#378, part 4) — halt the pass on breach
# ---------------------------------------------------------------------------


def _start_of_accounting_day(
    now: datetime, config: dict[str, Any] | None = None
) -> datetime:
    """Midnight of the CONFIGURED accounting day containing *now* (issue athenaeum#1136).

    Renamed from ``_start_of_utc_day`` — that name stopped being accurate the
    moment the day boundary became configurable. Resolves the accounting
    timezone via :func:`athenaeum.config.resolve_spend_accounting_timezone`
    (default: the operator's own system-local timezone, NOT UTC — see that
    function's docstring for the starvation bug this fixes), converts *now*
    into it, truncates to that zone's midnight, and converts the result BACK
    to UTC — :func:`read_ledger`'s ``since=`` bound compares against each
    record's ``ts``, which the ledger always stores in UTC (see
    :func:`build_record`), so the boundary itself must be UTC even though it
    was computed in local wall-clock time.
    """
    from athenaeum.config import resolve_spend_accounting_timezone

    tz = resolve_spend_accounting_timezone(config)
    local_now = now.astimezone(tz)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc)


def spend_today(
    ledger_path: Path,
    *,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, float]:
    """Subscription tokens and API dollars recorded SO FAR in the current
    ACCOUNTING day (issue athenaeum#1136 — see
    :func:`athenaeum.config.resolve_spend_accounting_timezone`; the window
    is UTC-midnight-aligned only when that resolves to UTC, no longer
    unconditionally).

    Reads the ledger (tolerating torn lines). Used by the per-day ceiling to
    account for spend already committed by earlier runs today. *config* is
    passed through to the accounting-timezone resolver — omitted, it falls
    back to the system-local default exactly like every other caller here
    that doesn't have a config in scope.
    """
    now = now if now is not None else _now_utc()
    records = read_ledger(ledger_path, since=_start_of_accounting_day(now, config))
    tokens = 0
    usd = 0.0
    for record in records:
        if record.get("provider") == PROVIDER_CLAUDE_CLI:
            # Cache-inclusive basis (issue athenaeum#1137), not
            # ``total_tokens`` — the per-day ceiling this feeds
            # (``ceiling_tripped``) compares the current run's
            # ``usage.billable_tokens`` against this same prior-spend
            # figure, so both sides of the comparison must use the same
            # basis or the sum undercounts real consumption.
            tokens += _record_billable_tokens(record)
        else:
            usd += float(record.get("estimated_cost_usd", 0.0) or 0.0)
    return {"subscription_tokens": float(tokens), "api_usd": usd}


# ---------------------------------------------------------------------------
# Spend headroom (issue athenaeum#926) — warn BEFORE a ceiling trips
# ---------------------------------------------------------------------------


def _headroom_slot(cap_usd: float | None, consumed_usd: float) -> dict[str, Any]:
    """Build one headroom slot (per-run or per-day).

    ``configured=False`` (cap unset) reports ``remaining_usd`` and
    ``fraction_consumed`` as ``None`` — a DISTINCT value from ``0``, so an
    unset ceiling can never be mistaken for one sitting at 0% (or, worse,
    read as fully exhausted by a caller that treats a missing fraction as 1.0
    or a missing remaining as 0.0). ``consumed_usd`` is always a real number
    (it is simply "what this run/day has spent"), regardless of whether a cap
    is configured to compare it against.
    """
    if cap_usd is None:
        return {
            "configured": False,
            "cap_usd": None,
            "consumed_usd": consumed_usd,
            "remaining_usd": None,
            "fraction_consumed": None,
        }
    return {
        "configured": True,
        "cap_usd": cap_usd,
        "consumed_usd": consumed_usd,
        # Not clamped at 0 — a negative remaining figure is the amount OVER
        # the cap, which the warning/trip messages want to name.
        "remaining_usd": cap_usd - consumed_usd,
        "fraction_consumed": consumed_usd / cap_usd,
    }


def _token_headroom_slot(
    cap_tokens: float | None, consumed_tokens: float
) -> dict[str, Any]:
    """Token-denominated sibling of :func:`_headroom_slot`, for the subscription path.

    Same ``configured``/``None``-vs-``0`` contract as :func:`_headroom_slot` —
    kept as a separate function (rather than a unit parameter on the dollar
    one) so neither report shape has to guess which unit a caller meant.
    """
    if cap_tokens is None:
        return {
            "configured": False,
            "cap_tokens": None,
            "consumed_tokens": consumed_tokens,
            "remaining_tokens": None,
            "fraction_consumed": None,
        }
    return {
        "configured": True,
        "cap_tokens": cap_tokens,
        "consumed_tokens": consumed_tokens,
        "remaining_tokens": cap_tokens - consumed_tokens,
        "fraction_consumed": consumed_tokens / cap_tokens,
    }


def budget_window_status(
    config: dict[str, Any] | None,
    *,
    ledger_path: Path | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Today's spend against the configured per-day ceilings (issue athenaeum#1135 AC2/6).

    The ``athenaeum spend`` report's ``--since`` window (default 7d) answers
    "how much has this cost over time" — a DIFFERENT question from "is
    today's spend approaching the ceiling that would stop a run RIGHT NOW".
    Before this issue there was no single figure that put the two together:
    an operator reading the 7-day report had no way to tell whether the
    day-scoped budget ``athenaeum run`` actually enforces (via
    :func:`ceiling_tripped`) was anywhere close to tripping. This reads the
    SAME day-scoped window :func:`spend_today` (and therefore
    :func:`ceiling_tripped`) uses, reported against BOTH per-day ceilings —
    API dollars and subscription tokens — independently, mirroring this
    module's never-blended-total philosophy (never combined into one
    number). A pure read (no ledger write); never raises on its own — same
    contract as :func:`spend_headroom`, which this is a day-scoped-report
    sibling of (that one is per-run-usage-aware and warns pre-trip during a
    run; this one is a standalone report a human or ``librarian-run-degraded``
    marker line can consult at any time).
    """
    from athenaeum.config import (
        resolve_spend_max_tokens_per_day,
        resolve_spend_max_usd_per_day,
    )

    target = ledger_path or resolve_ledger_path(config, cache_dir=cache_dir)
    today = spend_today(target, config=config, now=now)
    usd_cap = resolve_spend_max_usd_per_day(config)
    token_cap = resolve_spend_max_tokens_per_day(config)
    return {
        "api": _headroom_slot(usd_cap, today["api_usd"]),
        "subscription": _token_headroom_slot(
            token_cap, today["subscription_tokens"]
        ),
    }


def spend_headroom(
    usage: "TokenUsage",
    *,
    config: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Report remaining headroom against the metered API dollar ceilings (athenaeum#926).

    ``ceiling_tripped`` answers "did a ceiling breach?" and, below the
    threshold, reports nothing at all — the gap this closes (see the issue's
    "The gap, precisely" section, which quotes exactly the two dollar checks
    this mirrors: ``usage.estimated_cost_usd >= run_cap_usd`` and
    ``prior + usage >= day_cap_usd``). This function reports the SAME two
    figures — remaining dollars and fraction consumed — for BOTH the per-run
    and per-day API dollar caps, independently of whether either one has
    tripped, so a run at 74% and a run at 1% stop reading identically.

    Returns ``{"per_run": <slot>, "per_day": <slot>}``, each slot built by
    :func:`_headroom_slot`. Scoped to the metered ``anthropic``/API dollar
    ceilings (:func:`athenaeum.config.resolve_spend_max_usd_per_run` /
    :func:`resolve_spend_max_usd_per_day`) — the pair the issue's motivation
    and gap sections are entirely about; the subscription TOKEN ceilings
    already have no such gap (:func:`ceiling_tripped`'s token branch is
    unconditional in the sense that this issue does not extend to it, and
    ``usage.estimated_cost_usd`` is ``0.0`` by construction on a
    subscription-covered run, so a subscription run's dollar headroom simply
    reads as ~0% consumed rather than something misleading).

    A pure computation over its inputs plus one ledger READ (never a write) —
    mirrors :func:`ceiling_tripped`'s own use of :func:`spend_today` for the
    per-day figure, so "prior spend today" is computed identically in both
    places.
    """
    from athenaeum.config import resolve_spend_max_usd_per_day, resolve_spend_max_usd_per_run

    run_cap_usd = resolve_spend_max_usd_per_run(config)
    day_cap_usd = resolve_spend_max_usd_per_day(config)

    consumed_run = usage.estimated_cost_usd
    target = ledger_path or resolve_ledger_path(config, cache_dir=cache_dir)
    prior_today = spend_today(target, config=config, now=now)["api_usd"]
    consumed_day = prior_today + consumed_run

    return {
        "per_run": _headroom_slot(run_cap_usd, consumed_run),
        "per_day": _headroom_slot(day_cap_usd, consumed_day),
    }


def spend_headroom_warning(
    usage: "TokenUsage",
    *,
    config: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
) -> str | None:
    """Human-readable warning when a run ends close to an API dollar cap (athenaeum#926).

    "Close" means at or above
    :func:`athenaeum.config.resolve_spend_warning_threshold_pct` (default 75%)
    of fraction consumed, computed via :func:`spend_headroom`. Checked for
    BOTH caps independently and named separately in the message — a per-run
    warning and a per-day warning call for different operator actions (the
    former means slow down THIS run's prompting, the latter means the day's
    budget is running out regardless of any one run), so folding them into a
    single undifferentiated message would lose the actionable distinction.

    Fires regardless of whether the ceiling actually trips: at or past 100%
    this still returns a message (the trip itself, and the decision to stop,
    stay :func:`ceiling_tripped`'s job — this is only the human-visible
    signal that headroom is running out, which today has no signal at all
    below the trip line).

    Returns ``None`` when neither cap is configured (an unset ceiling never
    warns — see :func:`_headroom_slot`) or both configured caps are below the
    threshold.
    """
    from athenaeum.config import resolve_spend_warning_threshold_pct

    threshold_fraction = resolve_spend_warning_threshold_pct(config) / 100.0
    headroom = spend_headroom(
        usage, config=config, ledger_path=ledger_path, cache_dir=cache_dir, now=now
    )

    parts: list[str] = []
    for cap_key, label in (("per_run", "per-run"), ("per_day", "per-day")):
        slot = headroom[cap_key]
        if not slot["configured"]:
            continue
        fraction = slot["fraction_consumed"]
        if fraction is None or fraction < threshold_fraction:
            continue
        parts.append(
            f"{label} API dollar cap at {fraction * 100:.0f}% "
            f"(${slot['consumed_usd']:.2f}/${slot['cap_usd']:.2f} spent, "
            f"${slot['remaining_usd']:.2f} remaining)"
        )

    if not parts:
        return None
    return "spend headroom warning: " + "; ".join(parts)


def ceiling_tripped(
    usage: "TokenUsage",
    *,
    provider: str,
    config: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
    cache_dir: Path | None = None,
    store: StorageFacade | None = None,
    now: datetime | None = None,
) -> str | None:
    """Return a human reason when a configured spend ceiling is breached, else None.

    The path determines the UNIT: the ``claude-cli`` subscription path is
    bounded in TOKENS (per-run and per-day), the metered ``anthropic`` API path
    in DOLLARS (per-run and per-day). The per-day figures add spend already
    committed earlier today (from the ledger) to the current run's accrual.
    The subscription TOKEN figure is ``usage.billable_tokens`` (issue
    athenaeum#1137) — input + output + cache-creation + cache-read — NOT
    ``usage.total_tokens``, which excludes cache and undercounted a real
    recorded run by ~56x; see :attr:`athenaeum.models.TokenUsage.billable_tokens`.
    A FIFTH, subscription-only ceiling (issue athenaeum#785) derives a second
    per-day token figure from a declared weekly limit and a percentage of it
    (``weekly_token_limit / 7 * max_pct_per_day / 100``); it is independent of
    the absolute per-day token ceiling above and never touches the API branch.
    Returns ``None`` when no ceiling is in force or none is breached. The API
    dollar limits ship defaults (issue athenaeum#3372: 10 per run, 20 per day
    while the spend ledger is on); the subscription token ceilings are opt-in.

    Issue athenaeum#926: on the metered API path, this is also the SAME path a
    headroom warning is surfaced on — every caller that checks for a trip
    (``librarian.py``, ``merge.py``, ``batch.py``) already funnels through
    here, so a warning logged from inside this function reaches all of them
    for free, using the exact log stream a trip's own ``log.error`` already
    goes to. The warning check runs BEFORE the trip checks below and does not
    gate on their outcome, so a run at or past the ceiling both trips AND
    still logs the warning (never a trip with no warning).

    Issue athenaeum#1147: when *store* is supplied, OUTSTANDING batch
    reservations — cost committed server-side by an earlier submit and not yet
    settled by a collect — count toward BOTH the per-run and the per-day
    dollar figures. Without this the check is structurally blind to in-flight
    spend: ``add_batch_tokens`` fires at collect, so a submitting run's
    ``usage`` never sees the cost of the batch it just submitted, and that
    cost is already committed and cannot be halted. Only the metered API
    branch reads them, because batch mode is Anthropic-endpoint-only (the
    ``claude-cli`` combination is refused at startup), so no reservation can
    exist on the subscription path. *store* omitted (every
    pre-athenaeum#1147 caller, and every non-batch call site) resolves
    byte-identically to before.
    """
    from athenaeum.config import (
        resolve_spend_max_pct_per_day,
        resolve_spend_max_tokens_per_day,
        resolve_spend_max_tokens_per_run,
        resolve_spend_weekly_token_limit,
        spend_usd_per_day_limit,
        spend_usd_per_run_limit,
    )

    is_subscription = ledger_provider(provider) == PROVIDER_CLAUDE_CLI

    if is_subscription:
        # Cache-inclusive basis (issue athenaeum#1137): ``usage.billable_tokens``,
        # not ``usage.total_tokens``. The subscription path's real
        # consumption lands overwhelmingly in prompt-cache traffic
        # (cache_creation_input_tokens / cache_read_input_tokens), which
        # ``total_tokens`` excludes by design (it is the hestia
        # cost-ledger.ts contract — see ``tokens_by_model``'s docstring). A
        # ceiling gated on ``total_tokens`` alone measured ~56x too small
        # against a real recorded run and was effectively disarmed.
        run_cap = resolve_spend_max_tokens_per_run(config)
        if run_cap is not None and usage.billable_tokens >= run_cap:
            return (
                f"per-run subscription token ceiling reached "
                f"({usage.billable_tokens:,}/{run_cap:,} tokens)"
            )
        day_cap = resolve_spend_max_tokens_per_day(config)
        if day_cap is not None:
            target = ledger_path or resolve_ledger_path(config, cache_dir=cache_dir)
            prior = spend_today(target, config=config, now=now)["subscription_tokens"]
            day_total = prior + usage.billable_tokens
            if day_total >= day_cap:
                return (
                    f"per-day subscription token ceiling reached "
                    f"({int(day_total):,}/{day_cap:,} tokens today)"
                )
        # Weekly-token-limit + max-percent-per-day (issue athenaeum#785): a SECOND,
        # independent way to bound the subscription per-day figure, derived
        # rather than absolute. Both knobs are opt-in — either unset
        # means this ceiling does nothing, so setting only one of the two
        # leaves behavior unchanged (there is no denominator/no percentage to
        # apply). Deliberately token-denominated and subscription-only: it
        # never reaches the API branch below, so it cannot affect a metered
        # run — subscription notional and API real dollars are two metrics the
        # ledger never blends (athenaeum#487). Day boundary matches every
        # other per-day ceiling: the configured ACCOUNTING day (issue
        # athenaeum#1136) via ``_start_of_accounting_day`` (``spend_today``),
        # not a rolling 7-day window (deferred; see the athenaeum#785 design
        # notes).
        weekly_limit = resolve_spend_weekly_token_limit(config)
        max_pct = resolve_spend_max_pct_per_day(config)
        if weekly_limit is not None and max_pct is not None:
            effective_day_cap = weekly_limit / 7 * (max_pct / 100)
            target = ledger_path or resolve_ledger_path(config, cache_dir=cache_dir)
            prior = spend_today(target, config=config, now=now)["subscription_tokens"]
            day_total = prior + usage.billable_tokens
            if day_total >= effective_day_cap:
                return (
                    f"per-day subscription percent-of-weekly ceiling reached "
                    f"({int(day_total):,}/{effective_day_cap:,.0f} tokens today, "
                    f"{max_pct:g}% of weekly limit {weekly_limit:,} tokens)"
                )
        return None

    # Metered API path — dollars.
    #
    # Issue athenaeum#926: check headroom BEFORE the trip checks below, and log
    # unconditionally on the outcome — never gated on whether a trip follows —
    # so a run that ends past the ceiling still gets the warning, not only the
    # trip. Best-effort: a warning must never break the run it measures, same
    # contract as the rest of this module's ledger I/O.
    try:
        _warning = spend_headroom_warning(
            usage, config=config, ledger_path=ledger_path, cache_dir=cache_dir, now=now
        )
        if _warning is not None:
            log.warning("%s", _warning)
    except Exception as exc:  # noqa: BLE001 — a warning must never break the run
        log.debug("spend headroom warning check failed (%s): %s", type(exc).__name__, exc)

    # Issue athenaeum#1147: committed-but-unbilled batch spend. Best-effort —
    # a ledger that cannot be read must not break the ceiling check it informs,
    # and reading it as 0.0 leaves behaviour exactly as it was before this
    # ledger existed.
    outstanding_usd = 0.0
    if store is not None:
        try:
            outstanding_usd = outstanding_reservation_usd(
                store, cache_dir=cache_dir
            )
        except Exception as exc:  # noqa: BLE001 — never break the run it measures
            log.debug(
                "outstanding batch reservations unreadable (%s): %s",
                type(exc).__name__,
                exc,
            )
    _in_flight = (
        f", incl. ${outstanding_usd:.2f} committed in flight)"
        if outstanding_usd
        else ")"
    )

    run_limit = spend_usd_per_run_limit(config)
    day_limit = spend_usd_per_day_limit(config)
    notice_default_spend_limits(run_limit, day_limit)
    run_cap_usd = run_limit.value
    if run_cap_usd is not None:
        run_total = usage.estimated_cost_usd + outstanding_usd
        if run_total >= run_cap_usd:
            return (
                f"per-run API dollar ceiling reached "
                f"(${run_total:.2f}/${run_cap_usd:.2f}"
                + _in_flight
                + _default_limit_hint(
                    run_limit, "max_usd_per_run", "ATHENAEUM_SPEND_MAX_USD_PER_RUN"
                )
            )
    day_cap_usd = day_limit.value
    if day_cap_usd is not None:
        target = ledger_path or resolve_ledger_path(config, cache_dir=cache_dir)
        prior = spend_today(target, config=config, now=now)["api_usd"]
        day_total = prior + usage.estimated_cost_usd + outstanding_usd
        if day_total >= day_cap_usd:
            return (
                f"per-day API dollar ceiling reached "
                f"(${day_total:.2f}/${day_cap_usd:.2f} today"
                + _in_flight
                + _default_limit_hint(
                    day_limit, "max_usd_per_day", "ATHENAEUM_SPEND_MAX_USD_PER_DAY"
                )
            )
    return None


def per_day_limit_reached(
    *,
    provider: str,
    config: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
    cache_dir: Path | None = None,
    store: StorageFacade | None = None,
    now: datetime | None = None,
) -> str | None:
    """Return a reason when today's spend ALREADY meets a per-day limit, else None.

    The per-day half of :func:`ceiling_tripped` evaluated with no spend of this
    run's own, and silent: it logs nothing, because ``athenaeum ingest
    --if-triggered`` asks it on every scheduled tick, before taking the run
    lock, and a tick that cannot do any work must not warn each time
    (athenaeum#3406). Nothing a run does can lower the figure before the
    accounting day rolls, so a ``reason`` means no run started now can compile
    a file. Same inputs, same limits and the same comparison as the per-day
    branches of :func:`ceiling_tripped`, so the two agree on when a limit has
    been reached; ``tests/test_3406_triggered_ingest_spend_limit.py`` holds
    them to it.
    """
    from athenaeum.config import (
        resolve_spend_max_pct_per_day,
        resolve_spend_max_tokens_per_day,
        resolve_spend_weekly_token_limit,
        spend_usd_per_day_limit,
    )

    target = ledger_path or resolve_ledger_path(config, cache_dir=cache_dir)
    if ledger_provider(provider) == PROVIDER_CLAUDE_CLI:
        day_cap = resolve_spend_max_tokens_per_day(config)
        weekly_limit = resolve_spend_weekly_token_limit(config)
        max_pct = resolve_spend_max_pct_per_day(config)
        if day_cap is None and (weekly_limit is None or max_pct is None):
            return None
        prior = spend_today(target, config=config, now=now)["subscription_tokens"]
        if day_cap is not None and prior >= day_cap:
            return (
                f"per-day subscription token ceiling reached "
                f"({int(prior):,}/{day_cap:,} tokens today)"
            )
        if weekly_limit is not None and max_pct is not None:
            effective_day_cap = weekly_limit / 7 * (max_pct / 100)
            if prior >= effective_day_cap:
                return (
                    f"per-day subscription percent-of-weekly ceiling reached "
                    f"({int(prior):,}/{effective_day_cap:,.0f} tokens today, "
                    f"{max_pct:g}% of weekly limit {weekly_limit:,} tokens)"
                )
        return None

    day_limit = spend_usd_per_day_limit(config)
    day_cap_usd = day_limit.value
    if day_cap_usd is None:
        return None
    outstanding_usd = 0.0
    if store is not None:
        try:
            outstanding_usd = outstanding_reservation_usd(
                store, cache_dir=cache_dir
            )
        except Exception as exc:  # noqa: BLE001 — never break the caller it informs
            log.debug(
                "outstanding batch reservations unreadable (%s): %s",
                type(exc).__name__,
                exc,
            )
    day_total = spend_today(target, config=config, now=now)["api_usd"] + outstanding_usd
    if day_total < day_cap_usd:
        return None
    return (
        f"per-day API dollar ceiling reached "
        f"(${day_total:.2f}/${day_cap_usd:.2f} today)"
        + _default_limit_hint(
            day_limit, "max_usd_per_day", "ATHENAEUM_SPEND_MAX_USD_PER_DAY"
        )
    )


def _default_limit_hint(limit: SpendLimit, key: str, env_var: str) -> str:
    """Suffix for a dollar-limit trip message (issue athenaeum#3372).

    EVERY trip names what to change, and the text follows where the limit in
    force came from, so the advice always works: an environment-sourced limit
    names the variable and says the yaml key is overridden while it is set; a
    config-sourced one names the key first; a true default (key absent) says
    so. A per-run limit that is the drain's own per-window budget says that
    instead of naming a config key.
    """
    off = (
        "set it to null (the word none or null in the environment variable) "
        "for no limit"
    )
    held = run_overrides.active()
    if (
        limit.source == SPEND_SOURCE_RUN
        and env_var == _PER_RUN_ENV
        and held is not None
        and held.spend_drain_budget
    ):
        return (
            "; this limit is the drain's own budget for this window (the "
            "`athenaeum drain --max-usd` figure minus what earlier windows "
            "spent), not a config key. Raise --max-usd to give the drain more"
        )
    if limit.source == SPEND_SOURCE_RUN:
        return (
            "; this limit was passed to this run by its caller, so it "
            f"overrides `spend.{key}` in athenaeum.yaml and {env_var}"
        )
    if limit.source == SPEND_SOURCE_ENV:
        return (
            f"; this limit comes from {env_var}, which overrides "
            f"`spend.{key}` in athenaeum.yaml while it is set. Raise it by "
            f"changing {env_var}, or set that variable to none or null for no limit"
        )
    if limit.is_default:
        return (
            f"; this is the default limit, not one you set. Raise it with "
            f"`spend.{key}` in athenaeum.yaml (or {env_var}, which overrides "
            f"the key), or {off}"
        )
    return (
        f"; raise it with `spend.{key}` in athenaeum.yaml (or {env_var}, which "
        f"overrides the key), or {off}"
    )


_PER_RUN_ENV = "ATHENAEUM_SPEND_MAX_USD_PER_RUN"


_default_notice_emitted = False


def default_spend_limit_notice(
    run_limit: SpendLimit, day_limit: SpendLimit
) -> str | None:
    """One line naming the default dollar limits in force, or None (athenaeum#3372).

    Also says so when the per-day default was skipped because the spend ledger
    is off, since that is a limit the operator might expect.
    """
    parts: list[str] = []
    if run_limit.is_default and run_limit.value is not None:
        parts.append(f"${run_limit.value:.2f} per run (spend.max_usd_per_run)")
    if day_limit.is_default and day_limit.value is not None:
        parts.append(f"${day_limit.value:.2f} per day (spend.max_usd_per_day)")
    skipped = day_limit.source == SPEND_SOURCE_SKIPPED
    if not parts and not skipped:
        return None
    line = ""
    if parts:
        line = (
            "Default spending limits apply: "
            + " and ".join(parts)
            + ". Set the key in athenaeum.yaml to change it, or to null for no "
            "limit (in the environment, ATHENAEUM_SPEND_MAX_USD_PER_RUN or "
            "ATHENAEUM_SPEND_MAX_USD_PER_DAY set to the word none or null)."
        )
    if skipped:
        line += (
            f"{' ' if line else ''}The per-day default of "
            f"${DEFAULT_SPEND_MAX_USD_PER_DAY:.2f} was skipped because the spend "
            "ledger is off (spend.ledger_enabled). A per-day value you set is "
            "still enforced, against whatever the ledger can report."
        )
    return line


def notice_default_spend_limits(
    run_limit: SpendLimit, day_limit: SpendLimit
) -> bool:
    """Log the default-limit notice the first time a default applies in this process.

    Returns True when it logged. Once per process so a run that checks the
    ceiling thousands of times prints it once.
    """
    global _default_notice_emitted
    if _default_notice_emitted:
        return False
    line = default_spend_limit_notice(run_limit, day_limit)
    if line is None:
        return False
    _default_notice_emitted = True
    log.warning("%s", line)
    return True


# ---------------------------------------------------------------------------
# Issue athenaeum#1147 — batch spend reservation and settlement.
#
# ``TokenUsage.add_batch_tokens`` fires at COLLECT, inside ``execute_batch``'s
# results loop. Under the athenaeum#1138 submit/collect split the submitting
# run's ``usage`` therefore never sees the cost of the batch it just
# submitted -- and that cost is already committed server-side and cannot be
# halted. ``ceiling_tripped`` is structurally blind to it.
#
# Three moments, which must not be collapsed:
#
#   at submit  -- cost is committed and unstoppable. Write a ``reserved``
#                 record: batch id, knob, estimated tokens, estimated USD,
#                 and the submit run's accounting day.
#   at collect -- ``add_batch_tokens`` books the actual. Write a ``settled``
#                 record superseding the reservation, with the collect run's
#                 accounting day and the estimate-vs-actual delta.
#   at check   -- outstanding reservations count against the allowance, so a
#                 run cannot submit new work while a large in-flight
#                 commitment is unbilled.
#
# WHY THE CARRY IS REAL (athenaeum#1147 AC8, and the reason this issue was
# blocked on athenaeum#1136). That issue had a choice: exempt the nightly from the
# per-day ceiling entirely, in which case most of the cross-day carry problem
# evaporates and this ledger shrinks to bookkeeping -- or align the accounting
# window to the operator's LOCAL day. It landed the SECOND
# (``spend.accounting_timezone``, defaulting to the system's local timezone;
# see ``athenaeum.config.resolve_spend_accounting_timezone``). The per-day
# ceiling therefore still applies to every run, and a batch submitted on
# accounting day N can settle on day N+1. So a reservation MUST keep counting
# against the day it was reserved on until it settles: otherwise a submit
# whose collect lands the next day escapes day N's ceiling entirely, which is
# the exact blindness this ledger exists to close.
#
# This also prevents a specific self-inflicted oscillation: without it,
# collect charges land wholly on the collect run's day, can exhaust that day's
# ceiling, prevent that run from submitting new work, empty the pipeline, and
# leave the next run with nothing to collect.
# ---------------------------------------------------------------------------

#: On-disk record version for the reservation/settlement ledger. Bumped only
#: for a shape change an older reader could misread.
RESERVATION_LEDGER_VERSION = 1

#: Ledger filename, mirroring :data:`LEDGER_FILENAME`'s convention.
RESERVATION_LEDGER_FILENAME = "batch_reservations.jsonl"

#: Days the Batch API retains a batch's results. A batch older than this cannot
#: be collected (issue athenaeum#1146 AC3).
BATCH_RETENTION_DAYS: float = 29.0

#: The two states a reservation record can carry. A ``settled`` record
#: SUPERSEDES the ``reserved`` one for the same batch id; both are kept,
#: because the estimate-vs-actual delta is the whole point of keeping a
#: reservation ledger rather than a running total.
RESERVATION_STATE_RESERVED = "reserved"
RESERVATION_STATE_SETTLED = "settled"


def reservation_ledger_path(
    store: StorageFacade | None = None,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Always ``<cache_dir>/batch_reservations.jsonl`` — never ``wiki_root``.

    **Docstring rewrite, issue athenaeum#2469 — supersedes the "legacy
    cache-dir fallback" ruling below.** Before this issue, this function
    mirrored the PRE-athenaeum#1601 ``durable_ledger_path``: it preferred
    *wiki_root* and fell back to *cache_dir* only when a populated legacy
    file already lived there, via :func:`_has_migrated_content` (never bare
    ``exists()``, the defect issue athenaeum#1512 fixed for every such
    resolver). ``durable_ledger_path`` has since moved on — athenaeum#1601
    made it always resolve to the cache dir — and this issue brings the
    reservation ledger to the same place, using the same ``wiki_root``/
    ``cache_dir`` artifact pair as athenaeum#980's telemetry-stays-outside-
    the-corpus rule: :meth:`athenaeum.storage.filestore.FilesystemStore.snapshot` is
    ``git add -A`` over *wiki_root*, so a populated reservation ledger left
    there is committed into corpus history on every librarian snapshot.

    Unlike athenaeum#1601's ledgers, which simply abandon a leftover
    *wiki_root* file in place, this resolver performs a real one-time
    migration on every call via :func:`_migrate_legacy_ledger`: a populated
    legacy file is merged into the cache-dir file (every record preserved,
    none duplicated, concurrency-safe under two racing processes) and then
    removed from *wiki_root*. ``_has_migrated_content`` is what gates that
    migration's "is there anything left to move" check.
    """
    new_path = (
        Path(cache_dir if cache_dir is not None else default_cache_dir())
        / RESERVATION_LEDGER_FILENAME
    )
    if store is None:
        raise TypeError("reservation_ledger_path needs the store holding the legacy ledger")
    legacy_file = store.directory("wiki") / RESERVATION_LEDGER_FILENAME
    _migrate_legacy_ledger(legacy_file, new_path)
    return new_path


def _append_reservation_record(
    store: StorageFacade | None,
    record: dict[str, Any],
    *,
    cache_dir: Path | None = None,
) -> bool:
    try:
        path = reservation_ledger_path(store, cache_dir=cache_dir)
    except TypeError as exc:
        # No store: fail open like the append below.
        log.warning(
            "could not resolve the batch-reservation ledger for %s (%s: %s) — the "
            "ceiling check will be blind to this commitment (issue athenaeum#1147)",
            record.get("batch_id"),
            type(exc).__name__,
            exc,
        )
        return False
    try:
        local.ledger("batch_reservations", cache_dir=path.parent).append_line(
            json.dumps(record, sort_keys=True) + "\n"
        )
    except (OSError, local.LocalRefusal) as exc:
        log.warning(
            "could not append a batch-spend %s record for %s (%s: %s) — the "
            "ceiling check will be blind to this commitment (issue athenaeum#1147)",
            record.get("state"),
            record.get("batch_id"),
            type(exc).__name__,
            exc,
        )
        return False
    return True


def record_reservation(
    store: StorageFacade | None = None,
    *,
    batch_id: str,
    knob: str,
    est_input_tokens: int,
    est_output_tokens: int,
    est_usd: float,
    model: str | None = None,
    requests: int = 0,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
    orphan: dict[str, Any] | None = None,
) -> bool:
    """Record a batch's committed-but-unbilled cost at SUBMIT time (AC2).

    *est_usd* must already be priced at the 50%-discounted batch rate (AC5) —
    pricing a batch reservation at the synchronous rate trips the ceiling
    roughly 2x too early and defeats the entire purpose of the epic. The
    caller prices it through :class:`athenaeum.models.TokenUsage` so there is
    exactly one pricing site, never a second hardcoded one here.

    ``day`` is the ACCOUNTING day (athenaeum#1136's configured timezone), not the
    UTC calendar day, so a reservation is compared against the same window the
    per-day ceiling is enforced over.
    """
    if not batch_id:
        return False
    stamp = now or datetime.now(timezone.utc)
    record: dict[str, Any] = {
            "v": RESERVATION_LEDGER_VERSION,
            "state": RESERVATION_STATE_RESERVED,
            "ts": stamp.astimezone(timezone.utc).isoformat(),
            "day": _accounting_day_key(stamp, config=config),
            "batch_id": batch_id,
            "knob": knob,
            "model": model,
            "requests": int(requests),
            "est_input_tokens": int(est_input_tokens),
            "est_output_tokens": int(est_output_tokens),
            "est_usd": round(float(est_usd), 6),
    }
    if orphan is not None:
        # athenaeum#4188: the handle could not be written, so this record is
        # what a later run finds the batch and its files by.
        record["orphan"] = orphan
    return _append_reservation_record(store, record, cache_dir=cache_dir)


def record_settlement(
    store: StorageFacade | None = None,
    *,
    batch_id: str,
    knob: str,
    actual_input_tokens: int,
    actual_output_tokens: int,
    actual_usd: float,
    est_usd: float | None = None,
    reason: str = "collected",
    actual_source: str = "measured",
    booking: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Supersede *batch_id*'s reservation with its actual cost (AC3, AC6).

    *actual_source* records HOW the actual was arrived at, because the two
    cases are not equally trustworthy and conflating them would hide the
    difference:

    - ``"measured"`` — the results were read and ``add_batch_tokens`` booked
      them. The figure is real.
    - ``"expired"`` — every request came back ``expired``. The API documents
      an expired request as NOT billed, so the actual is genuinely **zero**.
    - ``"estimate"`` — the handle was retired uncollected (athenaeum#1146:
      past retention, unretrievable, or with no applicable context), so the
      real figure is unknowable. The batch DID run and was billed, so
      settling at the estimate is the honest close; settling at zero would
      under-report real spend, and leaving it open would leak a permanent
      phantom charge against every future ceiling check.

    Whatever the source, the reservation is ALWAYS closed. A reservation that
    never settles is the failure mode this function exists to prevent.
    """
    if not batch_id:
        return False
    stamp = now or datetime.now(timezone.utc)
    record: dict[str, Any] = {
        "v": RESERVATION_LEDGER_VERSION,
        "state": RESERVATION_STATE_SETTLED,
        "ts": stamp.astimezone(timezone.utc).isoformat(),
        "day": _accounting_day_key(stamp, config=config),
        "batch_id": batch_id,
        "knob": knob,
        "reason": reason,
        "actual_source": actual_source,
        "actual_input_tokens": int(actual_input_tokens),
        "actual_output_tokens": int(actual_output_tokens),
        "actual_usd": round(float(actual_usd), 6),
    }
    if est_usd is not None:
        record["est_usd"] = round(float(est_usd), 6)
        record["delta_usd"] = round(float(actual_usd) - float(est_usd), 6)
    if booking is not None:
        # athenaeum#4188: enough to write the spend-ledger row if the run
        # that collected the batch stops before writing it.
        record["booking"] = booking
    return _append_reservation_record(store, record, cache_dir=cache_dir)


def _accounting_day_key(
    stamp: datetime, *, config: dict[str, Any] | None = None
) -> str:
    """``YYYY-MM-DD`` in the configured ACCOUNTING timezone (athenaeum#1136)."""
    from athenaeum.config import resolve_spend_accounting_timezone

    tz = resolve_spend_accounting_timezone(config)
    return stamp.astimezone(tz).date().isoformat()


def read_reservation_ledger(
    store: StorageFacade | None = None,
    *,
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Read the reservation ledger, tolerating a torn trailing line (AC1).

    Mirrors :func:`read_ledger`: a partially-written final record (the process
    died mid-append) is skipped rather than raised on — the rest of the ledger
    is still good data, and a ceiling check must never be broken by one torn
    line.
    """
    try:
        path = reservation_ledger_path(store, cache_dir=cache_dir)
    except TypeError as exc:
        log.warning("batch-reservation ledger unresolvable (%s) — reading empty", exc)
        return []
    try:
        text = local.ledger("batch_reservations", cache_dir=path.parent).read_all()
    except (OSError, local.LocalRefusal) as exc:
        log.warning("batch-reservation ledger unreadable (%s) — reading empty", exc)
        return []
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("v") == RESERVATION_LEDGER_VERSION:
            out.append(record)
    return out


def outstanding_reservations(
    store: StorageFacade | None = None,
    *,
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Reservations with no settlement yet, newest reservation per batch id.

    A ``settled`` record supersedes the ``reserved`` one for the same batch id.
    Both stay on the ledger — the estimate-vs-actual delta is the point of
    keeping a ledger rather than a running total — so "outstanding" is derived
    at read time rather than by mutating history.
    """
    reserved: dict[str, dict[str, Any]] = {}
    settled: set[str] = set()
    for record in read_reservation_ledger(store, cache_dir=cache_dir):
        batch_id = record.get("batch_id")
        if not isinstance(batch_id, str) or not batch_id:
            continue
        if record.get("state") == RESERVATION_STATE_RESERVED:
            reserved[batch_id] = record
        elif record.get("state") == RESERVATION_STATE_SETTLED:
            settled.add(batch_id)
    return [r for batch_id, r in sorted(reserved.items()) if batch_id not in settled]


def _past_retention(record: dict[str, Any]) -> bool:
    """Whether *record*'s batch is too old to collect; an unreadable stamp is not."""
    try:
        stamp = datetime.fromisoformat(str(record.get("ts")))
        age = datetime.now(timezone.utc) - stamp
    except (TypeError, ValueError):
        return False
    return age.total_seconds() > BATCH_RETENTION_DAYS * 86400


def counted_reservations(
    store: StorageFacade | None = None,
    *,
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Outstanding reservations that still count as committed, in-flight spend.

    A reservation past the batch retention window counts against no ceiling
    (athenaeum#4188): nothing can collect it, so it must not block a run. The
    next run closes it and says so.
    """
    return [
        record
        for record in outstanding_reservations(store, cache_dir=cache_dir)
        if not _past_retention(record)
    ]


def outstanding_reservation_usd(
    store: StorageFacade | None = None,
    *,
    cache_dir: Path | None = None,
) -> float:
    """Total committed-but-unbilled dollars across counted reservations."""
    total = 0.0
    for record in counted_reservations(store, cache_dir=cache_dir):
        try:
            total += float(record.get("est_usd") or 0.0)
        except (TypeError, ValueError):
            continue
    return total


# ---------------------------------------------------------------------------
# Ceiling backtest (issue athenaeum#1407) — replay candidate ceilings, read-only
# ---------------------------------------------------------------------------

#: The ceiling-shaped keys under ``spend:`` in config/CLI-candidate terms
#: (issue athenaeum#1407's plan point 1: reuse the existing config key names,
#: so a candidate this backtest names can be pasted straight into config once
#: chosen). ``weekly_token_limit`` / ``max_pct_per_day`` are a PAIR — see
#: :func:`ceiling_tripped` — and are only ever tested TOGETHER, never alone.
_CEILING_CONFIG_KEYS: tuple[str, ...] = (
    "max_tokens_per_run",
    "max_tokens_per_day",
    "max_usd_per_run",
    "max_usd_per_day",
    "weekly_token_limit",
    "max_pct_per_day",
)

#: The compound name the weekly-limit + max-pct-per-day pair reports under —
#: neither of its two config keys alone identifies it.
_WEEKLY_PCT_KNOB = "weekly_token_limit+max_pct_per_day"


class _ReplayUsage:
    """Duck-typed stand-in for :class:`athenaeum.models.TokenUsage`, built from
    one ledger RECORD instead of a live accumulator.

    :func:`ceiling_tripped` reads exactly two attributes off its ``usage``
    argument in the (non-batch, no *store*) path this backtest replays:
    ``billable_tokens`` (subscription branch) and ``estimated_cost_usd`` (API
    branch). Constructing a full :class:`~athenaeum.models.TokenUsage` from a
    persisted row would require re-deriving internal per-model rate state this
    module has no business reconstructing; exposing only what the predicate
    actually reads keeps the replay honest about what it does and does not
    reproduce.
    """

    __slots__ = ("billable_tokens", "estimated_cost_usd")

    def __init__(self, record: dict[str, Any]) -> None:
        self.billable_tokens = _record_billable_tokens(record)
        self.estimated_cost_usd = float(record.get("estimated_cost_usd", 0.0) or 0.0)


def _percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile of *values* (0 <= pct <= 100). Assumes non-empty.

    Issue athenaeum#1990: delegates to :func:`athenaeum.metrics.percentile` —
    the implementation moved there (an L3 service module with no dependents
    of its own) so :mod:`athenaeum.decision_budget` can reuse the exact same
    nearest-rank percentile/rounding without forking a second implementation
    with different rounding. This wrapper keeps every existing call site in
    this module unchanged.
    """
    from athenaeum.metrics import percentile

    return percentile(values, pct)


def _metric_distribution(values: list[float]) -> dict[str, Any] | None:
    if not values:
        return None
    return {
        "count": len(values),
        "max": max(values),
        "p95": _percentile(values, 95),
        "median": _percentile(values, 50),
    }


def _knob_configs(
    candidates: dict[str, Any], base_config: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """Build one isolated single-knob config per supplied candidate.

    Each candidate is tested in isolation against the OTHER candidates (a
    knob's trip rate answers "what would THIS value alone have done", not
    "what would the whole armed set have done together") — carrying forward
    only non-ceiling ``spend:`` config (e.g. ``accounting_timezone``, issue
    athenaeum#1136) from *base_config* so the day-bucketing AC is honoured
    faithfully. ``weekly_token_limit`` and ``max_pct_per_day`` are only
    included together, under :data:`_WEEKLY_PCT_KNOB`, mirroring
    :func:`ceiling_tripped`'s own opt-in-together contract for that pair.
    """
    base_config = base_config or {}
    base_spend = {
        k: v
        for k, v in (base_config.get("spend") or {}).items()
        if k not in _CEILING_CONFIG_KEYS
    }
    base_rest = {k: v for k, v in base_config.items() if k != "spend"}

    def _cfg(spend_overrides: dict[str, Any]) -> dict[str, Any]:
        spend_cfg = dict(base_spend)
        spend_cfg.update(spend_overrides)
        # A replay tests ONE knob in isolation: an explicit null keeps the
        # shipped default of the other dollar limit (athenaeum#3372) out of it.
        for _usd_key in ("max_usd_per_run", "max_usd_per_day"):
            spend_cfg.setdefault(_usd_key, None)
        return {**base_rest, "spend": spend_cfg}

    configs: dict[str, dict[str, Any]] = {}
    for key in (
        "max_tokens_per_run",
        "max_tokens_per_day",
        "max_usd_per_run",
        "max_usd_per_day",
    ):
        value = candidates.get(key)
        if value is not None:
            configs[key] = _cfg({key: value})

    weekly = candidates.get("weekly_token_limit")
    pct = candidates.get("max_pct_per_day")
    if weekly is not None and pct is not None:
        configs[_WEEKLY_PCT_KNOB] = _cfg(
            {"weekly_token_limit": weekly, "max_pct_per_day": pct}
        )

    return configs


def ceiling_backtest(
    records: list[dict[str, Any]],
    candidates: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Replay candidate spend ceilings against a historical ledger (issue athenaeum#1407).

    For each supplied candidate, replays :func:`ceiling_tripped` — the SAME
    production predicate ``librarian.py``/``batch.py`` gate a live run on —
    against *records* IN TIMESTAMP ORDER, feeding it a ledger that, at the
    moment run *i* is checked, contains only runs ``0..i-1`` (never run *i*
    itself, never a later run) — exactly the view the predicate has when it
    actually gates a run, before that run's own record is appended. This is
    what makes the per-day trip determination agree with production day-
    bucketing (:func:`_start_of_accounting_day` via :func:`spend_today`)
    rather than a reimplementation of it (AC2/AC3).

    A run is evaluated against a candidate ceiling only via the SAME
    subscription-vs-API branch :func:`ceiling_tripped` itself takes (keyed
    off each record's ``provider``) — a token candidate never "trips" against
    an API-priced run and vice versa, matching production exactly.

    Read-only throughout (AC5): the replay ledger is a private temp file this
    function creates and discards; *records*' own source ledger is never
    opened for writing, and no config file is touched.

    Returns a "no data" result (AC6), distinguishable from a real zero-trip
    result, when *records* is empty or contains no parseable timestamps, or
    when *candidates* names no ceiling. Otherwise returns
    ``{"no_data": False, "runs_evaluated": N, "days_evaluated": M, "knobs": {...}}``,
    one entry per requested knob name (the config key, or
    :data:`_WEEKLY_PCT_KNOB` for the paired knob) carrying
    ``runs_evaluated``/``runs_tripped``/``run_trip_rate``,
    ``days_evaluated``/``days_tripped``/``day_trip_rate``, and ``metric`` (the
    observed max/p95/median of the value that knob bounds — ``None`` when no
    replayed run had a value on that knob's billing path).
    """
    dated: list[tuple[datetime, dict[str, Any]]] = []
    for record in records:
        ts = _parse_ts(record.get("ts"))
        if ts is not None:
            dated.append((ts, record))
    dated.sort(key=lambda pair: pair[0])

    knob_configs = _knob_configs(candidates, config)

    if not dated or not knob_configs:
        return {
            "no_data": True,
            "runs_evaluated": len(dated),
            "days_evaluated": 0,
            "knobs": {},
        }

    def _day_key(ts: datetime) -> str:
        return _start_of_accounting_day(ts, config).date().isoformat()

    all_days = {_day_key(ts) for ts, _ in dated}

    state: dict[str, dict[str, Any]] = {
        name: {
            "runs_tripped": 0,
            "days_tripped": set(),
            "run_values": [],  # per-run metric values (run-scoped knobs)
        }
        for name in knob_configs
    }
    day_sub_tokens: dict[str, float] = {}
    day_api_usd: dict[str, float] = {}

    with local.temp(prefix="athenaeum-ceiling-backtest-") as scratch:
        replay_path = scratch.path / "replay.jsonl"
        replay = local.ledger("spend_ledger", override=replay_path)

        for ts, record in dated:
            usage = _ReplayUsage(record)
            provider = str(record.get("provider") or "")
            day_key = _day_key(ts)
            is_subscription = ledger_provider(provider) == PROVIDER_CLAUDE_CLI

            for name, knob_cfg in knob_configs.items():
                # _ReplayUsage is a deliberate duck-typed stand-in for
                # TokenUsage (see its docstring) — ceiling_tripped only reads
                # the two attributes it exposes, so the structural mismatch
                # mypy would otherwise flag here is intentional.
                reason = ceiling_tripped(
                    usage,  # type: ignore[arg-type]
                    provider=provider,
                    config=knob_cfg,
                    ledger_path=replay_path,
                    now=ts,
                )
                if reason is not None:
                    state[name]["runs_tripped"] += 1
                    state[name]["days_tripped"].add(day_key)
                # Per-run metric: only the runs on the knob's OWN billing path
                # inform its distribution — a token knob's distribution is
                # never diluted by dollar-priced runs and vice versa.
                is_token_knob = name in (
                    "max_tokens_per_run",
                    "max_tokens_per_day",
                    _WEEKLY_PCT_KNOB,
                )
                if is_token_knob and is_subscription:
                    state[name]["run_values"].append(float(usage.billable_tokens))
                elif not is_token_knob and not is_subscription:
                    state[name]["run_values"].append(float(usage.estimated_cost_usd))

            if is_subscription:
                day_sub_tokens[day_key] = day_sub_tokens.get(day_key, 0.0) + usage.billable_tokens
            else:
                day_api_usd[day_key] = day_api_usd.get(day_key, 0.0) + usage.estimated_cost_usd

            replay.append_line(json.dumps(record) + "\n")

    knobs: dict[str, Any] = {}
    day_scoped = {
        "max_tokens_per_day": day_sub_tokens,
        "max_usd_per_day": day_api_usd,
        _WEEKLY_PCT_KNOB: day_sub_tokens,
    }
    for name, res in state.items():
        runs_tripped = res["runs_tripped"]
        days_tripped = len(res["days_tripped"])
        scope = "day" if name in day_scoped else "run"
        metric_values = (
            list(day_scoped[name].values()) if scope == "day" else res["run_values"]
        )
        knobs[name] = {
            "scope": scope,
            "runs_evaluated": len(dated),
            "runs_tripped": runs_tripped,
            "run_trip_rate": runs_tripped / len(dated),
            "days_evaluated": len(all_days),
            "days_tripped": days_tripped,
            "day_trip_rate": days_tripped / len(all_days) if all_days else 0.0,
            "metric": _metric_distribution(metric_values),
        }

    return {
        "no_data": False,
        "runs_evaluated": len(dated),
        "days_evaluated": len(all_days),
        "knobs": knobs,
    }


def format_ceiling_backtest(report: dict[str, Any]) -> str:
    """Render a human-readable ceiling-backtest report."""
    if report.get("no_data"):
        if report.get("runs_evaluated", 0) == 0:
            return "Ceiling backtest: no ledger data in the requested window."
        return "Ceiling backtest: no candidate ceiling supplied (nothing to replay)."

    lines = [
        f"Ceiling backtest — replayed {report['runs_evaluated']} run(s) over "
        f"{report['days_evaluated']} accounting day(s), read-only (ceiling_tripped "
        f"unchanged, nothing armed):"
    ]
    for name, knob in sorted(report["knobs"].items()):
        lines.append(
            f"  {name} ({knob['scope']}-scoped): "
            f"{knob['runs_tripped']}/{knob['runs_evaluated']} runs tripped "
            f"({knob['run_trip_rate'] * 100:.1f}%), "
            f"{knob['days_tripped']}/{knob['days_evaluated']} days tripped "
            f"({knob['day_trip_rate'] * 100:.1f}%)"
        )
        metric = knob["metric"]
        if metric is not None:
            lines.append(
                f"    observed {knob['scope']} value — "
                f"max {metric['max']:,.0f}, p95 {metric['p95']:,.0f}, "
                f"median {metric['median']:,.0f} ({metric['count']} sample(s))"
            )
        else:
            lines.append(
                "    no runs on this knob's billing path in the replayed window"
            )
    return "\n".join(lines)
