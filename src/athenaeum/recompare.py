# SPDX-License-Identifier: Apache-2.0
"""Re-run the five-verdict comparator over the pending merge queue (athenaeum#715).

The last acceptance criterion of athenaeum#715's comparator work: "Once the
comparator is live, re-run it over the existing pending merge proposals and
record a verdict per proposal in the ledger. Until this re-run happens, those
proposals stay pending: do not approve, reject, or archive any of them by
hand."

That sentence is the whole design brief, and it has three sharp edges.

**1. This module NEVER applies a merge. There is no apply path to reach.**
``apply=True`` means exactly one thing: verdicts are WRITTEN TO THE LEDGER
(:mod:`athenaeum.verdicts`) instead of only being printed. It does not
approve, reject, archive, or otherwise mutate ``_pending_merges.md`` — this
module never opens that file for writing at all. :func:`can_auto_apply` is
the executable form of that guarantee and returns ``False`` unconditionally;
:func:`recompare_pending_merges` has no branch that consults it hoping for a
``True``. The queue drains by a human reading verdicts, not by this command.

**2. The PII-hazard proposals can never be approved by this re-run.** athenaeum#715
requires that the proposals flagged as PII hazards "must never be approved —
not by this re-run, not by auto-apply, not by agent triage ... If the re-run's
verdict for either is ``duplicate``, it still routes to a human."
:func:`identify_pii_hazards` finds them BEFORE any comparison runs, using the
signals that already exist in this repo rather than a new classifier:
:func:`athenaeum.contact_patterns.is_pii_flagged` on each source's frontmatter, plus
inline-contact detection on the body. Every hazardous proposal is routed
:data:`ROUTE_HUMAN` regardless of its verdict, and is never ledgered — which
is belt and braces, because :func:`athenaeum.comparator.record_comparison`
independently refuses an erasure-class pair on the same signal.

**3. Similarity does not decide anything here.** The stored
``**Confidence**:`` line on every existing block is read only to be REPORTED
alongside the new verdict, so an operator can see what the old path thought
next to what the comparator decided. It is never an input to a verdict, never
a threshold, and never a route. athenaeum#715: "Similarity is never a verdict
input and never a confidence."

**Aggregation.** A pending proposal is a CLUSTER (2..N sources); the
comparator is PAIRWISE. So each proposal decomposes into its source pairs,
every pair gets its own ledgered verdict, and the proposal's reported
aggregate is derived deterministically by :func:`aggregate_verdict` — with a
MIXED cluster (some pairs duplicate, others not) reported as
``underdetermined`` rather than forced into a single answer, because a cluster
that is only partly duplicative is precisely the over-clustering failure
athenaeum#658 D1 describes and it needs a human, not a verdict.

Layering: L4. Reads the pending-merge sidecar and the corpus, calls the
comparator, writes only to the verdict ledger. The CLI wrapper lives in
:mod:`athenaeum._cmd_merges` (``athenaeum decisions recompare``).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.comparator import (
    VERDICT_CONTRADICTION,
    VERDICT_DISTINCT,
    VERDICT_DUPLICATE,
    VERDICT_SPECIALIZATION,
    VERDICT_UNDERDETERMINED,
    ComparatorPage,
    begin_content_relation_unavailable_tracking,
    flush_content_relation_unavailable_warning,
    page_from_path,
    record_comparison,
)
from athenaeum.config import (
    resolve_pii_hazard_classifier_interpreter,
    resolve_pii_hazard_classifier_mode,
    resolve_pii_hazard_classifier_timeout_secs,
    resolve_pii_hazard_classifier_weights_path,
)
from athenaeum.contact_patterns import (
    find_inline_emails,
    is_pii_flagged,
)
from athenaeum.dimensions import DEFAULT_REGISTRY, DimensionRegistry
from athenaeum.models import TokenUsage, parse_frontmatter
from athenaeum.pending_merges import (
    PendingMerge,
    _is_file,
    _read_text,
    parse_pending_merges,
)
from athenaeum.pii import (
    PII_ALLOWLIST_FILENAME,
    PiiAllowlistEntry,
    allowlist_matches,
    coerce_pii_allowlist,
    find_inline_phones,
    load_pii_allowlist,
)
from athenaeum.pii_hazard_classifier import (
    MODE_PREFILTER,
    RECOGNIZER_EMAIL,
    RECOGNIZER_PHONE,
    SCORING_MODES,
    ShadowCollector,
    format_prefilter_summary,
    prefilter_cleared_tokens,
    run_shadow_scoring,
    summarize_prefilter,
)
from athenaeum.pii_verdicts import load_is_pii_values, load_not_pii_allowlist
from athenaeum.storage import BackendKeyError, local
from athenaeum.verdicts import LedgerIndex

if TYPE_CHECKING:  # pragma: no cover - typing only
    from athenaeum.provider import LLMBackend
    from athenaeum.storage import RunLock, StorageFacade

log = logging.getLogger(__name__)

__all__ = [
    "MAX_PAIRS_PER_PROPOSAL",
    "ROUTE_HUMAN",
    "ROUTE_LEDGER",
    "ProposalRecompare",
    "RecompareResult",
    "aggregate_verdict",
    "can_auto_apply",
    "identify_pii_hazards",
    "recompare_pending_merges",
    "resolve_source_path",
]

#: Route for anything a human must see before it moves. Every PII-hazard
#: proposal takes this route no matter what verdict the comparator reached.
ROUTE_HUMAN = "human"

#: Route for an ordinary proposal whose pair verdicts were ledgered.
ROUTE_LEDGER = "ledger"

#: Hard cap on pairwise comparisons spent on any ONE proposal. A degenerate
#: over-cluster (athenaeum#658 D1 found one with ~1,900 sources) would otherwise
#: be O(n^2) LLM calls on its own. Anything past the cap is COUNTED and
#: reported in ``notes`` -- never silently dropped.
MAX_PAIRS_PER_PROPOSAL = 45


@dataclass(frozen=True)
class ProposalRecompare:
    """One pending proposal's re-run outcome."""

    proposal_id: str
    merge_target_name: str
    sources: list[str]
    pii_hazard: bool
    pii_hazard_reasons: list[str]
    pair_verdicts: dict[str, str | None]
    aggregate: str | None
    route: str
    stored_confidence: float
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RecompareResult:
    """The whole re-run."""

    applied: bool
    total: int
    compared: int
    skipped_fresh: int
    skipped_missing_source: int
    pii_hazard_ids: list[str]
    proposals: list[ProposalRecompare] = field(default_factory=list)
    #: Issue athenaeum#2080: pairs whose memoized Gate-1 ``distinct`` verdict
    #: was decided by the prose-scope defect and so was re-decided this run
    #: (``--apply`` only; a dry run never consults the memo). Already counted
    #: in ``compared``.
    reopened_legacy_scope: int = 0
    #: athenaeum#4226: pairs left for the wiki pass, which bounds them: a decided
    #: pair whose pages changed, or the second try of an unshown conflict.
    skipped_waiting: int = 0
    #: Pairs set aside because neither try stated its claims; no call is made.
    skipped_unstated: int = 0


