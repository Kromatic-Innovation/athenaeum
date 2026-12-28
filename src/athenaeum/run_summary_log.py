# SPDX-License-Identifier: Apache-2.0
"""``librarian-run-summary`` reader/writer (issues athenaeum#713, athenaeum#1102).

:mod:`athenaeum.librarian` emits one greppable ``librarian-run-summary
total_secs=... | entity secs=... calls=... files=... | ...`` line per run
(:func:`athenaeum.librarian._render_run_summary`, issue athenaeum#464) — but
only to whatever log sink the deployment wraps the run in (e.g. the nightly
cron's log file); prose in a log message, not itself persisted to a durable,
queryable ledger the way the spend ledger is. There is therefore no in-repo,
in-process source for **wall-clock-per-file** (issue athenaeum#713) or for a
**per-phase, per-run record a later run can aggregate over** without parsing
that prose (issue athenaeum#1102 AC1/AC2 — athenaeum#608's per-contract LLM
schema-mismatch rate needs exactly this: the ``resolution`` contract's 7
observations are a symptom of the entity phase's wall-clock overrun, and nothing
before athenaeum#1102 recorded that overrun anywhere durable).

Two halves, both read-only of the run they instrument (neither ever affects
phase logic, ordering, or exit code):

* **Parser** (athenaeum#713, unchanged): :func:`parse_run_summary_line` /
  :func:`parse_run_summary_text` / :func:`parse_run_summary_log` read
  ``librarian-run-summary`` lines from a log file the operator points them at
  (the SAME log the ``reasoning-tier-measurements.md`` precedent grepped by
  hand, issue athenaeum#784) into :class:`RunSummaryRecord`. Pure text parsing —
  never opens the log file itself except via the explicit ``_log`` suffix
  helper; callers pass in text (or a path) they already have.
* **Durable ledger** (athenaeum#1102, new): :func:`write_run_summary_record` appends
  ONE JSONL record per run to a durable, machine-readable ledger under the
  athenaeum cache dir — mirroring :mod:`athenaeum.spend`'s
  ``local.ledger`` + :func:`athenaeum.config_core.resolve_cache_dir`
  convention exactly (see :func:`default_run_summary_ledger_path`'s docstring
  for why the CACHE dir, not ``wiki_root`` — the same reasoning
  :mod:`athenaeum.zero_yield` documents for its own state file).
  :func:`read_run_summary_ledger` reads it back, tolerating a torn trailing
  line exactly like :func:`athenaeum.spend.read_ledger`. This is the form
  AC2 asks for — a record, not a log line an operator has to have piped
  somewhere durable themselves.

Layering: L2 utility/leaf. Imports :mod:`athenaeum.config_core` (L2) and
:mod:`athenaeum.storage.filestore` (L0/L1) for the ledger half — the same two modules
:mod:`athenaeum.spend` imports, for the same reason. Imports NOTHING from
:mod:`athenaeum.librarian` (issue athenaeum#1102: ``RUN_SUMMARY_PREFIX`` moved HERE,
which is now the format's canonical owner, and ``librarian.py`` imports it
back — the reverse of the pre-athenaeum#1102 direction). That is deliberate:
``RunContext.emit_run_summary`` (in ``librarian.py``) calls
:func:`write_run_summary_record` at the end of every run, so a
``run_summary_log -> librarian`` edge would close a 2-node import cycle the
day that call landed (see ``tests/test_import_graph_acyclic.py``, which walks
top-level AND function-local imports and fails on ANY multi-node SCC).
Keeping this module a true leaf — ``librarian.py`` depends on it, never the
other way — is what lets ``emit_run_summary`` import it directly.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from athenaeum.clock import now_iso
from athenaeum.config_core import resolve_cache_dir
from athenaeum.storage import local

log = logging.getLogger(__name__)

#: Stable prefix for the one-line, key=value, machine-greppable run summary
#: (issue athenaeum#464). Canonical HERE (moved from ``librarian.py`` in issue
#: athenaeum#1102 so this module can stay a leaf — see the module docstring's
#: layering note); ``librarian.py`` imports this name rather than defining
#: its own copy, so a rename is still a one-line fix, just from the other
#: direction.
RUN_SUMMARY_PREFIX = "librarian-run-summary"

#: Matches ``key=value`` tokens where value has no whitespace — the shape
#: every field in a ``librarian-run-summary`` line uses (``total_secs=12.3``,
#: ``calls=6``, ``schema_fragments=a:b,c:d``, ...).
_KV_RE = re.compile(r"(\w+)=(\S+)")


@dataclass
class RunSummaryRecord:
    """One parsed ``librarian-run-summary`` line."""

    total_secs: float
    head_fields: dict[str, str] = field(default_factory=dict)
    #: ``{phase_name: {"secs": float, **other_fields_as_str}}``.
    phases: dict[str, dict[str, str]] = field(default_factory=dict)

    def phase_float(self, phase: str, key: str) -> float | None:
        """Best-effort float read of ``phases[phase][key]``; ``None`` if absent/unparseable."""
        raw = self.phases.get(phase, {}).get(key)
        if raw is None:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    def phase_int(self, phase: str, key: str) -> int | None:
        raw = self.phases.get(phase, {}).get(key)
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            return None


def parse_run_summary_line(line: str) -> RunSummaryRecord | None:
    """Parse one ``librarian-run-summary ...`` line. ``None`` if it doesn't match.

    Format (see :func:`athenaeum.librarian._render_run_summary`)::

        librarian-run-summary total_secs=12.3 schema_fragments=... | \
            entity secs=4.2 calls=6 created=2 updated=1 escalated=0 files=3 | \
            auto-memory secs=7.8 ... | retire secs=0.1
    """
    line = line.strip()
    idx = line.find(RUN_SUMMARY_PREFIX)
    if idx < 0:
        return None
    body = line[idx + len(RUN_SUMMARY_PREFIX) :].strip()
    segments = [seg.strip() for seg in body.split("|")]
    if not segments:
        return None

    head = segments[0]
    head_fields = dict(_KV_RE.findall(head))
    total_secs_raw = head_fields.pop("total_secs", None)
    if total_secs_raw is None:
        return None
    try:
        total_secs = float(total_secs_raw)
    except ValueError:
        return None

    phases: dict[str, dict[str, str]] = {}
    for seg in segments[1:]:
        if not seg:
            continue
        parts = seg.split(None, 1)
        phase_name = parts[0]
        rest = parts[1] if len(parts) > 1 else ""
        phases[phase_name] = dict(_KV_RE.findall(rest))

    return RunSummaryRecord(
        total_secs=total_secs, head_fields=head_fields, phases=phases
    )


def parse_run_summary_text(text: str) -> list[RunSummaryRecord]:
    """Parse every ``librarian-run-summary`` line found in *text* (a whole log)."""
    records: list[RunSummaryRecord] = []
    for line in text.splitlines():
        rec = parse_run_summary_line(line)
        if rec is not None:
            records.append(rec)
    return records


def parse_run_summary_log(path: Path) -> list[RunSummaryRecord]:
    """Read-only: parse every run-summary line in the log file at *path*.

    Returns an empty list if the file does not exist or cannot be read —
    a missing/unreadable log is "no history to report", never an error this
    read-only instrument raises.
    """
    try:
        raw = local.export(path).read()
    except (OSError, local.LocalRefusal):
        return []
    return parse_run_summary_text(raw.decode("utf-8", errors="replace"))


def entity_phase_wall_clock_per_file(
    records: list[RunSummaryRecord],
) -> tuple[float, int] | None:
    """Observed entity-phase seconds-per-file, summed across *records*.

    Returns ``(seconds_per_file, total_files)`` over every run-summary record
    whose ``entity`` phase segment carries both ``secs=`` and ``files=`` with
    ``files > 0``; ``None`` when no record has usable entity-phase data (the
    honest "no history" state, mirroring
    :func:`athenaeum.drain_advisor.observed_tokens_per_file`'s ``None``
    contract for the sibling calls/tokens-per-file instrument).
    """
    total_secs = 0.0
    total_files = 0
    for rec in records:
        secs = rec.phase_float("entity", "secs")
        files = rec.phase_int("entity", "files")
        if secs is None or files is None or files <= 0:
            continue
        total_secs += secs
        total_files += files
    if total_files <= 0:
        return None
    return (total_secs / total_files, total_files)


# ---------------------------------------------------------------------------
# Durable ledger (issue athenaeum#1102 AC1/AC2)
# ---------------------------------------------------------------------------

#: Ledger schema version — bump additively if the record shape changes.
#: v2 (issue athenaeum#1184) adds the optional ``economics`` and ``alerts`` keys;
#: both are additive and a v1 reader that ignores unknown keys is unaffected.
#: v3 (issue athenaeum#1283) adds the optional ``refusal`` key — see
#: :func:`build_run_summary_ledger_record`'s docstring for its shape and
#: omission rule, and :func:`refusal_in_record` for why the version bump
#: itself matters here (not merely additive bookkeeping): a record written
#: under v1/v2 predates the athenaeum#1135 refusal verdict even existing on
#: ``RunContext``, so its ABSENT ``refusal`` key means "this record cannot
#: speak to whether that run was a refusal" — that is true of EVERY v1/v2
#: record, unconditionally, regardless of the key's presence in a v3+
#: record. A v3+ record's own ABSENT ``refusal`` key carries a DIFFERENT,
#: narrower meaning: the verdict was never evaluated for that particular
#: run (e.g. a wall-clock deadline trip in a pre-entity phase, handled by
#: ``RunContext.stop_on_deadline``, which emits a summary and returns
#: before ``_run_finalize_phase`` -- where the verdict is computed -- ever
#: runs) -- also "cannot speak", just for a run-shape reason rather than a
#: schema-age one. Only a v3+ record whose ``refusal`` key IS present
#: speaks to the verdict at all, via that dict's own ``tripped`` field --
#: see :func:`refusal_in_record`, the one place all three cases are read.
#: v4 (issue athenaeum#2536) adds the optional ``page_recompile`` key --
#: the oversized-page backlog counts (see
#: :func:`build_page_recompile_entry`). Purely additive and omitted when
#: the caller has nothing to report, so a v3 reader that ignores unknown
#: keys is unaffected; the bump exists for the same reason the v3 one did,
#: so a reader can tell "this record predates the field" from "this run had
#: nothing to say about it".
RUN_SUMMARY_LEDGER_VERSION = 4

#: The ONE field a ``page_recompile`` ledger entry must carry (issue
#: athenaeum#2536 AC6 -- "at least ``backlog``"). An entry without it is
#: not written at all: a backlog entry that cannot say how big the backlog
#: is carries no information.
PAGE_RECOMPILE_REQUIRED_FIELD = "backlog"

#: The COUNT fields carried from a status ``page_recompile`` block into the
#: durable ledger entry, in output order. Deliberately counts only -- the
#: status block's ``pages`` / ``blocked_pages`` NAME lists are dropped
#: here, matching ``athenaeum recompile candidates``'s own counts-only
#: posture (athenaeum#2534 AC8): a nightly ledger that accumulates one row
#: per run has no business growing a durable, per-run copy of every
#: oversized page's filename.
PAGE_RECOMPILE_LEDGER_FIELDS = (
    "backlog",
    "flagged",
    "over_ceiling",
    "blocked",
    "blocked_by_reason",
    "threshold_chars",
    "ceiling_chars",
)


def build_page_recompile_entry(
    block: "Mapping[str, Any] | None",
) -> dict[str, Any] | None:
    """Project a status page-recompile block down to the ledger entry
    (issue athenaeum#2536 AC6), or ``None`` when there is nothing to write.

    Takes a plain mapping rather than
    :class:`athenaeum.page_recompile.CandidateScan`: this module is an L2
    leaf (see the module docstring's layering note) and must not import the
    L4 scan to stay one. The caller --
    :meth:`athenaeum.librarian.RunContext.emit_run_summary`, from the block
    :func:`athenaeum.status.build_page_recompile_backlog` already built for
    the status surface -- is the one that has both.

    Returns ``None`` for a missing block or one without
    :data:`PAGE_RECOMPILE_REQUIRED_FIELD`, so a run whose backlog scan
    failed or never ran omits the key entirely rather than writing a
    hollow, falsely-healthy ``{"backlog": 0}`` -- the same "omit, don't
    report a zero you did not measure" rule the status block's own
    not-available fields follow.
    """
    if not block or block.get(PAGE_RECOMPILE_REQUIRED_FIELD) is None:
        return None
    return {
        field: block[field] for field in PAGE_RECOMPILE_LEDGER_FIELDS if field in block
    }

#: Ledger filename under the cache dir (mirrors ``athenaeum.spend.LEDGER_FILENAME``).
RUN_SUMMARY_LEDGER_FILENAME = "run_summary.jsonl"


def default_run_summary_ledger_path(cache_dir: Path | None = None) -> Path:
    """Resolve the durable run-summary ledger path: ``<cache_dir>/run_summary.jsonl``.

    Under the CACHE dir (:func:`athenaeum.config_core.resolve_cache_dir`), not
    ``wiki_root``. :meth:`athenaeum.librarian.RunContext.emit_run_summary` is
    called at the END of a run on every exit path — including after the
    entity phase's own ``git_snapshot`` commit, the LAST commit point in the
    normal flow — so a write under the knowledge repo here would leave an
    uncommitted straggler file in the working tree every single run. Mirrors
    :mod:`athenaeum.zero_yield`'s documented reasoning ("Why the cache dir,
    not ``wiki_root``" in its module docstring) and
    :func:`athenaeum.spend.default_ledger_path` exactly.
    """
    base = cache_dir if cache_dir is not None else resolve_cache_dir()
    return Path(base).expanduser() / RUN_SUMMARY_LEDGER_FILENAME


def build_run_summary_ledger_record(
    profile: "list[tuple[str, float, dict]]",
    *,
    ts: datetime | None = None,
    economics: dict[str, Any] | None = None,
    alerts: "list[dict[str, Any]] | None" = None,
    refusal: dict[str, Any] | None = None,
    page_recompile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one durable ledger record from a ``run()`` profile.

    Mirrors :func:`athenaeum.librarian._render_run_summary`'s input shape
    exactly (the same *profile* list :meth:`~athenaeum.librarian.RunContext.
    emit_run_summary` already threads to the prose renderer) but keeps every
    field JSON-native (int / float / str / bool) instead of stringifying it
    into a ``key=value`` token — the AC2 distinction between "a
    machine-readable record" and "prose inside a log message". ``phases`` is
    keyed by phase name (the same grouping :class:`RunSummaryRecord` uses for
    the parsed prose form), each value a ``{"secs": float, **fields}`` dict —
    including each phase's ``reason`` field (athenaeum#1102 AC1), so a later run can
    aggregate "completed" vs "entity-share"/"deadline"/"budget" yields across
    runs without re-parsing prose.

    *economics* / *alerts* (issue athenaeum#1184, schema v2) are the optional
    cost/matches-per-file regression fields — see
    :func:`compute_run_economics` and :func:`evaluate_regression_alerts`.
    Both are omitted (not written as ``null``) when not given, so a caller
    that has nothing to report (e.g. a merge-only/cluster-only run that never
    reaches the entity phase) writes a record identical in shape to a
    pre-athenaeum#1184 one.

    *refusal* (issue athenaeum#1283, schema v3) is the optional athenaeum#1135
    zero-progress-refusal verdict, built by the caller
    (:meth:`athenaeum.librarian.RunContext.emit_run_summary`) from the SAME
    ``ctx.librarian_refusal`` verdict ``_run_finalize_phase`` already
    computed once — a small JSON-native dict keyed on a ``tripped`` bool:
    ``{"tripped": True, "reason": ctx.entity_exit_reason, "files": 0}`` when
    the run WAS a refusal, ``{"tripped": False}`` when it was evaluated and
    was NOT. Pass ``None`` (the default) ONLY when the verdict was never
    evaluated for this run at all (``ctx.librarian_refusal is None`` —
    e.g. a wall-clock deadline trip via ``RunContext.stop_on_deadline``,
    which calls this before ``_run_finalize_phase`` ever runs); that is the
    one case that omits the ``refusal`` key entirely, mirroring the
    ``economics``/``alerts`` "omit, don't null" convention immediately
    above for the SAME reason (nothing to report) but a DIFFERENT trigger
    (unevaluated, not merely absent/zero) — an evaluated-clean run still
    writes ``{"tripped": False}``, not an omission, precisely so a reader
    cannot mistake "never evaluated" for "confirmed clean". This DOES mean
    a clean run's record is no longer byte-identical in shape to a
    pre-athenaeum#1283 one (it gains a `{"tripped": false}` refusal block) —
    a deliberate trade of that stability for an honest three-state record;
    the version bump already signals the shape changed. See
    :func:`refusal_in_record` for the reader that consumes all three states.

    *page_recompile* (issue athenaeum#2536, schema v4) is the optional
    oversized-page backlog entry -- at minimum ``{"backlog": N}``, normally
    the full count set :data:`PAGE_RECOMPILE_LEDGER_FIELDS` names. Build it
    with :func:`build_page_recompile_entry`, which already returns ``None``
    for "nothing measured"; ``None``/empty omits the key, following the
    ``economics``/``alerts`` "omit, don't null" convention rather than the
    ``refusal`` three-state one (an unmeasured backlog and an empty one are
    told apart by the key's presence, and there is no third state to
    record).
    """
    total_secs = sum(secs for _phase, secs, _fields in profile)
    phases: dict[str, dict[str, Any]] = {}
    for phase, secs, fields in profile:
        phases[phase] = {"secs": round(secs, 3), **fields}
    record: dict[str, Any] = {
        "v": RUN_SUMMARY_LEDGER_VERSION,
        "ts": now_iso(ts),
        "total_secs": round(total_secs, 3),
        "phases": phases,
    }
    if economics is not None:
        record["economics"] = economics
    if alerts:
        record["alerts"] = alerts
    if refusal:
        record["refusal"] = refusal
    if page_recompile:
        record["page_recompile"] = page_recompile
    return record


def write_run_summary_record(
    profile: "list[tuple[str, float, dict]]",
    *,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
    ts: datetime | None = None,
    economics: dict[str, Any] | None = None,
    alerts: "list[dict[str, Any]] | None" = None,
    refusal: dict[str, Any] | None = None,
    page_recompile: dict[str, Any] | None = None,
) -> bool:
    """Append one durable run-summary record. Best-effort (issue athenaeum#1102 AC2).

    Mirrors :func:`athenaeum.spend.record_spend`'s contract: never raises —
    every failure is logged (debug level; this is pure observability, not a
    correctness-affecting ledger) and swallowed, since a ledger write must
    never break or slow the run it measures. No-ops (returns ``False``) when
    *profile* is empty — an early-abort path with nothing yet to report; the
    prose ``librarian-run-summary`` line is unconditional even then, so this
    is a deliberate, narrower gate (an empty record carries no aggregable
    information). Returns ``True`` when a record was written.

    *economics* / *alerts* (issue athenaeum#1184), *refusal* (issue
    athenaeum#1283) and *page_recompile* (issue athenaeum#2536) pass
    straight through to :func:`build_run_summary_ledger_record` — see its
    docstring.
    """
    if not profile:
        return False
    try:
        record = build_run_summary_ledger_record(
            profile,
            ts=ts,
            economics=economics,
            alerts=alerts,
            refusal=refusal,
            page_recompile=page_recompile,
        )
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        local.ledger("run_summary", override=target).append_line(
            json.dumps(record, separators=(",", ":")) + "\n"
        )
        return True
    except Exception as exc:  # noqa: BLE001 — a ledger write must never break a run
        log.debug("run-summary ledger write skipped (%s): %s", type(exc).__name__, exc)
        return False


# ---------------------------------------------------------------------------
# Cost/matches-per-file regression metrics (issue athenaeum#1184)
# ---------------------------------------------------------------------------
#
# The gap this closes: athenaeum#1177 catches ZERO yield (a run that produced
# nothing); nothing before this caught "yield at 3x the price" (a run that
# produced the right output while paying an order of magnitude more for it).
# Fan-out grew from 1.02 to ~10 matches/file over months with no metric and
# no test — discovered only when the operator ran out of API credits. This
# is the instrument that would have made that whole investigation
# unnecessary.
#
# Two denominators, on purpose (the "measured trap" the issue names): a raw
# file the entity loop DRAINED this run (``RunContext.files_processed_count``
# — completed to a terminal outcome, i.e. NOT deferred by a budget/deadline
# trip and NOT a hard processing failure; the same figure
# :mod:`athenaeum.spend`'s ledger row and the athenaeum#899 zero-yield alarm both
# already call "files processed") is not the same population as one that
# actually PRODUCED an action (created/updated an entity) — many drained
# files produce zero actions (a pure Tier-1 dedup skip, an escalate-only
# file), so cost-or-matches ÷ files-processed UNDERSTATES the true
# per-acting-file figure. Both denominators are recorded on every run;
# :data:`_RATCHETED_METRICS` below picks the ACTED denominator for
# cost/matches specifically, since that is the "real" economic unit the
# fan-out regression is about — processed-file counts are kept for context
# and for ``calls_per_file`` (an LLM call is spent per file PROCESSED,
# regardless of whether it acts, so that is its natural denominator).
#
# Scope caveat, stated once here rather than repeated on every field: `matched`
# sums post-junk-filter Tier-1 matches on the SYNCHRONOUS entity-loop path
# only (see ``RunContext.total_matched``'s docstring in librarian.py) — it
# includes old-format matches that land in ``result.skipped`` (they still
# dispatched a Tier-1 hit, even though Tier-3 never runs for them) and
# excludes the batch-API transport (off by default) and the rare per-file
# over-budget exception path. `cost_usd` is the WHOLE RUN's notional cost
# (entity phase + auto-memory/C2-C4 + retire + reresolve), not entity-phase-
# scoped, while `files_acted` IS entity-phase-scoped — an auto-memory spend
# swing with zero fan-out change will still move `cost_per_file_acted`. Both
# are documented limitations of reusing whole-run counters rather than
# knob-scoping the dollar figure (which would mean repricing outside the
# spend ledger's own arithmetic — exactly what the issue says not to do).

#: Baseline window: how many of the OLDEST prior runs in the ledger a
#: ratchet's baseline is computed over — deliberately the OLDEST slice of
#: history, not the most recent ("trailing") one. A trailing-window mean
#: chases exactly the slow drift this instrument exists to catch: athenaeum#1167's
#: own regression (1.02 -> ~10 matches/file, a ~2.6%/run compounding ramp
#: over ~90 nightly runs) moves a same-sized trailing mean by roughly the
#: same ~2.6%/run it is supposed to be measuring against, so the RATIO
#: between "now" and "an hour ago" never approaches the alert threshold even
#: as the absolute figure grows 10x. Anchoring to the earliest ``window``
#: runs instead gives a baseline that does not itself drift with the
#: regression, so the ratio grows with the regression and eventually trips.
#: An operator who deliberately re-baselines (e.g. after a real corpus-size
#: step change is accepted as the new normal) does so by trimming the
#: ledger's older lines, the same lever :mod:`athenaeum.spend` already
#: expects for its own ledger.
REGRESSION_BASELINE_WINDOW = 20

#: A run's ratcheted metric may exceed its rolling baseline by this
#: multiplier before an alert fires. A RATIO against a rolling baseline —
#: not a fixed absolute constant — is the point (issue athenaeum#1184's own
#: framing): the regression this instrument exists to catch is SLOW drift,
#: which a fixed threshold set generously enough not to false-positive on
#: day one would never trip either. Each successive small step looks fine
#: against a fixed number; ratcheting against the run's OWN recent history
#: is what makes accumulation visible.
REGRESSION_ALERT_RATIO = 3.0

#: Minimum prior samples required before a ratchet evaluates at all — a
#: baseline of 1-2 runs is noise, not a trend worth alerting on.
REGRESSION_MIN_SAMPLES = 5

#: Stable, greppable WARNING prefix — mirrors ``ZERO_YIELD_PREFIX`` in ``librarian.py``
#: and ``STUCK_FILE_PREFIX`` / ``QUARANTINE_FILE_PREFIX`` in ``run_bookkeeping.py``
#: (the existing convention this instrument surfaces through, per the
#: issue's "look at how existing warnings surface" instruction) so an
#: operator's nightly log sweep can grep this alongside the other run-state
#: alarms without parsing prose.
REGRESSION_ALERT_PREFIX = "librarian-econ-regression"


def _safe_ratio(numerator: float, denominator: int) -> float | None:
    """``numerator / denominator``, or ``None`` when *denominator* is 0.

    ``None`` (never 0.0 or an exception) is the honest value for "this ratio
    has no meaningful denominator this run" — e.g. ``matches_per_file_acted``
    when zero files acted. A silently-substituted 0.0 would read as "matches
    collapsed to zero", the opposite of "not computable".
    """
    return (numerator / denominator) if denominator > 0 else None


def compute_run_economics(
    *,
    files_processed: int,
    files_acted: int,
    matched: int,
    calls: int,
    merge_calls: int,
    merge_echoed_chars: int,
    cost_usd: float,
) -> dict[str, Any]:
    """Derive the athenaeum#1184 per-file economics from one run's raw counters.

    *cost_usd* should be the run's ``TokenUsage.notional_cost_usd`` — the
    SAME per-model pricing :mod:`athenaeum.spend` already uses for its own
    ledger rows (:func:`athenaeum.spend.build_record`'s ``notional_usd``),
    reused here rather than recomputed, per the issue's instruction to treat
    the spend ledger as the system of record. ``notional_cost_usd`` (not
    ``estimated_cost_usd``) is deliberate: ``estimated_cost_usd`` reads as
    literal $0 on the subscription (``claude-cli``) provider, which would
    make this instrument go blind on exactly the fleet that runs the
    nightly — ``notional_cost_usd`` is the same real token cost regardless
    of who is billed for it.

    Returns a flat dict (JSON-native, safe to embed directly in the
    ``run_summary.jsonl`` record) with BOTH denominators recorded — see the
    module-level comment above for why — plus the four ratios the issue's
    acceptance criteria name: ``cost_per_file``, ``matches_per_file``,
    ``calls_per_file`` (processed-denominator), ``echoed_chars_per_call``
    (denominated on merge calls, not files — see field docstring below).
    """
    return {
        "files_processed": files_processed,
        "files_acted": files_acted,
        "matched": matched,
        "calls": calls,
        "merge_calls": merge_calls,
        "echoed_chars": merge_echoed_chars,
        "cost_usd": round(cost_usd, 6),
        # "processed" variants: context, and calls_per_file's natural home
        # (an LLM call is spent per file PROCESSED regardless of outcome).
        "cost_per_file_processed": _safe_ratio(cost_usd, files_processed),
        "matches_per_file_processed": _safe_ratio(matched, files_processed),
        "calls_per_file_processed": _safe_ratio(calls, files_processed),
        # "acted" variants: the real per-acting-file figure the issue's
        # "measured trap" section calls out — the one a naive
        # cost/files_processed would understate.
        "cost_per_file_acted": _safe_ratio(cost_usd, files_acted),
        "matches_per_file_acted": _safe_ratio(matched, files_acted),
        # Denominated on MERGE CALLS, not files: each patch-attempt or
        # full-echo-fallback call has its own echoed-chars figure, and one
        # file can produce more than one merge call (a fallback is a SECOND
        # call, issue athenaeum#490's ~10x-output-cost path) — files-per-call
        # would blur exactly the "more retries, not more matches" distinction
        # calls_per_file exists to separate.
        "echoed_chars_per_call": _safe_ratio(merge_echoed_chars, merge_calls),
    }


#: Which economics keys are ratcheted against a rolling baseline, and in
#: what order alerts are reported. cost/matches ratchet on the ACTED
#: denominator (the real per-acting-file figure); calls ratchets on
#: PROCESSED (its natural denominator, see ``compute_run_economics``);
#: echoed-chars-per-call needs no processed/acted choice (denominated on
#: calls). Together these are exactly the issue's four named metrics.
_RATCHETED_METRICS: tuple[str, ...] = (
    "cost_per_file_acted",
    "matches_per_file_acted",
    "calls_per_file_processed",
    "echoed_chars_per_call",
)


def evaluate_regression_alerts(
    current: dict[str, Any],
    history: "list[dict[str, Any]]",
    *,
    window: int = REGRESSION_BASELINE_WINDOW,
    ratio: float = REGRESSION_ALERT_RATIO,
    min_samples: int = REGRESSION_MIN_SAMPLES,
) -> "list[dict[str, Any]]":
    """Ratchet *current* run's economics against an EARLY baseline of *history*.

    *current* is one :func:`compute_run_economics` result. *history* is a
    list of PRIOR runs' economics dicts, oldest-first (the same order
    :func:`read_run_summary_ledger` returns) — only the OLDEST *window*
    entries are used (see :data:`REGRESSION_BASELINE_WINDOW`'s docstring for
    why oldest, not trailing: a trailing baseline chases slow drift instead
    of catching it). Returns one alert dict per :data:`_RATCHETED_METRICS`
    key whose current value exceeds ``baseline * ratio``; empty when nothing
    tripped, including the "no history yet" and "fewer than *min_samples*
    prior runs" cases — an undersized baseline is not evidence of a
    regression, it is evidence there is no baseline yet.

    The baseline itself is the MINIMUM (not the mean) of the oldest-window
    samples: a mean over that window is still vulnerable if the regression
    had already started accumulating within it; the minimum is the most
    conservative "most normal this metric has ever looked" anchor, so a
    monotonically worsening metric is compared against its best-ever period,
    not an average that itself includes some of the drift.

    A ``None`` value (an unratioable metric this run — see
    :func:`_safe_ratio`) is skipped for both the current value and any
    history sample: it neither trips nor contributes to the baseline. A
    ``0.0`` sample (a real, legitimate value -- e.g. a fresh-entity file with
    ``matched == 0``, or ANY sample on the batch-API path where
    ``files_acted`` stays 0 by design) is ALSO excluded from the baseline,
    for a different reason: with a MIN-based baseline, one zero sample in the
    genesis window would floor ``baseline`` at 0 forever (the ``window`` is a
    fixed oldest-slice, never ages out), permanently disabling the ratchet
    for that metric's whole ledger lifetime via the ``baseline <= 0: continue``
    guard below. Excluding zeros from the SAMPLE POOL (not from *min_samples*
    accounting -- a window with real signal among the zeros still ratchets)
    is safer than keeping a zero-tolerant baseline: it costs at most a
    slightly later ratchet start, never a permanently-disabled one.
    """
    alerts: list[dict[str, Any]] = []
    window_records = history[:window] if window > 0 else history
    for metric in _RATCHETED_METRICS:
        samples = [
            r[metric]
            for r in window_records
            if isinstance(r.get(metric), (int, float))
            and not isinstance(r.get(metric), bool)
            and r[metric] > 0
        ]
        if len(samples) < min_samples:
            continue
        baseline = min(samples)
        if baseline <= 0:
            continue
        value = current.get(metric)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if value > baseline * ratio:
            alerts.append(
                {
                    "metric": metric,
                    "value": round(float(value), 6),
                    "baseline": round(baseline, 6),
                    "ratio": round(value / baseline, 3),
                    "threshold_ratio": ratio,
                    "samples": len(samples),
                }
            )
    return alerts


def build_economics_and_alerts(
    *,
    files_processed: int,
    files_acted: int,
    matched: int,
    calls: int,
    merge_calls: int,
    merge_echoed_chars: int,
    cost_usd: float,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> "tuple[dict[str, Any], list[dict[str, Any]]]":
    """One-call orchestration: compute this run's economics, then ratchet
    them against the durable ledger's own history (issue athenaeum#1184).

    Reads the SAME ledger this run is about to append to
    (:func:`read_run_summary_ledger`) BEFORE the append happens, so the
    current run is never compared against itself. Read failures degrade to
    "no history" (empty list) rather than raising — mirrors every other
    read in this module's fail-open contract; a missing/corrupt ledger must
    never block computing or reporting this run's own economics.
    """
    economics = compute_run_economics(
        files_processed=files_processed,
        files_acted=files_acted,
        matched=matched,
        calls=calls,
        merge_calls=merge_calls,
        merge_echoed_chars=merge_echoed_chars,
        cost_usd=cost_usd,
    )
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        history = [
            rec["economics"]
            for rec in read_run_summary_ledger(target)
            if isinstance(rec.get("economics"), dict)
        ]
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: economics history read skipped: %s", exc)
        history = []
    alerts = evaluate_regression_alerts(economics, history)
    return economics, alerts


def read_run_summary_ledger(
    ledger_path: Path,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[dict[str, Any]]:
    """Read durable run-summary ledger records, tolerating a torn trailing line.

    Mirrors :func:`athenaeum.spend.read_ledger` exactly: malformed lines (a
    crash mid-write, or hand-editing) are skipped, not fatal; a missing file
    reads as "no history yet" (``[]``). Optional ``since``/``until`` bounds
    filter by ``ts`` (inclusive lower, exclusive upper); a record with an
    unparseable ``ts`` is dropped when a bound is given.
    """
    try:
        raw_text = local.ledger("run_summary", override=ledger_path).read_all()
    except (OSError, local.LocalRefusal):
        return []
    records: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn trailing write or hand-edit; skip
        if not isinstance(record, dict):
            continue
        if since is not None or until is not None:
            raw_ts = record.get("ts")
            parsed_ts: datetime | None = None
            if isinstance(raw_ts, str):
                try:
                    parsed_ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                except ValueError:
                    parsed_ts = None
            if parsed_ts is None:
                continue
            if parsed_ts.tzinfo is None:
                parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
            if since is not None and parsed_ts < since:
                continue
            if until is not None and parsed_ts >= until:
                continue
        records.append(record)
    return records


# ---------------------------------------------------------------------------
# Embedder provenance (issue athenaeum#1279)
# ---------------------------------------------------------------------------
#
# athenaeum#1032 recorded WHICH embedder produced a cluster's vectors on the
# ``Cluster`` record itself, but nothing summarized it anywhere a lane or a
# probe could read without re-deriving it from context, and the raw-intake
# C2 cluster pass's chromadb-service ratio could (and did — see this issue's
# motivation) collapse from ~98% to 0% over two days with every affected
# cluster a harmless singleton, so nothing counted it and nothing could have
# alerted on it. The ``auto-memory`` phase segment now carries
# ``embed_chromadb`` / ``embed_fallback`` (see
# :func:`athenaeum.clusters.cluster_auto_memory_files`'s
# ``out_embedder_counts`` and :mod:`athenaeum.librarian`'s auto-memory phase
# driver), which :func:`build_run_summary_ledger_record` copies into the
# durable ledger like every other phase field — no new state file, same
# "copy the profile's fields verbatim" convention every other reader in this
# module relies on. This is the reader half: the LATEST run's counts, for
# :func:`athenaeum.status.status`'s ``embedder_provenance`` field and for any
# lane or probe that wants a one-call answer instead of parsing the ledger
# itself.
#
# Documented surface for a lane-evidence probe (issue athenaeum#1279's scope
# boundary — the probe registration itself lives in the hestia repo, not
# here; this is the athenaeum-side half the probe would read):
#
#   - Python: ``athenaeum.status.status(knowledge_root)["embedder_provenance"]``
#     — a documented field on the public ``StatusInfo`` TypedDict (see
#     ``status.py``'s own "Public API" note on that class), shaped
#     ``{"embed_chromadb": N, "embed_fallback": M, "fallback_ratio": R,
#     "as_of": ts}``, or ``None`` if no run has ever clustered anything.
#     ``athenaeum status`` (the CLI, no ``--json`` flag exists today) prints
#     this as a human-readable line via ``status.format_status`` when
#     present — see that function for the exact wording.
#   - Durable ledger directly: ``<cache_dir>/run_summary.jsonl``, newest
#     record whose ``phases.auto-memory`` dict has both ``embed_chromadb``
#     and ``embed_fallback`` keys (ints). A TREND — this issue's 98%->0%
#     incident — needs several TRAILING records, not just the newest one:
#     read the ledger directly for that (one JSON object per line, oldest
#     first).
#   - Standing snapshot of the CURRENT cluster report (a complementary,
#     coarser signal — per-CLUSTER not per-file, and reflects the last
#     WHOLE-corpus or delta-affected slice rather than every run):
#     :func:`athenaeum.status.status`'s ``cluster_embedder_snapshot`` field,
#     tallying ``raw/_librarian-clusters.jsonl``'s ``embedder`` column.

#: Field names on the ``auto-memory`` profile segment / ledger phase dict
#: (issue athenaeum#1279) — see :func:`athenaeum.clusters.
#: cluster_auto_memory_files`'s ``out_embedder_counts`` docstring for what
#: they count (per-FILE, not per-cluster).
EMBED_CHROMADB_FIELD = "embed_chromadb"
EMBED_FALLBACK_FIELD = "embed_fallback"


def embedder_counts_in_record(record: dict[str, Any]) -> "dict[str, int] | None":
    """This record's auto-memory-phase embedder counts, or ``None``.

    ``None`` means "cannot speak to it" — either this record predates issue
    athenaeum#1279 (no ``auto-memory`` phase segment, or one without both
    fields), or the auto-memory phase simply did not run this run at all
    (e.g. an empty raw-intake corpus that short-circuits before the C2
    cluster pass). Deliberately never collapsed to ``{"embed_chromadb": 0,
    "embed_fallback": 0}`` in that case — that would misreport "confirmed
    zero fallback" for a run that never clustered anything, the same
    three-state discipline :func:`refusal_in_record` documents for the
    identical reason (a false negative is worse than an honest "cannot
    tell").
    """
    phases = record.get("phases")
    if not isinstance(phases, dict):
        return None
    auto_memory = phases.get("auto-memory")
    if not isinstance(auto_memory, dict):
        return None
    if (
        EMBED_CHROMADB_FIELD not in auto_memory
        or EMBED_FALLBACK_FIELD not in auto_memory
    ):
        return None
    try:
        chromadb_count = int(auto_memory[EMBED_CHROMADB_FIELD])
        fallback_count = int(auto_memory[EMBED_FALLBACK_FIELD])
    except (TypeError, ValueError):
        return None
    return {
        EMBED_CHROMADB_FIELD: chromadb_count,
        EMBED_FALLBACK_FIELD: fallback_count,
    }


def read_latest_embedder_counts(
    *,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> "dict[str, Any] | None":
    """The MOST RECENT run's embedder-provenance counts, best-effort.

    Walks the ledger newest-first and returns the first record
    :func:`embedder_counts_in_record` can actually read — so a run whose
    auto-memory phase never ran (empty corpus, or a record predating this
    issue) does not mask an earlier run's real counts behind a false zero.
    Fail-open to ``None`` on any read error / missing ledger / no record
    ever recorded counts, mirroring every other convenience reader in this
    module (:func:`read_refusal_streak` above all) — :mod:`athenaeum.status`
    is documented read-only/side-effect-free and depends on that.

    Returns ``{"embed_chromadb": N, "embed_fallback": M, "fallback_ratio":
    R, "as_of": ts}`` where ``R = M / (N + M)`` (``None`` when ``N + M ==
    0`` — the phase ran but resolved zero files, e.g. an empty delta pool)
    and ``ts`` is that record's ISO timestamp (``None`` if the record
    somehow lacks one).
    """
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        history = read_run_summary_ledger(target)
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: embedder-counts read skipped: %s", exc)
        return None
    for record in reversed(history):
        counts = embedder_counts_in_record(record)
        if counts is None:
            continue
        chromadb_count = counts[EMBED_CHROMADB_FIELD]
        fallback_count = counts[EMBED_FALLBACK_FIELD]
        total = chromadb_count + fallback_count
        ratio = (fallback_count / total) if total > 0 else None
        return {
            EMBED_CHROMADB_FIELD: chromadb_count,
            EMBED_FALLBACK_FIELD: fallback_count,
            "fallback_ratio": ratio,
            "as_of": record.get("ts"),
        }
    return None


# ---------------------------------------------------------------------------
# Source-starvation streaks (issue athenaeum#1291 AC3)
# ---------------------------------------------------------------------------
#
# The scheduler change (``athenaeum.intake.round_robin_by_source``) bounds the
# worst-case wait, but a bound is not a report: an operator still cannot see
# that a specific source is going hungry, and the pre-athenaeum#1291 signal --
# ``beyond_window`` ("plus N more beyond the max_files window", rendered by
# ``librarian._write_deferred_manifest``) -- is a COUNT. It reads as ordinary
# backpressure while potentially describing a permanent stall, because it never
# says WHICH files, so it can never say that the SAME ones are excluded every
# run.
#
# This computes the missing streak from the ledger athenaeum#1102 already
# writes, rather than adding a second piece of persisted state. The entity
# phase records its zero-slot sources for the run as the ``starved`` field on
# its profile segment; ``build_run_summary_ledger_record`` copies every phase
# field into the durable JSONL verbatim, so the field is already durable; and
# the streak is then just "how many consecutive trailing records also name it".

#: Entity-phase profile field naming this run's zero-slot sources, as one
#: comma-joined token (the same convention the ``reconciled`` field uses).
STARVATION_FIELD = "starved"

#: The ``reason`` token a phase segment carries when the phase did NOT run
#: because a wall-clock deadline trip starved it (issue athenaeum#2132 AC3,
#: written by ``librarian.RunContext.stop_on_deadline``).
#:
#: Load-bearing for the two streak readers below, not merely cosmetic. Before
#: athenaeum#2132 a starved phase was simply ABSENT from a record's ``phases``
#: map, and that absence was how :func:`starved_sources_in_record` /
#: :func:`stalled_sources_in_record` recognised "this run could not possibly
#: have scheduled anything" and returned ``None`` so the streak survived.
#: Naming the starved phase gave it a present-but-empty segment, which those
#: readers would otherwise read as the opposite claim — "the entity phase ran
#: and starved nobody" — silently resetting every source's multi-run streak
#: on exactly the runs the instrument exists to catch. The reason token is now
#: the explicit discriminator, so the three states (ran-and-starved-these /
#: ran-and-starved-nobody / did-not-run) stay distinguishable whether or not
#: the segment is present.
REASON_SKIPPED_DEADLINE = "skipped-deadline"

#: A triggered ``ingest`` tick did not re-run a proposal-only maintenance scan:
#: it completed a pass over this store within
#: ``librarian.maintenance_scan_interval_hours``.
REASON_SKIPPED_INTERVAL = "skipped-interval"

#: Field of a scan's entry naming the store the pass ran over. A dry run
#: leaves it out, so a dry run is never taken for a pass.
SCAN_STORE_FIELD = "store"

#: Set by a phase that spends model calls (page recompile) on a pass that counts
#: toward the interval although its ``reason`` is not ``completed``: it ran to
#: its own per-run budget, or stopped after paying for calls (athenaeum#4159).
SCAN_SPENT_FIELD = "counts_toward_interval"


def last_phase_pass(
    history: "list[dict[str, Any]]", phase: str, *, store: str
) -> "tuple[datetime | None, dict[str, Any]] | None":
    """The newest record in which *phase* COMPLETED a pass over *store*.

    Only ``reason == "completed"`` counts: a pass that stopped at the run
    deadline, a phase limit or a budget left work behind, and a skipped,
    failed or switched-off phase did none. The entry must also name *store*
    (:data:`SCAN_STORE_FIELD`), so a dry run, or another store that shares the
    cache directory, is never taken for a pass over this one. ``when`` is
    ``None`` if that record's ``ts`` cannot be read. ``None`` when *history*
    holds no such pass.
    """
    for record in reversed(history):
        phases = record.get("phases")
        entry = phases.get(phase) if isinstance(phases, dict) else None
        if not isinstance(entry, dict):
            continue
        done = entry.get("reason") == "completed" or entry.get(SCAN_SPENT_FIELD)
        if not done or entry.get(SCAN_STORE_FIELD) != store:
            continue
        when: datetime | None = None
        raw_ts = record.get("ts")
        if isinstance(raw_ts, str):
            try:
                when = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            except ValueError:
                when = None
        return when, entry
    return None


#: A triggered tick did not re-run a scan because nothing it reads has changed
#: since its last completed pass (:data:`SCAN_INPUTS_FIELD`).
REASON_SKIPPED_UNCHANGED = "skipped-unchanged"

#: Field of a completed scan's entry: a fingerprint of the wiki files the pass read.
SCAN_INPUTS_FIELD = "inputs"


#: Reasons of a pass that stopped before it was done: its duration is a lower bound.
_CUT_REASONS = frozenset({"deadline", "phase-limit", "budget"})


def _phase_did_no_work(entry: dict[str, Any]) -> bool:
    reason = str(entry.get("reason") or "")
    return reason.startswith("skipped") or reason in ("failed", "off", "deadline-tripped")


def last_phase_seconds(
    history: "list[dict[str, Any]]", phase: str, *, runs: int = 5
) -> "tuple[float, bool] | None":
    """How long *phase* takes, from the last *runs* runs in which it did work.

    ``(seconds, lower_bound)``: the LONGEST of those durations, and whether the
    most recent of them was cut short (by the deadline, a phase limit or a
    budget), in which case the phase needs more than that. A skipped, failed or
    switched-off phase did no work and is passed over. ``None`` when *history*
    never saw the phase work.
    """
    longest: float | None = None
    lower_bound = False
    seen = 0
    for record in reversed(history):
        phases = record.get("phases")
        entry = phases.get(phase) if isinstance(phases, dict) else None
        if not isinstance(entry, dict) or _phase_did_no_work(entry):
            continue
        secs = entry.get("secs")
        if not isinstance(secs, (int, float)) or isinstance(secs, bool):
            continue
        if longest is None:
            lower_bound = str(entry.get("reason") or "") in _CUT_REASONS
        longest = float(secs) if longest is None else max(longest, float(secs))
        seen += 1
        if seen >= runs:
            break
    return None if longest is None else (longest, lower_bound)


#: Run-profile entry a triggered tick writes about how fast it compiled:
#: ``store``, ``files``, ``mean`` and ``max`` seconds a file.
ENTITY_PACE_PHASE = "entity-pace"


def entity_pace(
    history: "list[dict[str, Any]]", *, store: str, runs: int = 5
) -> "tuple[float, float] | None":
    """``(mean, max)`` seconds a file over the last *runs* ticks that compiled on *store*.

    Read only from :data:`ENTITY_PACE_PHASE` entries, which only a triggered
    tick writes and which name their store: a nightly run's pace, or another
    store's, never sizes a tick. The mean is weighted by files; the max is the
    slowest file of the most recent of those ticks.
    """
    total_secs = 0.0
    total_files = 0
    slowest: float | None = None
    seen = 0
    for record in reversed(history):
        phases = record.get("phases")
        entry = phases.get(ENTITY_PACE_PHASE) if isinstance(phases, dict) else None
        if not isinstance(entry, dict) or entry.get(SCAN_STORE_FIELD) != store:
            continue
        files, mean, most = entry.get("files"), entry.get("mean"), entry.get("max")
        if (
            not isinstance(files, int)
            or isinstance(files, bool)
            or files <= 0
            or not isinstance(mean, (int, float))
            or not isinstance(most, (int, float))
        ):
            continue
        total_secs += float(mean) * files
        total_files += files
        if slowest is None:
            slowest = float(most)
        seen += 1
        if seen >= runs:
            break
    if not total_files or slowest is None:
        return None
    return total_secs / total_files, slowest


def read_run_summary_history(cache_dir: Path | None = None) -> "list[dict[str, Any]]":
    """Every readable record of the durable ledger, oldest first. Best-effort: never raises."""
    try:
        return read_run_summary_ledger(default_run_summary_ledger_path(cache_dir))
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: history read skipped: %s", exc)
        return []


#: K in "K consecutive runs with pending intake and zero slots" -- the streak
#: at which a source is named in the run summary's head segment and a WARNING
#: fires. Three is the smallest streak that is unambiguously not a one-off
#: (one run is ordinary windowing; two could be two coincidentally busy runs).
STARVATION_STREAK_THRESHOLD = 3

#: Stable, greppable WARNING prefix -- mirrors :data:`REGRESSION_ALERT_PREFIX`
#: above, so an operator's existing nightly log sweep catches this without a
#: new channel to watch.
STARVATION_ALERT_PREFIX = "librarian-source-starvation"


def starved_sources_in_record(record: dict[str, Any]) -> set[str] | None:
    """This run's zero-slot sources from one ledger *record*.

    Returns ``None`` for a record whose entity phase never ran (a merge-only
    or cluster-only run, or an early deadline trip). That is deliberately
    distinct from ``set()`` ("the entity phase ran and starved nobody"):
    :func:`starvation_streaks` must not let a run that could not possibly
    schedule anything break a streak.

    Issue athenaeum#2132: "never ran" is recognised two ways, because a
    starved phase is now NAMED rather than omitted. An absent ``entity``
    segment is the pre-athenaeum#2132 shape and every older record in the
    ledger; a present segment whose ``reason`` is
    :data:`REASON_SKIPPED_DEADLINE` is the new one. Both mean the same thing
    and must answer ``None`` — reading the named-but-empty segment as
    ran-and-starved-nobody would reset every streak on precisely the deadline
    trips this instrument is watching for.
    """
    phases = record.get("phases")
    if not isinstance(phases, dict):
        return None
    entity = phases.get("entity")
    if not isinstance(entity, dict):
        return None
    if entity.get("reason") == REASON_SKIPPED_DEADLINE:
        return None
    token = entity.get(STARVATION_FIELD)
    if not isinstance(token, str):
        # The field is omitted entirely on a run that starved nobody (the
        # "render only when non-empty" convention every optional entity field
        # in the profile follows), so absence means an empty set, not None.
        return set()
    return {part.strip() for part in token.split(",") if part.strip()}


def starvation_streaks(
    starved_now: "Iterable[str]", history: "list[dict[str, Any]]"
) -> dict[str, int]:
    """Consecutive-run starvation streak per source, INCLUDING this run.

    *history* is the ledger's records oldest-first (exactly what
    :func:`read_run_summary_ledger` returns), read BEFORE this run's own
    record is appended -- so a source starved for the first time this run
    scores ``1``, and one starved on the two prior runs as well scores ``3``.

    Records with no entity phase are skipped rather than counted as a
    non-starving run (see :func:`starved_sources_in_record`).
    """
    prior = [
        starved
        for starved in (starved_sources_in_record(rec) for rec in history)
        if starved is not None
    ]
    streaks: dict[str, int] = {}
    for source in starved_now:
        streak = 1
        for entry in reversed(prior):
            if source not in entry:
                break
            streak += 1
        streaks[source] = streak
    return streaks


def read_starvation_streaks(
    starved_now: "Iterable[str]",
    *,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> dict[str, int]:
    """:func:`starvation_streaks` against the durable ledger. Best-effort.

    Mirrors :func:`build_economics_and_alerts`' fail-open contract exactly: a
    missing or corrupt ledger reads as "no history", and no failure here may
    ever raise into the run it is only observing. An empty *starved_now*
    short-circuits without touching the filesystem.
    """
    sources = list(starved_now)
    if not sources:
        return {}
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        history = read_run_summary_ledger(target)
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: starvation history read skipped: %s", exc)
        history = []
    return starvation_streaks(sources, history)



# ---------------------------------------------------------------------------
# Correction-backlog growth streak (issue athenaeum#3995)
# ---------------------------------------------------------------------------
#
# The field-correction phase carries over every batch it does not reach before
# its runtime share runs out, and a backlog that grows a little every night was
# silent: each night's summary line looked like any other. Same "no new state
# file" shape as the starvation streak above: the correction phase records its
# carried-over count on its own profile segment, the durable ledger copies it
# verbatim, and the streak is read back from the trailing records.

#: Profile segment the correction phase writes (``librarian._run_correction_phase``).
CORRECTIONS_PHASE = "correction"

#: Field on that segment: batches left for a later run.
CORRECTIONS_CARRIED_FIELD = "carried_over"

#: Field on that segment: batches processed this run.
CORRECTIONS_PROCESSED_FIELD = "processed"

#: Consecutive runs whose carried-over count grew before the WARNING fires.
CORRECTIONS_BACKLOG_GROWTH_THRESHOLD = 3

#: Stable, greppable WARNING prefix for the growing-backlog alarm.
CORRECTIONS_BACKLOG_ALERT_PREFIX = "librarian-corrections-backlog-growing"


def corrections_carried_in_record(record: dict[str, Any]) -> int | None:
    """The correction phase's carried-over batch count in one ledger *record*.

    ``None`` when the record has no correction segment (the phase found no
    batches that run, or the record predates the field): such a run says nothing
    about the backlog, so :func:`corrections_backlog_growth_streak` skips it.
    """
    phases = record.get("phases")
    if not isinstance(phases, dict):
        return None
    segment = phases.get(CORRECTIONS_PHASE)
    if not isinstance(segment, dict):
        return None
    carried = segment.get(CORRECTIONS_CARRIED_FIELD)
    if isinstance(carried, bool) or not isinstance(carried, int):
        return None
    return carried


def corrections_backlog_growth_streak(
    carried_now: int, history: "list[dict[str, Any]]"
) -> int:
    """How many consecutive runs, ending with this one, the backlog GREW.

    *history* is the ledger oldest-first, read BEFORE this run's record is
    appended. This run counts when *carried_now* is above the last recorded
    count; each earlier run counts while its count was above the one before it.
    A run whose count did not grow ends the streak; a run with no correction
    segment is skipped (see :func:`corrections_carried_in_record`).
    """
    prior = [
        carried
        for carried in (corrections_carried_in_record(rec) for rec in history)
        if carried is not None
    ]
    streak = 0
    current = carried_now
    for previous in reversed(prior):
        if current <= previous:
            break
        streak += 1
        current = previous
    return streak


def read_corrections_backlog_growth_streak(
    carried_now: int,
    *,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> int:
    """:func:`corrections_backlog_growth_streak` against the durable ledger.

    Best-effort, like every reader here: a missing or corrupt ledger reads as no
    history (streak ``0``) and nothing raises into the run it observes.
    """
    if carried_now <= 0:
        return 0
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        history = read_run_summary_ledger(target)
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: corrections backlog history read skipped: %s", exc)
        return 0
    return corrections_backlog_growth_streak(carried_now, history)


def starvation_priority(history: "list[dict[str, Any]]") -> list[str]:
    """The next run's scheduling priority head: LONGEST-STARVED SOURCE FIRST.

    This is what makes :func:`athenaeum.intake.round_robin_by_source`'s turn
    order rotate across runs (issue athenaeum#1291 AC1). Round-robin alone
    bounds the wait only while ``max_files`` is at least the number of
    sources; below that a FIXED turn order starves the same trailing sources
    on every run forever -- sort-position starvation again, merely at a
    different threshold.

    Rotation has to AGE, not just alternate. Feeding back the previous run's
    zero-slot sources in name order is not enough: a source can keep losing
    its turn to sources that were only starved once, and still wait
    unboundedly (verified -- 5 sources, a window of 2, and the last source is
    never scheduled). Ordering the head by DESCENDING consecutive-starvation
    streak makes the wait strictly monotone: a source's rank rises every run
    it is skipped, so it reaches the head within ``ceil(n_sources /
    max_files)`` runs. Ties break by name, so the result is deterministic.

    *history* is the ledger's records oldest-first
    (:func:`read_run_summary_ledger`). Returns ``[]`` when the most recent
    entity run starved nobody, or when there is no entity run to read --
    both mean "no rotation needed", i.e. plain discovery-order turns.
    """
    index = None
    for i in range(len(history) - 1, -1, -1):
        if starved_sources_in_record(history[i]) is not None:
            index = i
            break
    if index is None:
        return []
    previous = starved_sources_in_record(history[index]) or set()
    if not previous:
        return []
    # Streaks as of THAT run, so `history[:index]` — the run itself supplies
    # the +1 `starvation_streaks` always adds for "this run".
    streaks = starvation_streaks(previous, history[:index])
    return sorted(previous, key=lambda source: (-streaks[source], source))


# ---------------------------------------------------------------------------
# Zero-progress-refusal streak (issue athenaeum#1283)
# ---------------------------------------------------------------------------
#
# athenaeum#1135 already detects, at run time, a run that stopped early for a
# resource reason (budget/deadline/spend-ceiling — see
# ``librarian._LIBRARIAN_EARLY_STOP_REASONS``) and committed nothing, and
# logs it loudly (the ``librarian-run-degraded`` marker line, plus a non-zero
# ``EXIT_LIBRARIAN_REFUSAL`` exit code). But that verdict died with the
# process: nothing BETWEEN runs could see it, so ``athenaeum status`` read
# healthy straight through the exact incident that motivated athenaeum#1135 in the
# first place — the athenaeum#899 zero-yield counter it relies on excludes this
# case by design (it requires ``api_calls > 0``, and a budget-exhausted run
# makes zero calls). This section closes that gap the same way athenaeum#1291's
# source-starvation streak (above) closed an analogous one: by computing the
# missing "how many runs in a row" figure from the SAME athenaeum#1102 ledger,
# rather than adding a second piece of persisted state.
# ``RunContext.emit_run_summary`` (``librarian.py``) already writes the
# athenaeum#1135 verdict into every record's optional ``refusal`` field (see
# :func:`build_run_summary_ledger_record`'s *refusal* parameter), so the
# streak is just "how many consecutive trailing records also carry it".

#: The ledger record key carrying this run's athenaeum#1135 refusal verdict —
#: see :func:`build_run_summary_ledger_record`'s *refusal* parameter.
REFUSAL_FIELD = "refusal"


def refusal_in_record(record: dict[str, Any]) -> bool | None:
    """This record's athenaeum#1135 refusal verdict — THREE outcomes, not two.

    This is the load-bearing distinction the whole streak counter below
    depends on. The ``refusal`` field, when present, is itself a small dict
    keyed on ``tripped`` (see :func:`build_run_summary_ledger_record`'s
    *refusal* parameter) — this function is the one place that dict gets
    unpacked into the bool a reader actually wants:

    * ``True`` — this run's ``refusal`` field is present and its
      ``tripped`` sub-field is truthy: the verdict WAS evaluated and it WAS
      a refusal.
    * ``False`` — this run's ``refusal`` field is present and its
      ``tripped`` sub-field is falsy: the verdict WAS evaluated (by a
      version of the code new enough to record it) and it was NOT a
      refusal.
    * ``None`` — the verdict CANNOT be read from this record, for either of
      two distinct reasons, both collapsed to the same honest answer:

      1. This record's ``v`` predates 3 (or ``v`` is missing/unparseable,
         e.g. a hand-edited or torn line that still parsed as JSON) — a
         record written before athenaeum#1283 landed cannot speak to whether
         that run was a refusal at all: the athenaeum#1135 verdict existed at
         run time (as a log line only), but nothing wrote it into the
         ledger.
      2. This record's ``v`` is ``>= 3`` but its ``refusal`` field is
         MISSING (or not a dict) — the schema supports the field, but
         ``RunContext.librarian_refusal`` was still ``None`` (never
         evaluated) for THIS particular run when
         :meth:`~athenaeum.librarian.RunContext.emit_run_summary` wrote it.
         Not hypothetical: :meth:`~athenaeum.librarian.RunContext.
         stop_on_deadline` (a wall-clock deadline trip in a pre-entity
         phase) calls ``emit_run_summary`` and returns straight to
         ``run()``'s caller BEFORE ``_run_finalize_phase`` — where the
         verdict is computed — ever runs; the ``cluster_only``/
         ``merge_only`` early-exit paths share the same property.

      Never collapse either case into ``False`` — doing so would silently
      treat a pre-athenaeum#1283 record, OR a run whose verdict was simply
      never reached, as "confirmed not a refusal": exactly the
      false-negative this whole issue is about, just moved one layer down
      into the reader (or the writer) instead of being visible at the
      source.
    """
    raw_version = record.get("v")
    try:
        version = int(raw_version)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if version < 3:
        return None
    detail = record.get(REFUSAL_FIELD)
    if not isinstance(detail, dict):
        # Schema supports the field (v >= 3), but this run's verdict was
        # never evaluated -- e.g. the stop_on_deadline path named above.
        # "Cannot speak", the same honest answer as the pre-v3 case, just a
        # different reason.
        return None
    return bool(detail.get("tripped"))


def refusal_streak(history: "list[dict[str, Any]]") -> int:
    """Consecutive TRAILING refusal runs in *history* (oldest-first, exactly
    what :func:`read_run_summary_ledger` returns).

    Walks *history* from the newest record backwards, counting while
    :func:`refusal_in_record` reads ``True``, and STOPS — rather than
    skipping past — the moment it reads anything other than ``True`` (a
    genuine ``False`` clean run, OR a ``None`` that cannot speak to whether
    it was a refusal: the streak MIGHT continue further back, but this
    instrument has no way to know, so it reports only the confirmed
    trailing run count rather than guessing through the gap). No logic
    change was needed here to fix athenaeum#1283's writer-side bug (the
    record-shape fix that made an unevaluated run distinguishable from an
    evaluated-clean one lives in :func:`build_run_summary_ledger_record` /
    :func:`refusal_in_record`); this function already stopped on anything
    that wasn't ``True``, so it was already correct once its input became
    honest.

    ``None`` now has TWO distinct sources, not one, and this function
    treats both identically (stop, don't bridge past):

    1. A ``v < 3`` record — predates the ``refusal`` field's existence.
    2. A ``v >= 3`` record whose verdict was simply never evaluated for that
       run (e.g. a wall-clock deadline trip via ``RunContext.
       stop_on_deadline``, which emits a summary before
       ``_run_finalize_phase`` -- where the verdict is computed -- ever
       runs) — see :func:`refusal_in_record`'s docstring for the concrete
       code path.

    This is where :func:`refusal_in_record`'s three-state design pays for
    itself regardless of which ``None`` source is in play: a naive
    two-state reader would either (a) treat an ambiguous record as "not a
    refusal" and silently truncate a real streak the moment it hits one, or
    (b) treat it as "was a refusal" and fabricate one that never happened.
    Both are wrong; stopping at the ambiguous record is the only honest
    answer — it under-reports a streak that truly extends past the
    ambiguous point, never over-reports one.
    """
    streak = 0
    for record in reversed(history):
        if refusal_in_record(record) is not True:
            break
        streak += 1
    return streak


def read_refusal_streak(
    *,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> "tuple[int, dict[str, Any] | None]":
    """:func:`refusal_streak` against the durable ledger, best-effort, paired
    with the most recent run's ``refusal`` detail dict.

    Mirrors every other convenience reader in this module's fail-open
    contract: a missing or corrupt ledger reads as "no history"
    (``(0, None)``), and nothing here may ever raise into a caller —
    ``status.py`` above all, which is documented read-only/side-effect-free
    (see its module docstring's factoring rule).

    Returns ``(streak, most_recent_refusal_detail)``: *streak* is
    :func:`refusal_streak`'s count; *most_recent_refusal_detail* is the
    newest record's ``refusal`` dict (``{"reason": ..., "files": 0}``) when
    ``streak > 0``, else ``None`` — so a single call gives a caller (e.g.
    ``status.format_status``) both "N consecutive refusals" and the reason
    to name, without a second ledger read.
    """
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        history = read_run_summary_ledger(target)
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: refusal streak read skipped: %s", exc)
        return (0, None)
    streak = refusal_streak(history)
    if streak <= 0 or not history:
        return (0, None)
    detail = history[-1].get(REFUSAL_FIELD)
    return (streak, detail if isinstance(detail, dict) else None)


# ---------------------------------------------------------------------------
# Processing-stall streaks (issue athenaeum#1295)
# ---------------------------------------------------------------------------
#
# ``starved_sources`` above (issue athenaeum#1291) counts SLOTS: a source with
# pending intake that got zero slots in the ``max_files`` window. That signal
# is blind by construction to a second, independent channel --
# ``round_robin_by_source`` guarantees a source a slot, it does not guarantee
# that slot is ever REACHED. The entity loop can stop part-way through an
# already-scheduled window on either ``max_runtime`` or ``max_api_calls``
# (both enforced downstream of window selection), and the athenaeum#1291
# interleaving only SOFTENS the odds of that landing on the same source every
# run -- it does not eliminate them. A source whose slots consistently fall
# just past the point a mid-window budget trip stops the loop gets a nonzero
# slot count and a clean ``starved_sources`` record, run after run, while
# processing nothing.
#
# This is deliberately a SEPARATE field, a separate WARNING prefix, and a
# separate streak from the athenaeum#1291 pair immediately above -- conflating
# "got no slots" with "got slots but never got run" would erase the exact
# distinction an operator needs (the former points at the scheduler /
# ``max_files`` sizing, the latter points at the per-run budget being too
# tight for the window it itself sized). Same "no new state file" shape as
# athenaeum#1291: the entity phase records this run's stalled sources on its
# profile segment (:data:`STALL_FIELD`), ``build_run_summary_ledger_record``
# copies every phase field into the durable JSONL verbatim, and the streak is
# "how many consecutive trailing records also name it" -- the same
# derivation :func:`starvation_streaks` uses, mirrored exactly.

#: Entity-phase profile field naming this run's zero-processed-despite-slots
#: sources, as one comma-joined token -- the athenaeum#1295 sibling of
#: :data:`STARVATION_FIELD`.
STALL_FIELD = "stalled"

#: Entity-phase profile fields for raw files set aside because they declare a format
#: version this build does not accept (athenaeum#3316): the count, and the
#: ``source/filename`` refs as one comma-joined token (whitespace and commas inside a
#: name rendered as ``_``). Both are omitted on a run that set nothing aside, so a
#: healthy line is unchanged; the durable ledger copies them verbatim.
UNSUPPORTED_FORMAT_FIELD = "unsupported_format"
UNSUPPORTED_FORMAT_FILES_FIELD = "unsupported_format_files"


def render_unsupported_format_fields(refs: "Iterable[str]") -> dict[str, Any]:
    """The profile fields naming *refs* (``{}`` when there are none)."""
    names = [re.sub(r"[\s,|]", "_", ref) for ref in refs]
    if not names:
        return {}
    return {
        UNSUPPORTED_FORMAT_FIELD: len(names),
        UNSUPPORTED_FORMAT_FILES_FIELD: ",".join(names),
    }

#: K in "K consecutive runs with pending intake, nonzero slots, and zero
#: files processed". Reuses :data:`STARVATION_STREAK_THRESHOLD` rather than
#: defining a separate magic number: the underlying question -- "is this a
#: one-off or a stall?" -- is identical in kind for both channels, and three
#: is the smallest streak that is unambiguously not a one-off for either. If
#: the two channels ever need to diverge (e.g. one proves noisier in
#: practice), split this into its own constant then, with the measurement
#: that justifies the new value.
STALL_STREAK_THRESHOLD = STARVATION_STREAK_THRESHOLD

#: Stable, greppable WARNING prefix -- distinct from
#: :data:`STARVATION_ALERT_PREFIX` so an operator's log sweep can tell "no
#: slots" apart from "slots but no progress" without parsing the message
#: body.
STALL_ALERT_PREFIX = "librarian-source-processing-stall"


def stalled_sources_in_record(record: dict[str, Any]) -> set[str] | None:
    """This run's zero-processed-despite-slots sources from one ledger *record*.

    Mirrors :func:`starved_sources_in_record` exactly, reading
    :data:`STALL_FIELD` instead of :data:`STARVATION_FIELD`. Returns ``None``
    for a record whose entity phase never ran (merge-only/cluster-only run,
    or an early deadline trip) -- distinct from ``set()`` ("the entity phase
    ran and nothing stalled") for the same reason :func:`starved_sources_in_record`
    draws that distinction: :func:`stall_streaks` must not let a run that
    could not possibly process anything break a streak.

    Issue athenaeum#2132: recognises the named-starved-phase shape as well as
    an absent segment, exactly as :func:`starved_sources_in_record` does --
    see that function's note for why reading a named-but-empty segment as
    ran-and-nothing-stalled would reset the streaks it is meant to measure.
    """
    phases = record.get("phases")
    if not isinstance(phases, dict):
        return None
    entity = phases.get("entity")
    if not isinstance(entity, dict):
        return None
    if entity.get("reason") == REASON_SKIPPED_DEADLINE:
        return None
    token = entity.get(STALL_FIELD)
    if not isinstance(token, str):
        # "render only when non-empty" convention (see the entity profile
        # segment in librarian.py) -- absence means an empty set, not None.
        return set()
    return {part.strip() for part in token.split(",") if part.strip()}


def stall_streaks(
    stalled_now: "Iterable[str]", history: "list[dict[str, Any]]"
) -> dict[str, int]:
    """Consecutive-run processing-stall streak per source, INCLUDING this run.

    Mirrors :func:`starvation_streaks` exactly, reading
    :func:`stalled_sources_in_record` instead of
    :func:`starved_sources_in_record`. *history* is oldest-first, read BEFORE
    this run's own record is appended.
    """
    prior = [
        stalled
        for stalled in (stalled_sources_in_record(rec) for rec in history)
        if stalled is not None
    ]
    streaks: dict[str, int] = {}
    for source in stalled_now:
        streak = 1
        for entry in reversed(prior):
            if source not in entry:
                break
            streak += 1
        streaks[source] = streak
    return streaks


def read_stall_streaks(
    stalled_now: "Iterable[str]",
    *,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> dict[str, int]:
    """:func:`stall_streaks` against the durable ledger. Best-effort.

    Mirrors :func:`read_starvation_streaks` exactly -- fail-open, and never
    raises into the run it is only observing.
    """
    sources = list(stalled_now)
    if not sources:
        return {}
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        history = read_run_summary_ledger(target)
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: stall history read skipped: %s", exc)
        history = []
    return stall_streaks(sources, history)


def stall_priority(history: "list[dict[str, Any]]") -> list[str]:
    """The processing-stall channel's contribution to the next run's turn order.

    Mirrors :func:`starvation_priority` exactly (see its docstring for why
    longest-streak-first ordering is load-bearing), but reads
    :func:`stalled_sources_in_record` instead of
    :func:`starved_sources_in_record` -- the previous run's sources that had
    pending intake, nonzero slots, and zero files processed, longest STALL
    streak first. Returns ``[]`` when the most recent entity run stalled
    nobody, or when there is no entity run to read.

    Used alone this would age a stalled source into the head exactly the way
    :func:`starvation_priority` ages a zero-slot source. See
    :func:`combined_starvation_priority` for how the two channels compose
    into the single list :func:`athenaeum.intake.round_robin_by_source`
    actually consumes.
    """
    index = None
    for i in range(len(history) - 1, -1, -1):
        if stalled_sources_in_record(history[i]) is not None:
            index = i
            break
    if index is None:
        return []
    previous = stalled_sources_in_record(history[index]) or set()
    if not previous:
        return []
    streaks = stall_streaks(previous, history[:index])
    return sorted(previous, key=lambda source: (-streaks[source], source))


def combined_starvation_priority(
    slot_priority: "list[str]", processing_stall_priority: "list[str]"
) -> list[str]:
    """Merge the slot-starvation and processing-stall priority heads (athenaeum#1295).

    The scheduler (:func:`athenaeum.intake.round_robin_by_source`) takes ONE
    ``priority_sources`` list. Two independent channels now want to age
    sources into its head -- :func:`starvation_priority` (zero slots) and
    :func:`stall_priority` (slots but zero processed) -- and they must
    combine deterministically without weakening either guarantee.

    The merge is: *slot_priority* first, in its own order, UNCHANGED; then
    any *processing_stall_priority* source not already present, appended
    after, also in its own order. Two things fall out of that shape:

    * The athenaeum#1291 AC1 bound is untouched. Every slot-starved source
      keeps EXACTLY the rank and position :func:`starvation_priority` alone
      would have given it -- prepending nothing before it and never
      reordering it -- so the existing ``ceil(n_sources / limit)`` proof
      does not need to be redone.
    * A processing-stalled source that is not also slot-starved still ages
      ahead of plain discovery order (the whole point of Plan step 3 -- the
      signal is diagnostic only until something reads it back into the
      schedule), just behind whatever the slot channel already prioritised
      this run. A source named by BOTH channels is deduplicated to its
      (earlier, slot-channel) position rather than appearing twice.

    Deterministic given deterministic inputs: no set iteration, ``dict.
    fromkeys`` preserves first-seen order exactly like
    :func:`athenaeum.intake.round_robin_by_source`'s own ``head``
    de-duplication.
    """
    return list(dict.fromkeys([*slot_priority, *processing_stall_priority]))


def read_combined_starvation_priority(
    *,
    cache_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> list[str]:
    """:func:`combined_starvation_priority` against the durable ledger. Best-effort.

    This is what the librarian actually passes to ``round_robin_by_source``
    as ``priority_sources`` -- the single call site that folds both the
    athenaeum#1291 slot-starvation channel and the athenaeum#1295
    processing-stall channel into one turn-order head. Reads the ledger
    exactly once (both :func:`starvation_priority` and :func:`stall_priority`
    are pure functions over the same *history* list) and fails open to
    ``[]`` -- plain discovery-order turns -- like every other read in this
    module.
    """
    try:
        target = (
            ledger_path
            if ledger_path is not None
            else default_run_summary_ledger_path(cache_dir)
        )
        history = read_run_summary_ledger(target)
        return combined_starvation_priority(
            starvation_priority(history), stall_priority(history)
        )
    except Exception as exc:  # noqa: BLE001 — observability must never raise
        log.debug("run-summary: combined starvation priority read skipped: %s", exc)
        return []