def can_auto_apply(proposal: ProposalRecompare) -> bool:
    """Always ``False``. This is an assertion, not a policy hook.

    athenaeum#715 requires that the PII-hazard proposals "cannot reach an
    auto-apply path", and the safest way to guarantee that for them is for
    there to be no auto-apply path for ANY proposal in this module. This
    function exists so that guarantee is executable and testable rather than
    merely documented: a future edit that introduces an apply path has to
    change this function, and the test that pins it to ``False`` for a
    ``duplicate``-verdict PII-hazard proposal will fail loudly.
    """
    return False


def resolve_source_path(
    source: str,
    store: StorageFacade,
) -> Path | None:
    """Resolve one ``**Sources**:`` entry to a readable path under the store's wiki.

    Existing blocks store ABSOLUTE paths from the machine that wrote them
    (``/Users/<someone>/knowledge/wiki/<file>.md``), which do not resolve on
    any other machine or against a scratch store. Resolution order: the path
    as given if it exists, else its basename under the store's wiki. Returns
    ``None`` when neither exists -- the caller counts that rather than
    guessing at a rename.
    """
    wiki_path = store.directory("wiki")
    candidate = Path(source)
    if candidate.is_absolute() and _is_file(candidate):
        return candidate
    basename = wiki_path / candidate.name
    if _is_file(basename):
        return basename
    relative = wiki_path / source
    if _is_file(relative):
        return relative
    return None


def identify_pii_hazards(
    paths: list[Path],
    *,
    allowlist: Mapping[str, str] | Iterable[PiiAllowlistEntry] | None = None,
    classifier_collector: "ShadowCollector | None" = None,
    is_pii_values: frozenset[str] | None = None,
    cleared_tokens: frozenset[tuple[str, str]] | None = None,
) -> list[str]:
    """Return human-readable reasons this proposal is a PII hazard, or ``[]``.

    Run BEFORE any comparison, per athenaeum#715 ("Identify them before the
    re-run"). Uses only signals that already exist in this repo:

    - :func:`athenaeum.contact_patterns.is_pii_flagged` -- the ``pii:`` frontmatter flag
      every corpus consumer already honours, including the verdict ledger's
      own erasure-class refusal.
    - :func:`athenaeum.contact_patterns.find_inline_emails` /
      :func:`athenaeum.pii.find_inline_phones` -- inline contact data in the
      body, which is the shape that makes a fold irreversible in a way a
      later erasure request cannot undo.

    *allowlist* (issue athenaeum#2006, widened to pattern entries by issue
    athenaeum#2042) accepts either calling convention: the original
    ``{value: reason}`` mapping, or the full entry list
    :func:`athenaeum.pii.load_pii_allowlist` returns (exact AND ``pattern``
    entries, issue athenaeum#2007) — :func:`athenaeum.pii.coerce_pii_allowlist`
    normalizes whichever shape was passed. A detected email/phone token
    matching an exact-``value`` entry, or matching a ``pattern`` entry via
    ``re.fullmatch`` against the whole token, was already operator-adjudicated
    as "not a way to contact a specific human" and is excluded from the
    hazard count via the shared :func:`athenaeum.pii.allowlist_matches`; the
    ``pii:`` frontmatter flag is NOT consulted against the allowlist (a flag
    the operator set stays a hazard signal regardless). Omitting *allowlist*
    preserves this function's pre-athenaeum#2006 behaviour exactly.

    *classifier_collector* (issue athenaeum#2063, shadow mode only) is an
    optional :class:`athenaeum.pii_hazard_classifier.ShadowCollector` this
    function FEEDS but never scores -- scoring happens once, after the
    whole recompare loop, in :func:`recompare_pending_merges`, so a single
    command invocation launches the Maya worker at most once rather than
    once per proposal. Omitting it (the default) is byte-identical to this
    function's pre-athenaeum#2063 behaviour: nothing new is called, nothing
    new runs. *is_pii_values*, when given alongside the collector, excludes
    any token already carrying a sticky off-corpus "is PII" verdict from
    being collected (counted in ``classifier_collector.n_skipped_is_pii``
    instead) -- operator authority is always read before the model.

    *cleared_tokens* (issue athenaeum#2064, ``prefilter`` mode only) is the
    set of ``(recognizer, token)`` keys the model has already cleared --
    computed once, before this loop, by
    :func:`athenaeum.pii_hazard_classifier.prefilter_cleared_tokens`. A
    cleared token is dropped before the hazard reason is written, so a
    proposal whose ONLY hazard was a cleared identifier-shaped phone run
    stops being a hazard and is compared and ledgered like any other.
    Omitting it (the default) is byte-identical to this function's
    pre-athenaeum#2064 behaviour.

    A reason names the file, so the operator can go and look.
    """
    entries = coerce_pii_allowlist(allowlist)
    reasons: list[str] = []
    for path in paths:
        try:
            text = _read_text(path)
        except (OSError, local.LocalRefusal, BackendKeyError) as exc:  # pragma: no cover
            reasons.append(f"{path.name}: unreadable ({exc})")
            continue
        meta, body = parse_frontmatter(text)
        if is_pii_flagged(meta):
            reasons.append(f"{path.name}: pii: frontmatter flag")
        emails = [e for e in find_inline_emails(body) if not allowlist_matches(e, entries)]
        if cleared_tokens:
            # Email is never cleared (athenaeum#2064's operator ruling), so
            # this filter can only ever be a no-op on the email axis -- it
            # is applied symmetrically so the ONE set is the single source
            # of truth about what was cleared, rather than two axes with
            # two different rules written in two places.
            emails = [e for e in emails if (RECOGNIZER_EMAIL, e) not in cleared_tokens]
        if emails:
            reasons.append(f"{path.name}: {len(emails)} inline email address(es)")
        phones = [p for p in find_inline_phones(body) if not allowlist_matches(p, entries)]
        if cleared_tokens:
            phones = [p for p in phones if (RECOGNIZER_PHONE, p) not in cleared_tokens]
        if phones:
            reasons.append(f"{path.name}: {len(phones)} inline phone number(s)")
        if classifier_collector is not None:
            for email in emails:
                if is_pii_values is not None and email in is_pii_values:
                    classifier_collector.n_skipped_is_pii += 1
                    continue
                classifier_collector.add(RECOGNIZER_EMAIL, email)
            for phone in phones:
                if is_pii_values is not None and phone in is_pii_values:
                    classifier_collector.n_skipped_is_pii += 1
                    continue
                classifier_collector.add(RECOGNIZER_PHONE, phone)
    return reasons


def aggregate_verdict(pair_verdicts: dict[str, str | None]) -> str | None:
    """Reduce a cluster's pair verdicts to ONE reported aggregate, deterministically.

    Precedence, most-serious first, and each rule stated as the reason it
    exists:

    1. Any ``contradiction`` -> ``contradiction``. One conflicting pair makes
       the whole cluster unmergeable; nothing later can outvote it.
    2. Any ``underdetermined`` -> ``underdetermined``. A missing coordinate
       somewhere in the cluster means the cluster is not decided.
    3. All decided pairs ``duplicate`` -> ``duplicate``. The only route to a
       fold proposal.
    4. Any ``specialization`` -> ``specialization``. A general/specific
       relation inside the cluster is a ``refines:`` relationship, not a fold.
    5. All decided pairs ``distinct`` -> ``distinct``.
    6. No pair decided at all -> ``None`` (Gate 2 was unavailable throughout).
    7. Anything else -- a MIXED cluster, some pairs duplicate and some not --
       -> ``underdetermined``. This is deliberately not forced into a single
       answer: a partly-duplicative cluster is exactly athenaeum#658 D1's
       over-clustering failure, and it needs a human to split it, not a
       verdict that flattens it.
    """
    decided = [v for v in pair_verdicts.values() if v is not None]
    if not decided:
        return None
    unique = set(decided)
    if VERDICT_CONTRADICTION in unique:
        return VERDICT_CONTRADICTION
    if VERDICT_UNDERDETERMINED in unique:
        return VERDICT_UNDERDETERMINED
    if unique == {VERDICT_DUPLICATE}:
        return VERDICT_DUPLICATE
    if VERDICT_SPECIALIZATION in unique:
        return VERDICT_SPECIALIZATION
    if unique == {VERDICT_DISTINCT}:
        return VERDICT_DISTINCT
    return VERDICT_UNDERDETERMINED


def _pair_key(page_a: ComparatorPage, page_b: ComparatorPage) -> str:
    return "|".join(sorted((page_a.id, page_b.id)))


def recompare_pending_merges(
    store: StorageFacade,
    *,
    merges_path: Path | None = None,
    config: dict[str, Any] | None = None,
    client: "LLMBackend | None" = None,
    registry: DimensionRegistry = DEFAULT_REGISTRY,
    usage: TokenUsage | None = None,
    apply: bool = False,
    limit: int | None = None,
    lock: "RunLock | None" = None,
    now: datetime | None = None,
) -> RecompareResult:
    """Re-run the comparator over every UNRESOLVED pending merge proposal.

    *apply* controls one thing and one thing only: whether pair verdicts are
    appended to the verdict ledger. Dry-run (the default, mirroring
    ``athenaeum decisions revalidate``'s shape) still performs the comparisons
    and reports what it would record. ``_pending_merges.md`` is never written
    by either mode -- see the module docstring.

    *lock* is required when *apply* is true (every
    :mod:`athenaeum.verdicts` mutator demands an already-acquired
    :class:`~athenaeum.storage.runlock.RunLock`); passing ``apply=True`` without one
    raises :class:`ValueError` rather than half-running.
    """
    wiki_path = store.directory("wiki")
    if apply and lock is None:
        raise ValueError(
            "recompare_pending_merges(apply=True) requires an acquired RunLock -- "
            "every athenaeum.verdicts mutator is single-appender by contract"
        )

    merges_path = merges_path or (wiki_path / "_pending_merges.md")
    # Loaded once per run (issue athenaeum#2006), same path resolution and reader
    # `lint-pii`/`migrate-pii` use (`athenaeum.pii.load_pii_allowlist`), so this
    # re-run can never disagree with the corpus lint about which value is
    # already operator-adjudicated as "not a way to contact a specific
    # human". A missing or malformed allowlist degrades to "nothing
    # adjudicated" (fails toward MORE hazards flagged, never fewer).
    allowlist_entries, _allowlist_errors = load_pii_allowlist(wiki_path / PII_ALLOWLIST_FILENAME)
    # Issue athenaeum#2042: the full entry list is passed through unchanged --
    # exact AND `pattern` entries (issue athenaeum#2007) -- so
    # identify_pii_hazards() honours a pattern-adjudicated value too, via the
    # shared athenaeum.pii.allowlist_matches. Previously flattened to
    # `{value: reason}` here, which silently dropped every pattern entry
    # before the hazard check ever saw it.
    allowlist: list[PiiAllowlistEntry] = list(allowlist_entries)
    existing_values = {e.value for e in allowlist_entries if e.value is not None}
    # Issue athenaeum#689 AC3/AC4: a value with a sticky "not PII" verdict in
    # the athenaeum#712 ledger is merged into the SAME allowlist entries
    # identify_pii_hazards() already consults -- no second hazard-exclusion
    # path. The YAML allowlist (the operator's own explicit artifact) wins
    # on any value present in both.
    for value, reason in load_not_pii_allowlist(store).items():
        if value not in existing_values:
            allowlist.append(PiiAllowlistEntry(value=value, reason=reason))
    all_proposals: list[PendingMerge] = parse_pending_merges(merges_path)
    unresolved = [p for p in all_proposals if not p.resolved]
    if limit is not None and limit > 0:
        unresolved = unresolved[:limit]

    # Issue athenaeum#2063 (Vitruvius design): mode "shadow" scores the
    # post-allowlist hazard tokens this loop finds -- once, after the loop,
    # not once per proposal. Mode "none" (default) resolves no is-PII
    # ledger and builds no collector contents, matching this function's
    # byte-identical-by-default contract.
    hazard_mode = resolve_pii_hazard_classifier_mode(config)
    classifier_collector: ShadowCollector | None = None
    is_pii_values: frozenset[str] | None = None
    cleared_tokens: frozenset[tuple[str, str]] | None = None
    if hazard_mode in SCORING_MODES:
        classifier_collector = ShadowCollector(surface="recompare")
        is_pii_values = load_is_pii_values(store, config=config)
    if hazard_mode == MODE_PREFILTER:
        # Issue athenaeum#2064: here the model's verdict decides the ROUTE,
        # and the route is decided inside the loop below -- so the batch has
        # to be scored BEFORE that loop, not after it like shadow mode. One
        # extra read-only pass over the same source files collects the
        # tokens; it resolves paths exactly as the loop does but touches no
        # counter, so `skipped_missing` is still counted once, by the loop.
        # The single-batch-per-invocation contract is preserved: the worker
        # is still launched at most once.
        assert classifier_collector is not None
        for proposal in unresolved:
            prepass_paths = [
                resolved
                for resolved in (
                    resolve_source_path(source, store) for source in proposal.sources
                )
                if resolved is not None
            ]
            identify_pii_hazards(
                prepass_paths,
                allowlist=allowlist,
                classifier_collector=classifier_collector,
                is_pii_values=is_pii_values,
            )
        prefilter_p_yes = run_shadow_scoring(
            classifier_collector,
            mode=hazard_mode,
            weights_path=resolve_pii_hazard_classifier_weights_path(config),
            interpreter=resolve_pii_hazard_classifier_interpreter(config),
            timeout_secs=resolve_pii_hazard_classifier_timeout_secs(config),
        )
        cleared_tokens = prefilter_cleared_tokens(prefilter_p_yes)
        print(
            format_prefilter_summary(summarize_prefilter(prefilter_p_yes)),
            file=sys.stderr,
        )
        # Scored already: the loop below must not re-feed this collector,
        # and the post-loop scoring call is shadow mode's alone.
        classifier_collector = None

    results: list[ProposalRecompare] = []
    ledger = LedgerIndex(store) if apply else None
    compared = 0
    skipped_fresh = 0
    skipped_missing = 0
    skipped_waiting = 0
    skipped_unstated = 0
    reopened_legacy_scope = 0

    # Issue athenaeum#1245 (QA review finding 2): reset this pass's own
    # content_relation-unavailable count/latch before the loop starts, so this
    # pass reports its OWN occurrences even if an earlier pass already flushed
    # in this same process.
    begin_content_relation_unavailable_tracking()
    try:
        for proposal in unresolved:
            # Issue athenaeum#1230: an --apply recompare over a large backlog is a
            # per-PAIR LLM classify loop (up to MAX_PAIRS_PER_PROPOSAL pairs per
            # proposal, no cap on the number of proposals) with the SAME shape as
            # the ingest-path gap this issue fixes elsewhere — the run lock this
            # function was already handed (for the verdict-ledger single-appender
            # contract) is never refreshed, so its heartbeat age grows with total
            # wall time. Tick it once per proposal (not per pair — cheap enough
            # that no separate interval/throttle is worth the complexity here).
            if apply and lock is not None:
                lock.heartbeat()
            notes: list[str] = []
            paths: list[Path] = []
            for source in proposal.sources:
                resolved = resolve_source_path(source, store)
                if resolved is None:
                    skipped_missing += 1
                    notes.append(f"source not found: {source}")
                    continue
                paths.append(resolved)

            hazard_reasons = identify_pii_hazards(
                paths,
                allowlist=allowlist,
                classifier_collector=classifier_collector,
                is_pii_values=is_pii_values,
                cleared_tokens=cleared_tokens,
            )
            is_hazard = bool(hazard_reasons)

            pair_verdicts: dict[str, str | None] = {}
            if len(paths) < 2:
                notes.append("fewer than two readable sources -- nothing to compare")
            elif is_hazard:
                # athenaeum#715: never approved, never auto-applied, and not
                # ledgered either -- record_comparison would refuse the pair on
                # the same signal, so spending an LLM call to be refused is pure
                # cost. The proposal is reported and routed to a human.
                notes.append("PII hazard -- not compared, routed to a human")
            else:
                pages = [page_from_path(path) for path in paths]
                pairs = list(combinations(pages, 2))
                if len(pairs) > MAX_PAIRS_PER_PROPOSAL:
                    notes.append(
                        f"{len(pairs) - MAX_PAIRS_PER_PROPOSAL} of {len(pairs)} pairs "
                        f"skipped over the {MAX_PAIRS_PER_PROPOSAL}-pair cap"
                    )
                    pairs = pairs[:MAX_PAIRS_PER_PROPOSAL]
                for page_a, page_b in pairs:
                    key = _pair_key(page_a, page_b)
                    if apply and lock is not None:
                        outcome = record_comparison(
                            store,
                            page_a,
                            page_b,
                            client=client,
                            config=config,
                            usage=usage,
                            lock=lock,
                            registry=registry,
                            may_reopen_changed=False,
                            may_retry_unshown=False,
                            index=ledger,
                        )
                        if outcome.get("skipped") == "fresh":
                            skipped_fresh += 1
                        elif outcome.get("skipped") == "waiting":
                            skipped_waiting += 1
                        elif outcome.get("skipped") == "unstated":
                            skipped_unstated += 1
                        else:
                            compared += 1
                            if outcome.get("reopened"):
                                reopened_legacy_scope += 1
                        pair_verdicts[key] = outcome.get("verdict")
                    else:
                        from athenaeum.comparator import compare_pages

                        dry = compare_pages(
                            page_a,
                            page_b,
                            client=client,
                            config=config,
                            usage=usage,
                            registry=registry,
                        )
                        compared += 1
                        pair_verdicts[key] = dry.verdict

            aggregate = aggregate_verdict(pair_verdicts)
            # athenaeum#715: "If the re-run's verdict for either is `duplicate`, it
            # still routes to a human." That is unconditional here rather than a
            # branch on the verdict: a hazardous proposal is never compared at
            # all, so its aggregate is always None and there is no duplicate
            # verdict to special-case. Routing is decided by the hazard alone.
            route = ROUTE_HUMAN if is_hazard else ROUTE_LEDGER
            results.append(
                ProposalRecompare(
                    proposal_id=proposal.id,
                    merge_target_name=proposal.merge_target_name,
                    sources=list(proposal.sources),
                    pii_hazard=is_hazard,
                    pii_hazard_reasons=hazard_reasons,
                    pair_verdicts=pair_verdicts,
                    aggregate=aggregate,
                    route=route,
                    stored_confidence=proposal.confidence,
                    notes=notes,
                )
            )
    finally:
        # Issue athenaeum#1245 (QA review finding 1): in a `finally` so a
        # mid-loop exception (e.g. record_comparison's ledger I/O) still gets a
        # summary WARNING of whatever this partial pass accumulated, instead of
        # silently discarding the count along with the exception.
        flush_content_relation_unavailable_warning()

    if classifier_collector is not None:
        run_shadow_scoring(
            classifier_collector,
            mode=hazard_mode,
            weights_path=resolve_pii_hazard_classifier_weights_path(config),
            interpreter=resolve_pii_hazard_classifier_interpreter(config),
            timeout_secs=resolve_pii_hazard_classifier_timeout_secs(config),
        )

    return RecompareResult(
        applied=apply,
        total=len(unresolved),
        compared=compared,
        skipped_fresh=skipped_fresh,
        skipped_waiting=skipped_waiting,
        skipped_unstated=skipped_unstated,
        skipped_missing_source=skipped_missing,
        pii_hazard_ids=[r.proposal_id for r in results if r.pii_hazard],
        proposals=results,
        reopened_legacy_scope=reopened_legacy_scope,
    )
