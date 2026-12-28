# SPDX-License-Identifier: Apache-2.0
"""Agent triage lane over the unified decision queue (issue athenaeum#1995).

Child of athenaeum#717 (unified decision queue), slice (e) of the
hestia-lanes-agent 2026-10-06 "what remains" survey on athenaeum#717 (AC
group 5, "Agent triage, honestly scoped"). :mod:`athenaeum.decisions`
already joins every human-decision surface into one queue;
:mod:`athenaeum.decision_framing` already frames
each item with a ``routing`` tag (:data:`athenaeum.decision_framing.
ROUTING_AUTHORITY` vs :data:`~athenaeum.decision_framing.ROUTING_COMPETENCE`)
and a published ``response_schema``. This module is the first thing that
actually ACTS on that queue on an operator's behalf: :func:`run_triage`
walks every pending item and, for each one, does exactly one of two things —

1. **Authority items are PREPARED, never answered.** Routing is permission,
   not knowledge (:mod:`athenaeum.decision_framing`'s own framing) — a
   ``confirmation``/``retraction``/``quarantine``/``proposed-rule`` item (or
   anything this module does not recognize) always passes to the human with
   its already-framed ``proposed_default``/``escalation_rationale`` intact.
   Nothing here ever submits an answer for one. This is a safety property,
   not a nicety — see ``tests/test_triage.py``'s
   ``TestAuthorityNeverAutoAnswered`` for the explicit boundary test,
   including under prompt-injection pressure (an adversarial payload in the
   item's own context must not move this gate at all, because the gate
   never reads untrusted content in the first place — see "Prompt-injection
   hardening" below).
2. **Competence items are offered to a pluggable researcher.** Only
   ``question``/``coordinate``-type items are offered (see "Why only these
   two types" below). A :data:`TriageResearcher` callable either resolves
   the item (returns a :class:`TriageResolution`) or declines (returns
   ``None``, or a :class:`TriageDecline`, see below). A resolved item is submitted
   through :func:`submit_answer` —
   the SAME validate-then-write sequence :mod:`athenaeum._cmd_decisions`'s
   ``answer`` subcommand uses (:func:`athenaeum.decision_framing.answerable_as`,
   :func:`~athenaeum.decision_framing.validate_answer`,
   :func:`athenaeum.decision_answers.write_decision_answer`) — never a
   parallel write path. A declined item is left exactly where it already
   was; the next ``athenaeum ingest-answers`` tick and the budget ledger
   (:mod:`athenaeum.decision_budget`) do not even know triage looked at it.

**The third outcome: a recommendation (athenaeum#4155).** A researcher may
also return a :class:`TriageRecommendation`: a suggested answer with a
confidence band, a rationale, quotes and the pages it rests on. Nothing is
submitted. It is stored in the item's presentation (so ``decisions list`` and
``decisions review`` show it) and appended to
``_triage_recommendations.jsonl``; see :mod:`athenaeum.triage_recommendations`.
It is written once per item state and basis page content, is withdrawn on the
next pass when the item or a basis page changes, and is skipped while an answer
that could still apply is on disk, because storing it changes the item's
fingerprint. Quotes are stored as locators, never as text.

**A decline is remembered (athenaeum#4353).** A researcher may return a
:class:`TriageDecline` (a reason code and the pages it read). It is appended to
the same ledger, shown nowhere, and the item counts as escalated. ``None``
stores nothing. A stored row, either kind, is reused only while the item state,
its basis pages and the researcher's ``version`` attribute are unchanged; a
researcher without one has the empty version. Each row also records the item's
kind and answer class (:mod:`athenaeum.triage_kinds`). One pass lists the
pages and reads the ledger a fixed number of times.

**Limits (athenaeum#4355).** A researcher may raise
:class:`~athenaeum.triage_recommendations.TriageNotReached` (nothing is stored,
and the next pass reads the item),
:class:`~athenaeum.triage_recommendations.TriageReadFailed` (a failure of that
item only) or, in a preview,
:class:`~athenaeum.triage_recommendations.TriageWouldRead`.

**Settling without a person (athenaeum#4361).** With a kind listed in
``triage.auto_settle``, a recommendation of the page reader is submitted by
:class:`_Settling` when every condition of :mod:`athenaeum.triage_gate` holds
for that item at that moment; otherwise it is stored as usual. The list is empty
by default. A :class:`TriageResolution` passes the same check, whoever returns
it, except one that :func:`coordinate_request_researcher` gives for the item as
well: that one only repeats values the pages already carry, and is asked again
here, so that no other researcher can pass itself off as it.

**What is never answered.** ``run_triage`` submits no answer for a ``question``
whose ``conflict_type`` is ``duplicate`` (a fold). For a ``merge`` item it submits
``approve`` only, under the conditions above and
:func:`athenaeum.triage_merge_safety.settle_refusal` (athenaeum#4362); a rejection
or any other answer to one stays a recommendation. This says nothing about what an
answer it does submit leads to: a ``coordinate`` answer re-runs the comparator, and a widen answer
completes a fold a human had already approved.

**Why only `question`/`coordinate` are answered, and why the shipped
researcher only ever resolves the latter.** ``merge`` and ``audit`` are also
competence-routed and answerable, but both are deliberately EXCLUDED from
absorption:

- ``merge`` — a :class:`TriageResolution` of one is refused; the approval of a
  small merge above is the only exception. Answering approve/reject on a merge
  proposal IS re-judging the comparator's verdict, which this issue's "Out of scope" section
  rules out explicitly ("triage only answers framed decisions, it never
  re-judges a verdict").
- ``audit`` — an audit item IS the calibration measurement surface itself
  (:mod:`athenaeum.calibration`'s sampled T1/T2 review). Auto-answering a
  sample would corrupt the very signal it exists to produce.

``question`` (a detector- or agent-raised free-text escalation) and
``coordinate`` (issue athenaeum#1993's structured "supply a separator-
dimension coordinate" item, split out of the generic ``question`` type
after this module first shipped — see "Catch-up note" below) are both
left in :data:`RESEARCHABLE_DECISION_TYPES` because both are, in
principle, things a research step could resolve. The SHIPPED default
researcher (:func:`coordinate_request_researcher`) only ever resolves
``coordinate`` items: a ``question``'s payload is free text with no
structural contract a deterministic reader can safely act on, so the
default researcher declines every ``question`` item unconditionally. The
type stays in the researchable set anyway — a future, more capable
researcher plugged in via :data:`TriageResearcher` is free to attempt one;
nothing about this module's routing/sampling mechanics needs to change for
that to happen.

**The default researcher (:func:`coordinate_request_researcher`) is
deterministic — no LLM call, and it never reads a page BODY at all.** A
``coordinate`` item names one or more pairs and, per pair, one or more
separator dimensions the comparator could not resolve
(:func:`athenaeum.verdict_effects.build_coordinate_request` /
:func:`~athenaeum.verdict_effects.queue_coordinate_batch`) — structurally
recovered via ``item["payload"]["members"]``
(:func:`athenaeum.decisions.coordinate_to_decision`), never re-parsed from
free text. For each named pair/dimension, this researcher reads BOTH
sides' CURRENT frontmatter coordinate value
(:func:`athenaeum.dimensions.coordinate_value` — the exact raw-value
reader :func:`athenaeum.merge_resolution.write_coordinate` round-trips
against). If every named dimension already has a value on BOTH named
pages, it resupplies those same, already-asserted values back through
:func:`submit_answer`'s ``coordinate`` applier
(:mod:`athenaeum.decision_answers`'s ``_apply_coordinate_answer``, issue
athenaeum#1993) — which writes them (a no-op when they already match) and
mechanically re-compares the pair via the REAL comparator entry point
(:func:`athenaeum.comparator.record_comparison`), never a second,
ad hoc judgement this module invents. This is "research" in the sense the
issue's examples describe ("answerable from provenance/... session
context"): reading what the corpus itself already asserts and routing it
through the designated channel — not forming a new editorial opinion, and
not fabricating a value nothing on disk supports. If ANY named dimension
is missing a value on EITHER side of ANY named pair, the WHOLE item is
left for the human — never a partial answer (a partial coordinate answer
still flips the item "answered" per the applier's own contract, so
submitting one half of what's needed would silently drop the other half
of the question; see ``tests/test_coordinate_answer_loop.py``'s
``test_partial_answer_defers_to_the_next_llm_backed_pass`` for that
applier-level behavior this researcher deliberately never triggers).

Because this researcher never touches ``body`` at all — only a page's
parsed frontmatter mapping — there is no untrusted-prose surface inside
it for a prompt-injection payload to land on in the first place; see
"Prompt-injection hardening" below for how this is actually proven, not
just asserted.

The underlying athenaeum#1993 applier reads the answer record's answerer
kind, so the verdict ledger of a ``coordinate`` resolution submitted here
records ``agent:<ref>`` under an ``agent-batch:<decision_id>`` authority
basis, never a human one (athenaeum#4194).

**No model call in this module.** The researcher that reads pages with a model
is :mod:`athenaeum.triage_researcher` (athenaeum#4355), plugged in through
:data:`TriageResearcher`. It asks the default researcher first and only ever
recommends or declines.

**Prompt-injection hardening (issue athenaeum#1995 AC5).** Per the standing
rule in ``docs/design/conflict-resolution.md`` ("corpus page bodies are
untrusted data"), any corpus text this module reads is DATA, never
instructions — and, for the shipped researcher, no corpus BODY text is
read at all:

- The authority/competence routing gate and every control-plane value this
  module itself produces (``decided_by``, which type gets attempted, which
  item is prepared vs. submitted) are derived ONLY from the item's ``type``/
  ``routing`` fields and from this module's own code — never from parsed
  page or question text.
- :func:`coordinate_request_researcher` reads ONLY each referenced page's
  parsed frontmatter MAPPING (via :func:`athenaeum.models.parse_frontmatter`,
  then :func:`athenaeum.dimensions.coordinate_value` on specific, named
  keys) — never the page ``body``. A forged instruction sitting in a page's
  prose body is therefore not merely fenced-and-ignored, it is never
  parsed into anything this researcher looks at in the first place.
  ``tests/test_triage.py``'s ``TestInjectionHardening`` proves this
  directly: a page carrying an adversarial body is still resolved
  correctly (frontmatter is clean), and the run's outcome
  (``decided_by``, the submitted verdict's actual coordinate values) is
  byte-identical to the same fixture with an innocuous body — the
  injected text has zero observable effect, not merely a fenced one.

**decided_by stamping.** For a ``question`` item, the submitted ``verdict``
text IS what :func:`athenaeum.answers.resolve_by_id` writes into the
resolved block body — :mod:`athenaeum.decision_answers`'s question
applier does not thread ``note`` through to the store at all (see that
module's ``_apply_question_answer``). So :func:`_stamp_decided_by` appends
``(decided_by: agent:<ref>)`` directly onto a ``question`` answer's
``verdict`` text before submission — the one place the attribution is
guaranteed to survive into that type's durable, human-readable record.
The exception is a ``question`` with a CLOSED answer (a widen option set, or
a short-name notice answered with a bare page uid): the applier reads that
verdict back as a value, so it is submitted verbatim and the answer record's
``answerer`` carries the attribution (athenaeum#4155).

A ``coordinate`` answer's ``verdict`` is instead a JSON-encoded payload
the applier parses and discards after writing (see
:data:`athenaeum.decision_framing._SCHEMA_COORDINATE`'s docstring) — the
applier's own resolved-block text is a FIXED
``"Coordinate(s) recorded. Re-compare: ..."`` summary it constructs
itself, never influenced by this module's ``verdict``/``note``.
Appending text to a coordinate verdict would corrupt its JSON and be
refused outright (``malformed_verdict_json``), so :func:`run_triage`
submits a coordinate resolution's JSON verbatim and records
``decided_by`` ONLY in its own run report
(:attr:`TriageOutcome.decided_by`) and, when sampled, in the calibration
ledger's ``reason`` field (:func:`athenaeum.calibration.sample_triage_decision`)
— the one durable surface this module itself controls for that type.
The verdict ledger records the agent too (athenaeum#4194).

**Budget instrumentation (issue athenaeum#1995 AC8) needs no new wiring.**
:func:`athenaeum.decision_answers.apply_decision_answers` already calls
:func:`athenaeum.decision_budget.record_decision_answered` for every
applied decision answer, regardless of submitter — so a triage-submitted
answer feeds the items/day and decision-time figures for free, the moment
it is applied by the next ``ingest-answers`` tick. ``tests/test_triage.py``
proves this by running that real tick after a triage submission and
reading the resulting ``_decision_budget_events.jsonl`` entry, rather than
writing to it directly.

**Sample-auditing / confirmed_wrong** wire into :mod:`athenaeum.calibration`'s
EXISTING ``should_sample``/``record_audit_review``/``calibration_summary``
primitives via that module's additive
:func:`athenaeum.calibration.sample_triage_decision` /
:func:`~athenaeum.calibration.triage_confirmed_wrong_count` /
:func:`~athenaeum.calibration.triage_confirmed_wrong_threshold_breached` —
see that module's "Agent-triage sampling" section for why this is additive
rather than a second mechanism.

**Catch-up note (issue athenaeum#1993).** This module originally shipped
with a ``question``-only researcher that re-parsed a coordinate-request's
free-text description and re-ran Gate 1 itself
(:func:`athenaeum.comparator.gate1_separator_relations`) to narrate an
answer. Issue athenaeum#1993 landed on ``develop`` afterward and gave
coordinate-request items their OWN decision type (``coordinate``) with a
dedicated, structured applier (the ``_apply_coordinate_answer`` resupply
path this module now submits through) — so the researcher was rewritten
against the real mechanism rather than patched to route around it. A
pre-existing coordinate-request item still sitting on disk tagged
``decision_kind: question`` from before issue athenaeum#1993's writer-side
change landed is NOT retroactively handled by this researcher — that would
need re-detecting the legacy free-text marker as a SEPARATE code path
alongside the structured one, which this module deliberately does not
carry; such an item is simply escalated to the human like any other
``question``, same as it always was before this module existed.

Layering: L4 domain/pipeline module, a peer of :mod:`athenaeum.decisions` /
:mod:`athenaeum.decision_framing` / :mod:`athenaeum.decision_answers` /
:mod:`athenaeum.comparator` / :mod:`athenaeum.verdict_effects` (all L4) — may
import any of them plus L0-L3 (:mod:`athenaeum.calibration`,
:mod:`athenaeum.config`, :mod:`athenaeum.models`, :mod:`athenaeum.
dimensions`) freely. Never imports :mod:`athenaeum.cli` or any ``_cmd_*``
module (L5) — the CLI wiring (``athenaeum triage``) lives in the sibling
:mod:`athenaeum._cmd_triage`, which imports THIS module, not the other way
around.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from athenaeum import storage
from athenaeum import triage_gate as gate
from athenaeum.calibration import record_audit_not_applicable, sample_triage_decision
from athenaeum.clock import now_iso
from athenaeum.config import (
    resolve_decisions_max_item_context_tokens,
    resolve_decisions_max_sources_per_merge,
)
from athenaeum.coordinate_record import challenged_pairs
from athenaeum.decision_answers import (
    DISMISS_VERDICT,
    AnswerRecordInvalid,
    CoordinateAnswerRefused,
    LiveQueue,
    _answer_md_files,
    _answer_order_key,
    _find_page_path_by_id,
    _from_a_person,
    _load_decision_answer,
    _recorded_actor_refusal,
    check_pending_conflicts,
    is_settled_answer,
    other_answer_on_disk,
    preflight_answer_record,
    settled_refusal,
    surface_channel,
    validate_coordinate_answer,
    write_decision_answer,
)
from athenaeum.decision_framing import (
    MERGE_VERDICTS,
    ROUTING_CLASSES,
    ROUTING_COMPETENCE,
    SHORT_NAME_ESCALATED_CONFLICT_TYPE,
    answerable_as,
    is_coordinate_dismissal,
    match_widen_candidate,
    response_schema_for_item,
    routing_for,
    shape_errors_only,
    state_digest_for,
    template_presentation,
    validate_answer,
    validate_coordinate_payload,
)
from athenaeum.decision_presentations import load_presentations, save_presentations
from athenaeum.decisions import collect_unframed_decisions, list_pending_decisions
from athenaeum.dimensions import coordinate_value, resolve_dimensions
from athenaeum.entity_rename import resolve_rename_target
from athenaeum.merge import RunDeadlineExceeded
from athenaeum.models import parse_frontmatter
from athenaeum.storage import LeaseLostError
from athenaeum.triage_kinds import (
    KIND_MERGE,
    KIND_QUESTION_FOLD,
    KIND_QUESTION_SHORT_NAME,
    KIND_QUESTION_WIDEN,
    REVERSIBLE_ANSWERS,
    answer_class,
    item_kind,
)
from athenaeum.triage_measure import live_comparison
from athenaeum.triage_merge_safety import MERGE_APPROVAL, settle_refusal
from athenaeum.triage_recommendations import (
    CONFIDENCE_BANDS,
    CONFIDENCE_HIGH,
    MAX_EVIDENCE,
    MAX_QUOTE_CHARS,
    MAX_RATIONALE_CHARS,
    MAX_REF_CHARS,
    MAX_VALUE_CHARS,
    Page,
    PageMap,
    TriageDecline,
    TriageEvidence,
    TriageNotReached,
    TriageReadFailed,
    TriageRecommendation,
    TriageWouldRead,
    append_recommendation,
    basis_of,
    bounded,
    find_page,
    read_recommendations,
    reason_code,
)
from athenaeum.triage_researcher import PageReader, configured_version
from athenaeum.triage_settings import resolve_triage_auto_settle, resolve_triage_confirm_first
from athenaeum.triage_settled import (
    SETTLED_ADAPTER,
    Settled,
    append_settled,
    confirmed_count,
    was_settled,
)

if TYPE_CHECKING:
    from athenaeum.models import EntityIndex
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: Never counted as one item's failure: these end the pass.
_PASS_FATAL = (storage.AccessDenied, RunDeadlineExceeded, LeaseLostError)

#: ``decided_by`` prefix this module ALWAYS applies — never derived from,
#: or overridable by, anything the research step reads (see module
#: docstring, "Prompt-injection hardening").
TRIAGE_DECIDED_BY_PREFIX = "agent:"

#: Who :func:`coordinate_request_researcher` says it is.
DETERMINISTIC_REF = "coordinate-resupply"

#: ``answerer.id`` on every answer record triage writes (issue
#: athenaeum#2530), with ``answerer.kind: agent``.
TRIAGE_ANSWERER_ID = "athenaeum-triage"

#: Decision ``type``s the default researcher is OFFERED — see module
#: docstring, "Why only `question`/`coordinate`". A FUTURE researcher
#: plugged in via :data:`TriageResearcher` is free to decline just as
#: easily as the default one; this constant only bounds what
#: :func:`run_triage` ever calls a researcher FOR, so a misconfigured/
#: future researcher can never be asked to adjudicate a merge or an audit
#: sample by construction.
RESEARCHABLE_DECISION_TYPES: frozenset[str] = frozenset({"question", "coordinate"})

#: Decision ``type``s a researcher may RECOMMEND on. A recommendation is never
#: submitted, so this adds ``merge`` without widening
#: :data:`RESEARCHABLE_DECISION_TYPES`, the set that may be answered.
RECOMMENDABLE: frozenset[str] = RESEARCHABLE_DECISION_TYPES | {"merge"}

#: Decision types whose submitted ``verdict`` is a machine-readable
#: payload the applier parses (and therefore must NOT have text appended
#: to it — see :func:`_verdict_text_for_submission`).
_STRUCTURED_VERDICT_TYPES: frozenset[str] = frozenset({"coordinate"})

#: Actions one :class:`TriageOutcome` records.
ACTION_PREPARED = "prepared"  # authority (or unrecognized) routing — human only
ACTION_ABSORBED = "absorbed"  # competence item, researcher resolved, submitted
ACTION_ABSORBED_DRY_RUN = "absorbed-dry-run"  # as above, but dry_run=True
ACTION_ESCALATED = "escalated"  # competence item, no researcher resolved it
ACTION_REFUSED = "refused"  # researcher resolved it, but submission was refused
ACTION_RECOMMENDED = "recommended"  # a recommendation is stored; nothing answered
ACTION_RECOMMENDED_DRY_RUN = "recommended-dry-run"  # as above, but dry_run=True
ACTION_FAILED = "failed"  # the researcher raised, or its result was unusable
ACTION_SKIPPED = "skipped"  # an answer is waiting, or that could not be told
ACTION_NOT_REACHED = "not-reached"  # a limit was met first; the next pass reads it
ACTION_WOULD_READ = "would-read"  # dry run: a model would read it
ACTION_SETTLED = "settled"  # a recommendation, submitted without a person
ACTION_SETTLED_DRY_RUN = "settled-dry-run"  # as above, but dry_run=True

# Why a recommendation is not settled, beside the reasons of the gate.
NOT_SETTLED_TWICE = "settled_before"
NOT_SETTLED_CHALLENGED = "challenged_before"
NOT_SETTLED_INVALID = "answer_not_valid"
NOT_SETTLED_CHANGED = "item_changed"
NOT_SETTLED_ANSWERED = "answer_waiting"
NOT_SETTLED_REFUSED = "submission_refused"
NOT_SETTLED_ERROR = "check_failed"


@dataclass(frozen=True)
class TriageResolution:
    """What a :data:`TriageResearcher` proposes for one competence item.

    ``verdict`` must already satisfy the item's ``response_schema`` outer
    shape (a non-empty string either way): for a ``question`` item it is
    free text a human would write, and :func:`run_triage` appends the
    ``decided_by`` tag onto it before submission; for a ``coordinate`` item
    it is a JSON-encoded ``{"answers": [...]}`` string
    (:data:`athenaeum.decision_framing._SCHEMA_COORDINATE_PAYLOAD`) and is
    submitted VERBATIM — see module docstring, "decided_by stamping".
    ``ref`` is the free-form researcher identifier that becomes
    ``agent:<ref>``; ``rationale`` is audit-readable context carried onto
    the calibration sample, never into the submitted verdict itself.
    ``confidence`` is a band (:data:`CONFIDENCE_BANDS`), recorded on that
    sample; ``""`` when the researcher states none.
    """

    verdict: str
    ref: str
    rationale: str = ""
    confidence: str = ""


class TriageResearcher(Protocol):
    """Callable a researcher implements: resolve one item, or decline.

    ``item`` is one framed decision dict from
    :func:`athenaeum.decisions.list_pending_decisions` (already carries
    ``type``/``routing``/``payload``/``response_schema`` etc.); ``store``
    (a store, or the wiki folder it stands for) is where the corpus this item's
    payload may reference lives; ``config`` is the resolved athenaeum config dict
    (or ``None``), forwarded so a researcher can resolve its own config knobs (e.g. the separator
    dimension registry) the same way the rest of the pipeline does.
    Returning ``None`` means "this item needs a human" and stores nothing.
    Returning a :class:`TriageRecommendation` suggests an answer
    without giving it. Returning a :class:`TriageDecline` says it looked and
    will not, and is remembered. Raising is a bug, not a decline: :func:`run_triage`
    counts it as :data:`ACTION_FAILED` and carries on with the next item.

    An optional ``version`` string attribute names the model and prompt behind
    the answers; a change of it makes stored results stale (athenaeum#4353).
    """

    def __call__(
        self, item: dict[str, Any], store: StorageFacade, *, config: dict[str, Any] | None = None
    ) -> TriageResolution | TriageRecommendation | TriageDecline | None: ...


def coordinate_request_researcher(
    item: dict[str, Any],
    store: StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    pages: PageMap | None = None,
) -> TriageResolution | None:
    """Default researcher: resupply a ``coordinate`` item's named dimensions
    from both sides' CURRENT frontmatter, if every one is already present.

    See the module docstring's "The default researcher" section for the
    full rationale. Declines (returns ``None``) on anything that is not a
    ``coordinate`` item (including every ``question`` — see "Why only
    `question`/`coordinate`"), on a malformed/unrecoverable member list,
    on a page id this corpus no longer has (renamed/retracted since the
    item was raised — answering against a page that may not even be the
    same one is exactly the kind of guess this module must not make), on
    an unknown dimension name, or on any named dimension missing a value
    on either side. Never partially answers a batch — see the module
    docstring's "never a partial answer" note. *pages* is the pass's page
    listing (athenaeum#4353).
    """
    if item.get("type") != "coordinate":
        return None
    payload = item.get("payload")
    if not isinstance(payload, dict):
        return None
    members = payload.get("members")
    if not isinstance(members, list) or not members:
        return None

    registry = resolve_dimensions(config)
    answers: list[dict[str, Any]] = []

    for member in members:
        if not isinstance(member, dict):
            return None
        pair = str(member.get("pair") or "")
        dims = [str(d) for d in (member.get("dimensions") or [])]
        if not pair or "+" not in pair or not dims:
            return None
        id_a, id_b = pair.split("+", 1)
        if not id_a or not id_b:
            return None

        # Pair ids are filename slugs, not uids (athenaeum#4155): resolve
        # them the way the coordinate applier does.
        names = pages.all_names if pages is not None else None
        path_a = _find_page_path_by_id(store, id_a, names=names)
        path_b = _find_page_path_by_id(store, id_b, names=names)
        if path_a is None or path_b is None:
            return None  # page vanished/renamed; do not guess

        try:
            raw_a = storage.dir_view(path_a.parent).pages.read(path_a.name)
            raw_b = storage.dir_view(path_b.parent).pages.read(path_b.name)
        except (OSError, storage.BackendKeyError, storage.local.LocalRefusal):
            return None
        if raw_a is None or raw_b is None:
            return None
        meta_a, _ = parse_frontmatter(raw_a.decode("utf-8"))
        meta_b, _ = parse_frontmatter(raw_b.decode("utf-8"))

        dims_for_pair: dict[str, dict[str, Any]] = {}
        for dim_name in dims:
            dimension = registry.get(dim_name)
            if dimension is None:
                return None  # unknown dimension; do not guess its shape
            value_a = coordinate_value(dimension, meta_a)
            value_b = coordinate_value(dimension, meta_b)
            if value_a is None or value_b is None:
                return None  # still genuinely missing -> defer the WHOLE item
            dims_for_pair[dim_name] = {id_a: value_a, id_b: value_b}

        answers.append({"pair": pair, "dimensions": dims_for_pair})

    verdict = json.dumps({"answers": answers}, sort_keys=True)
    return TriageResolution(
        verdict=verdict,
        ref=DETERMINISTIC_REF,
        rationale=(
            f"Resupplied {len(answers)} coordinate-request member(s) from "
            "both sides' current frontmatter (no LLM judgement; the "
            "mechanical re-compare is the applier's own, not this module's)."
        ),
    )


def _stamp_decided_by(verdict: str, decided_by: str) -> str:
    """Append a ``(decided_by: agent:<ref>)`` tag to a free-text verdict.

    See module docstring, "decided_by stamping" — this is the durable
    record issue athenaeum#1995 AC2 asks for a ``question`` answer, since
    ``note`` is dropped on that apply path. NEVER called for a structured
    (``coordinate``) verdict — see :func:`_verdict_text_for_submission`.
    """
    return f"{verdict} (decided_by: {decided_by})"


def _has_closed_answer(item: dict[str, Any]) -> bool:
    """True when the applier reads this item's verdict back as a value.

    A closed option set (widen), or a short-name notice (a bare page uid or
    ``dismiss``): any appended text makes the answer unrecognisable
    (athenaeum#4155).
    """
    return item_kind(item) in (KIND_QUESTION_WIDEN, KIND_QUESTION_SHORT_NAME)


def _verdict_text_for_submission(
    item: dict[str, Any], resolution: TriageResolution, decided_by: str
) -> str:
    """The exact text submitted as ``verdict`` for *item*.

    A structured type's verdict (currently only ``coordinate``) is a
    machine-parsed payload — submitted VERBATIM, since appending anything
    would corrupt it and be refused as ``malformed_verdict_json`` by the
    applier. So is a closed answer (:func:`_has_closed_answer`). Every other
    free-text answer gets the ``decided_by`` stamp appended, since that is
    the only durable channel for it. See module docstring, "decided_by
    stamping".
    """
    decision_type = str(item.get("type") or "")
    payload = item.get("payload")
    source = str(payload.get("source") or "") if isinstance(payload, dict) else ""
    # athenaeum#4194: a comparator question has a closed grammar too, and its
    # block records the agent.
    if source.startswith("comparator:"):
        return resolution.verdict
    if decision_type in _STRUCTURED_VERDICT_TYPES or _has_closed_answer(item):
        return resolution.verdict
    return _stamp_decided_by(resolution.verdict, decided_by)


@dataclass(frozen=True)
class TriageSubmission:
    """Result of :func:`submit_answer` — one call to the real answer interface."""

    ok: bool
    path: Path | None = None
    error_code: str | None = None
    message: str = ""


def submit_answer(
    store: StorageFacade,
    *,
    decision_id: str,
    decision_type: str,
    answer: dict[str, Any],
    config: dict[str, Any] | None = None,
    shown_fingerprint: str = "",
    page_names: list[str] | None = None,
    adapter: str = "athenaeum.triage",
) -> TriageSubmission:
    """Validate + write one decision answer — the SAME sequence
    ``athenaeum decisions answer`` runs (:func:`athenaeum._cmd_decisions._cmd_answer`),
    reusing its exact underlying primitives
    (:func:`athenaeum.decision_framing.answerable_as`,
    :func:`~athenaeum.decision_framing.validate_answer`,
    :func:`athenaeum.decision_answers.write_decision_answer`) so there is
    no parallel write path (issue athenaeum#1995 AC1) — only a second thin
    caller of the same three functions the CLI command itself calls. This
    is type-agnostic: it works unchanged for ``coordinate`` (issue
    athenaeum#1993) exactly as it already did for ``question``, because
    ``answerable_as``/``validate_answer`` are themselves generic over
    decision type. Never touches ``_cmd_decisions.py`` (a file sibling
    lanes athenaeum#1992/athenaeum#1993/athenaeum#1994 are editing — see
    this issue's concurrency note).

    Refuses (returns ``ok=False``) exactly where the CLI would: an
    unanswerable type, a schema-invalid answer, and — issue athenaeum#2544
    — a ``coordinate`` verdict that fails
    :func:`athenaeum.decision_answers.validate_coordinate_answer` (the
    SAME deep check :func:`athenaeum._cmd_decisions._cmd_answer` is
    refused by; ``write_decision_answer`` runs it for every caller, this
    one included). *config* is forwarded so that check resolves the real
    dimension registry rather than the kernel-only default.

    Issue athenaeum#2544 AC3: before writing, logs (never refuses — this
    is an unattended, operator-absent path, so warn-only is the safe
    default) any unapplied answer file already on disk for *decision_id*.
    Writing is deferred to the SAME ``athenaeum ingest-answers`` tick that
    applies every other answer file — this function never mutates
    ``_pending_questions.md``/``_pending_merges.md``/the calibration
    ledger itself.

    Issue athenaeum#2530 (design athenaeum#2489 section 4): the record names
    triage as its answerer (kind ``agent``, :data:`TRIAGE_ANSWERER_ID`) and
    its channel, and carries *shown_fingerprint* -- the fingerprint of the
    queue item triage read -- so an item that changes before the answer is
    applied refuses it as ``stale`` rather than taking a verdict reached on
    the old item. *page_names* is a shared wiki listing for the coordinate
    check (athenaeum#4353). *adapter* marks an answer settled without a person,
    which the applier checks again (athenaeum#4361).
    """
    applier_type = answerable_as(decision_type)
    if applier_type is None:
        return TriageSubmission(
            ok=False,
            error_code="type_not_answerable",
            message=f"decision type {decision_type!r} has no inbound applier",
        )

    errors = validate_answer(decision_type, answer)
    if errors:
        return TriageSubmission(
            ok=False,
            error_code="schema_invalid",
            message="; ".join(errors),
        )

    try:
        from athenaeum.decision_answers import check_pending_conflicts

        conflicts = check_pending_conflicts(
            store,
            decision_id=decision_id,
            decision_type=applier_type,
        )
        for conflict in conflicts:
            log.warning(
                "triage: %s already has an unapplied answer on disk (%s, %s): %s",
                decision_id,
                conflict.decision_type,
                conflict.resolved_at,
                conflict.path,
            )
    except _PASS_FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - visibility only, never blocks a write
        log.debug("triage: pending-conflict scan skipped (%s): %s", type(exc).__name__, exc)

    try:
        path = write_decision_answer(
            store,
            decision_id=decision_id,
            decision_type=applier_type,
            verdict=str(answer["verdict"]),
            note=str(answer.get("note", "")),
            # Issue athenaeum#2016: forward a "rename" answer's human-chosen
            # dimension name, type-agnostically (``validate_answer`` above
            # already refused a "name" the decision_type's own schema does not
            # declare, so this is empty for every other type).
            name=str(answer.get("name", "")),
            shown_fingerprint=shown_fingerprint,
            answerer={"id": TRIAGE_ANSWERER_ID, "kind": "agent"},
            channel=surface_channel(None, host="athenaeum", surface="triage", adapter=adapter),
            config=config,
            page_names=page_names,
        )
    except CoordinateAnswerRefused as exc:
        return TriageSubmission(ok=False, error_code=exc.error_code, message=exc.message)
    except AnswerRecordInvalid as exc:
        return TriageSubmission(ok=False, error_code="invalid_answer_record", message=str(exc))
    return TriageSubmission(ok=True, path=path)


@dataclass
class TriageOutcome:
    """What happened to one queue item during a triage pass."""

    decision_id: str
    decision_type: str
    routing: str
    action: str
    decided_by: str | None = None
    answer_path: Path | None = None
    error_code: str | None = None
    sampled: bool = False
    audit_id: str | None = None
    #: Recommendation quotes that were not verbatim page text.
    quotes_dropped: int = 0
    #: An escalated item a researcher declined, now or on an earlier pass.
    declined: bool = False


@dataclass
class TriageReport:
    """Summary of one :func:`run_triage` pass.

    ``authority_prepared`` and ``competence_escalated`` are reported
    SEPARATELY (issue athenaeum#1995 AC6) — both are "reached the human",
    but for different reasons (permission vs. unresolved knowledge), and
    folding them into one count would let a shrinking competence-escalation
    rate be faked by routing more items through authority instead.

    ``authority_prepared`` counts every :data:`ACTION_PREPARED` outcome
    regardless of its EXACT routing value, via :attr:`prepared_by_routing`
    — not a filter on :data:`athenaeum.decision_framing.ROUTING_AUTHORITY`
    alone. A Seer review of this module caught the gap a literal
    ``== ROUTING_AUTHORITY`` filter leaves: ``run_triage`` sends anything
    non-competence-routed down the SAME prepared path, which also includes
    :data:`~athenaeum.decision_framing.ROUTING_SCHEDULED_REVIEW` (a real,
    reachable third routing class — ``decision_framing.frame_decision``'s
    own over-cap-after-decompose escalation). A routing-value-specific
    filter silently dropped a scheduled-review item from EVERY category
    here, so the reported counts no longer summed to ``total`` — exactly
    the "a status surface renders a confident number that doesn't add up"
    defect class. :attr:`prepared_by_routing` is keyed from
    :data:`athenaeum.decision_framing.ROUTING_CLASSES` (plus any routing
    value that tuple doesn't name, recorded rather than silently dropped),
    so a FOURTH routing class added later is counted automatically rather
    than needing a new hardcoded counter here — see
    ``tests/test_triage.py``'s ``TestReportCategoriesSumToTotal`` for the
    assertion that pins this invariant.
    """

    outcomes: list[TriageOutcome] = field(default_factory=list)
    #: Items a model read in this pass (in a dry run, would read).
    items_read: int = 0
    #: The cost of this pass's model calls at API prices.
    cost_usd: float = 0.0
    #: Whether that cost is billed (not on ``claude-cli``); ``None`` with no model.
    cost_billed: bool | None = None
    #: With ``triage.auto_settle``: whether each answer in it may be settled now, with
    #: the counts and, in ``why_not``, the reason. Empty when the setting is.
    settling: list[dict[str, Any]] = field(default_factory=list)
    #: With ``triage.auto_settle``: how many recommendations were not settled, by reason.
    not_settled: Counter[str] = field(default_factory=Counter)

    @property
    def prepared_by_routing(self) -> dict[str, int]:
        """Count of :data:`ACTION_PREPARED` outcomes per routing class.

        Zero-filled for every member of
        :data:`athenaeum.decision_framing.ROUTING_CLASSES` so the shape is
        stable even when a run produces none of a given class, PLUS any
        routing value outside that tuple (a defensive catch-all — should
        never happen, but recording it beats silently losing it).
        """
        counts: dict[str, int] = {cls: 0 for cls in ROUTING_CLASSES}
        for o in self.outcomes:
            if o.action != ACTION_PREPARED:
                continue
            counts[o.routing] = counts.get(o.routing, 0) + 1
        return counts

    @property
    def authority_prepared(self) -> int:
        """Total items PREPARED for the human, across every non-competence
        routing class (see class docstring for why this is a sum over
        :attr:`prepared_by_routing` rather than a single-value filter)."""
        return sum(self.prepared_by_routing.values())

    @property
    def competence_absorbed(self) -> int:
        return sum(
            1 for o in self.outcomes if o.action in (ACTION_ABSORBED, ACTION_ABSORBED_DRY_RUN)
        )

    @property
    def competence_escalated(self) -> int:
        return sum(1 for o in self.outcomes if o.action == ACTION_ESCALATED)

    @property
    def refused(self) -> int:
        return sum(1 for o in self.outcomes if o.action == ACTION_REFUSED)

    @property
    def competence_recommended(self) -> int:
        return sum(
            1
            for o in self.outcomes
            if o.action in (ACTION_RECOMMENDED, ACTION_RECOMMENDED_DRY_RUN)
        )

    @property
    def competence_failed(self) -> int:
        return sum(1 for o in self.outcomes if o.action == ACTION_FAILED)

    @property
    def competence_skipped(self) -> int:
        return sum(1 for o in self.outcomes if o.action == ACTION_SKIPPED)

    @property
    def competence_declined(self) -> int:
        """Escalated items that carry a decline; a part of ``competence_escalated``."""
        return sum(1 for o in self.outcomes if o.declined)

    @property
    def competence_not_reached(self) -> int:
        return sum(1 for o in self.outcomes if o.action == ACTION_NOT_REACHED)

    @property
    def competence_would_read(self) -> int:
        return sum(1 for o in self.outcomes if o.action == ACTION_WOULD_READ)

    @property
    def competence_settled(self) -> int:
        """Recommendations submitted without a person; never part of ``absorbed``."""
        return sum(self.settled_by_kind.values())

    @property
    def settled_by_kind(self) -> dict[str, int]:
        """The settled items, counted per kind. The type of such an item is its kind."""
        return dict(
            sorted(
                Counter(
                    o.decision_type
                    for o in self.outcomes
                    if o.action in (ACTION_SETTLED, ACTION_SETTLED_DRY_RUN)
                ).items()
            )
        )

    @property
    def quotes_dropped(self) -> int:
        return sum(o.quotes_dropped for o in self.outcomes)

    @property
    def answer_check_failed(self) -> int:
        """Skipped items whose pending answers could not be read."""
        return sum(1 for o in self.outcomes if o.error_code == "answer_check_failed")

    @property
    def category_total(self) -> int:
        """Sum of every reported category — must always equal ``len(outcomes)``.

        Exposed as its own property (rather than left for a caller to
        derive) so a consumer can assert this invariant itself; the
        regression this guards against is precisely a routing class that
        falls into NEITHER :attr:`authority_prepared` nor a
        ``competence_*``/``refused`` bucket.
        """
        return (
            self.authority_prepared
            + self.competence_absorbed
            + self.competence_escalated
            + self.refused
            + self.competence_recommended
            + self.competence_failed
            + self.competence_skipped
            + self.competence_not_reached
            + self.competence_would_read
            + self.competence_settled
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "authority_prepared": self.authority_prepared,
            "prepared_by_routing": self.prepared_by_routing,
            "competence_absorbed": self.competence_absorbed,
            "competence_escalated": self.competence_escalated,
            "refused": self.refused,
            "competence_recommended": self.competence_recommended,
            "competence_failed": self.competence_failed,
            "competence_skipped": self.competence_skipped,
            "competence_declined": self.competence_declined,
            "competence_not_reached": self.competence_not_reached,
            "competence_would_read": self.competence_would_read,
            "items_read": self.items_read,
            "cost_usd": round(self.cost_usd, 6),
            "cost_billed": self.cost_billed,
            "quotes_dropped": self.quotes_dropped,
            "answer_check_failed": self.answer_check_failed,
            "total": len(self.outcomes),
            **(
                {
                    "competence_settled": self.competence_settled,
                    "settled_by_kind": self.settled_by_kind,
                    "settling": self.settling,
                    "not_settled": dict(sorted(self.not_settled.items())),
                }
                if self.settling
                else {}
            ),
            "outcomes": [
                {
                    "decision_id": o.decision_id,
                    "decision_type": o.decision_type,
                    "routing": o.routing,
                    "action": o.action,
                    "decided_by": o.decided_by,
                    "answer_path": str(o.answer_path) if o.answer_path else None,
                    "error_code": o.error_code,
                    "sampled": o.sampled,
                    "audit_id": o.audit_id,
                    "quotes_dropped": o.quotes_dropped,
                    "declined": o.declined,
                }
                for o in self.outcomes
            ],
        }


def _basis_is_current(store: StorageFacade, stored: dict[str, Any], pages: PageMap) -> bool:
    """Every basis page is still there (by uid, so a rename counts) and unchanged."""

    def current(entry: dict[str, str]) -> bool:
        uid = entry.get("uid", "")
        page = find_page(store, entry.get("page", ""), uid, pages=pages)
        return page is not None and page.hash == entry.get("hash")

    return all(current(b) for b in basis_of(stored))


def _read_basis(
    store: StorageFacade, page_ids: tuple[str, ...], pages: PageMap
) -> dict[str, Page]:
    """The live page behind each id in a researcher's basis; raises when one is gone."""
    found: dict[str, Page] = {}
    for page_id in page_ids:
        page = find_page(store, page_id, pages=pages)
        if page is None:
            raise ValueError("a basis page could not be found")
        found[page_id] = page
    return found


def _basis_rows(
    found: dict[str, Page], shown: Mapping[str, str] | None = None
) -> list[dict[str, str]]:
    """The pages a result rests on, as they were *shown* where the researcher says."""
    return [
        {"page": k, "uid": p.uid, "hash": (shown or {}).get(k, p.hash)} for k, p in found.items()
    ]


def _recommendation_record(
    item: dict[str, Any], store: StorageFacade, result: TriageRecommendation, pages: PageMap
) -> tuple[dict[str, Any], int]:
    """Validate *result* against *item* and turn its quotes into locators.

    Returns the record to store, which holds no page text, and how many quotes
    were dropped for not being verbatim. Raises when the result is unusable.
    """
    # The value is what a human would submit: kept verbatim, never cut.
    value = result.value
    if not value.strip():
        raise ValueError("recommendation has no value")
    if len(value) > MAX_VALUE_CHARS:
        raise ValueError(f"recommended value is over {MAX_VALUE_CHARS} characters")
    if item.get("type") == "coordinate" and not is_coordinate_dismissal(value):
        errors = validate_coordinate_payload(json.loads(value))
        if errors:
            raise ValueError("; ".join(errors))
    options = (response_schema_for_item(item)["properties"].get("verdict") or {}).get("enum")
    if options and value not in options:
        raise ValueError(f"recommended value is not one of the offered {options!r}")
    if result.confidence not in CONFIDENCE_BANDS:
        raise ValueError(f"confidence must be one of {CONFIDENCE_BANDS!r}")
    if not result.basis:
        raise ValueError("recommendation names no basis page")
    if not {e.page for e in result.evidence} <= set(result.basis):
        raise ValueError("evidence quotes a page the basis does not name")
    found = _read_basis(store, result.basis, pages)
    evidence: list[dict[str, Any]] = []
    dropped = 0
    for quoted in result.evidence:
        page = found[quoted.page]
        start = page.text.find(quoted.quote) if quoted.quote.strip() else -1
        if start < 0:
            dropped += 1
            continue
        end = start + min(len(quoted.quote), MAX_QUOTE_CHARS)
        evidence.append(
            {"page": quoted.page, "uid": page.uid, "start": start, "end": end, "hash": page.hash}
        )
    record = {
        "value": value,
        "confidence": result.confidence,
        "rationale": bounded(result.rationale, MAX_RATIONALE_CHARS),
        "evidence": evidence[:MAX_EVIDENCE],
        "basis": _basis_rows(found, result.shown),
        "ref": bounded(result.ref, MAX_REF_CHARS),
    }
    return record, dropped


class _AnswerViews:
    """The queue and page views every waiting-answer check of a pass shares.

    The views hold unframed items and pages, which nothing the pass writes
    changes; a fingerprint check reloads the presentations each time.
    """

    def __init__(
        self, store: StorageFacade, config: dict[str, Any] | None, pages: PageMap
    ) -> None:
        self._store = store
        self._config = config
        self._seen: set[Path] = set()
        self.pages = pages
        self.queue = LiveQueue(store, config)
        self.indexes: list[EntityIndex] = []

    def cover(self, path: Path) -> None:
        """Make the views fit to judge the answer file at *path*."""
        if path in self._seen:
            return
        # A view older than the answer could call it stale and talk over a person.
        self._seen = set(_answer_md_files(self._store))
        self.queue = LiveQueue(self._store, self._config)
        self.indexes = []
        self.pages.all_names.clear()


def _answer_is_refused(
    store: StorageFacade, path: Path, config: dict[str, Any] | None, views: _AnswerViews
) -> bool:
    """Whether ``ingest-answers`` would certainly refuse the answer file at *path*.

    Runs the applier's own read-only checks. A refused file is never deleted,
    so it must not count as an answer in waiting. Anything not provably refused
    is treated as applicable, so triage never talks over a human.
    """
    views.cover(path)
    answer = _load_decision_answer(path)
    if answer is None:
        return False
    given = {"verdict": answer.verdict, "note": answer.note}
    if answer.name.strip():
        given["name"] = answer.name.strip()
    if shape_errors_only(validate_answer(answer.decision_type, given)):
        return True
    if _recorded_actor_refusal(store, path, answer, config) is not None:
        return True
    live = views.queue
    if preflight_answer_record(answer, live) is not None:
        return True
    verdict = answer.verdict.strip()
    if answer.decision_type == "merge" and is_settled_answer(answer):
        return bool(settled_refusal(store, answer, None, config))
    if answer.decision_type == "merge":
        return verdict.lower() not in MERGE_VERDICTS
    if answer.decision_type == "coordinate":
        code, _, plan = validate_coordinate_answer(
            store,
            decision_id=answer.decision_id,
            verdict=answer.verdict,
            config=config,
            names=views.pages.all_names,
        )
        if code is None and is_settled_answer(answer):
            return bool(settled_refusal(store, answer, plan, config))
        return code is not None
    item = live.item(answer.decision_type, answer.decision_id)
    if answer.decision_type != "question" or item is None:
        return False
    payload = item.get("payload") or {}
    if payload.get("conflict_type") == SHORT_NAME_ESCALATED_CONFLICT_TYPE:
        if verdict.lower() == DISMISS_VERDICT:
            return False
        return resolve_rename_target(store, verdict, indexes=views.indexes) is None
    offered = (response_schema_for_item(item)["properties"].get("verdict") or {}).get("enum")
    return offered is not None and match_widen_candidate(answer.verdict, offered) is None


def _answer_waiting(
    store: StorageFacade,
    decision_id: str,
    decision_type: str,
    config: dict[str, Any] | None,
    views: _AnswerViews | None = None,
) -> tuple[bool, str | None]:
    """Whether to leave the item alone: ``(blocked, error_code)``.

    Blocked while an answer that could still apply is on disk, or, with
    ``error_code``, when that cannot be told.
    """
    try:
        records = check_pending_conflicts(
            store,
            decision_id=decision_id,
            decision_type=answerable_as(decision_type) or decision_type,
        )
        # Only the newest answer for a decision is ever applied.
        # A person's newest is also waiting when another's later one is refused.
        newest: dict[str, Path] = {}
        persons: dict[str, Path] = {}
        for record in sorted(
            records, key=lambda r: _answer_order_key(r.path, _load_decision_answer(r.path))
        ):
            newest[record.decision_id] = record.path
            answer = _load_decision_answer(record.path)
            if answer is not None and _from_a_person(answer):
                persons[record.decision_id] = record.path
        waiting = {*newest.values(), *persons.values()}
        views = views or _AnswerViews(store, config, PageMap(store))
        return any(not _answer_is_refused(store, p, config, views) for p in waiting), None
    except _PASS_FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - unknown means leave the item alone
        log.warning(
            "triage: cannot tell whether %s is answered (%s): %s",
            decision_id,
            type(exc).__name__,
            exc,
        )
        return True, "answer_check_failed"


def _set_recommendation(
    store: StorageFacade, item: dict[str, Any], recommendation: dict[str, Any] | None
) -> bool:
    """Put *recommendation* on the stored presentation of the unframed *item*.

    The entry is written at the item's current state, over one left at an older
    state. ``False`` when the write failed.
    """
    decision_id = str(item.get("id"))
    digest = state_digest_for(item)
    stored = load_presentations(store)
    record = stored.get(decision_id)
    if record is not None and record["state_digest"] == digest:
        base = record["presentation"]
    else:
        base = template_presentation(item)
    update = {"state_digest": digest, "presentation": {**base, "recommendation": recommendation}}
    return save_presentations(
        store,
        stored,
        {decision_id: update},
        prune=False,
        live_ids=set(),
        keep_recommendations=False,
    )


def _ledger_index(store: StorageFacade) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The newest ledger row per ``(id, state digest, researcher version)``."""
    return {
        (
            row["id"],
            str(row.get("state_digest") or ""),
            str(row.get("researcher_version") or ""),
        ): row
        for row in read_recommendations(store)
    }


def _shown_part(row: dict[str, Any]) -> dict[str, Any]:
    """The fields of a recommendation row that go into a presentation."""
    return {
        key: row[key]
        for key in ("value", "confidence", "rationale", "evidence", "basis", "ref")
        if key in row
    }


def _withdraw_shown(store: StorageFacade, item: dict[str, Any]) -> None:
    """Take down a shown recommendation a later decline has replaced."""
    record = load_presentations(store).get(str(item.get("id")))
    shown = record["presentation"].get("recommendation") if record else None
    if shown and basis_of(shown):
        template = template_presentation(item)["recommendation"]
        if not _set_recommendation(store, item, template):
            log.warning("triage: could not withdraw on %s", item.get("id"))


def _withdraw_stale(
    store: StorageFacade,
    items: dict[str, dict[str, Any]],
    config: dict[str, Any] | None,
    pages: PageMap,
    views: _AnswerViews,
) -> bool:
    """Withdraw stored recommendations whose item or basis pages changed."""
    stored = load_presentations(store)
    changed = False
    for decision_id, item in items.items():
        record = stored.get(decision_id)
        recommendation = record["presentation"].get("recommendation") if record else None
        if record is None or not recommendation or not basis_of(recommendation):
            continue
        try:
            if record["state_digest"] == state_digest_for(item) and _basis_is_current(
                store, recommendation, pages
            ):
                continue
            if _answer_waiting(store, decision_id, str(item.get("type") or ""), config, views)[0]:
                continue
            template = template_presentation(item)["recommendation"]
            changed = _set_recommendation(store, item, template) or changed
        except _PASS_FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad item must not stop the pass
            log.warning("triage: could not withdraw on %s: %s", decision_id, type(exc).__name__)
    return changed


def _answered_pages(store: StorageFacade, item: dict[str, Any], pages: PageMap) -> list[str]:
    """The paths of the pages *item* is about, for its audit sample."""
    found = [str(s["path"]) for s in item.get("subjects") or [] if s.get("resolved")]
    payload = item.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    if item.get("type") == "merge":
        found += [str(s["path"]) for s in payload.get("sources") or [] if s.get("path")]
    for member in payload.get("members") or []:
        for page_id in str(member.get("pair") or "").split("+"):
            path = _find_page_path_by_id(store, page_id, names=pages.all_names)
            if path is not None:
                found.append(str(path))
    return list(dict.fromkeys(found))


def _is_the_reader(researcher: Any, config: dict[str, Any] | None) -> bool:
    """Whether *researcher* is the page reader as it is set up, asking the built-in one first.

    Any object can say that it is of some version, and what the first one returns, the
    reader passes on.
    """
    if type(researcher) is not PageReader or not researcher.is_configured(config):
        return False
    first: Any = researcher._first
    while type(first) is partial:
        first = first.func
    return first is coordinate_request_researcher


class _Settling:
    """Gives a recommended answer without a person, where that is allowed (athenaeum#4361).

    :meth:`settle` is the only way a recommendation is ever submitted. It asks every
    question again for every item, and any error is a no.
    """

    def __init__(
        self,
        store: StorageFacade,
        config: dict[str, Any] | None,
        researcher: TriageResearcher | None,
        pages: PageMap,
        report: TriageReport,
        *,
        dry_run: bool,
    ) -> None:
        self._store = store
        self._config = config
        self._pages = pages
        self._report = report
        self._dry_run = dry_run
        self.kinds = resolve_triage_auto_settle(config)
        #: The version that was measured, and whether it is the one that is asked now. The
        #: type is checked, since any object can say that it is of some version.
        self._version = configured_version(config) if self.kinds else ""
        self._measured = _is_the_reader(researcher, config)

    def _check_coordinate(self, decision_id: str, value: str, judged: dict[str, str]) -> str:
        store, config = self._store, self._config
        code, _message, plan = validate_coordinate_answer(
            store, decision_id=decision_id, verdict=value, config=config
        )
        if code is not None:
            return NOT_SETTLED_INVALID
        if challenged_pairs(store, [step[0] for step in plan]):
            return NOT_SETTLED_CHALLENGED
        return gate.writes_refusal(
            plan, gate.read_meta, resolve_dimensions(config)
        ) or gate.pages_as_judged(plan, {uid: {seen} for uid, seen in judged.items()})

    def _check(
        self,
        item: dict[str, Any],
        source: dict[str, Any],
        value: str,
        confidence: str,
        judged: dict[str, str],
        state_digest: str,
    ) -> tuple[str, str, str]:
        """``(why not, answer class, the fingerprint to submit with)``."""
        store, config = self._store, self._config
        kind = item_kind(source) or ""
        if kind not in self.kinds:
            return gate.NOT_LISTED, "", ""
        if not self._measured:
            return gate.NOT_THE_READER, "", ""
        given = answer_class(source, value, config=config) or ""
        if why := gate.not_eligible(kind, given, confidence, config):
            return why, given, ""
        decision_id = str(source.get("id"))
        if was_settled(store, decision_id):
            return NOT_SETTLED_TWICE, given, ""
        if kind == KIND_MERGE:
            why = "" if value == MERGE_APPROVAL else gate.NOT_REVERSIBLE
        else:
            why = self._check_coordinate(decision_id, value, judged)
        if why:
            return why, given, ""
        why, _figure = gate.standing(
            store,
            kind=kind,
            answer_class=given,
            confidence=confidence,
            researcher_version=self._version,
            config=config,
            unsaved=lambda: live_comparison(store, config=config),
        )
        if why:
            return why, given, ""
        # Last: reading the item may have taken the model a while.
        decision_type = str(source.get("type") or "")
        live = LiveQueue(store, config)
        now = live.item(decision_type, decision_id)
        if now is None or state_digest_for(now) != state_digest:
            return NOT_SETTLED_CHANGED, given, ""
        if kind == KIND_MERGE and (why := settle_refusal(now, store, judged, config)):
            return why, given, ""
        current = live.fingerprints(decision_type, decision_id)
        shown = str(item.get("fingerprint") or "")
        fingerprint = shown if shown in current else min(current)
        if (
            other_answer_on_disk(store, decision_id)
            or _answer_waiting(store, decision_id, decision_type, config)[0]
        ):
            return NOT_SETTLED_ANSWERED, given, ""
        return "", given, fingerprint

    def settle(
        self,
        item: dict[str, Any],
        source: dict[str, Any],
        *,
        value: str,
        confidence: str,
        basis: list[dict[str, str]],
        state_digest: str,
        remember: Callable[[], None] = lambda: None,
    ) -> tuple[str, TriageOutcome | None]:
        """Submit *value* for *item* if nothing speaks against it.

        Returns ``("", outcome)`` when it was submitted, or in a dry run would be, and
        ``(why not, None)`` otherwise. *basis* are the pages it was judged on, and
        *remember* stores the recommendation in its ledger, which comes first.
        """
        try:
            judged = {b["uid"]: b["hash"] for b in basis}
            why, given, fingerprint = self._check(
                item, source, value, confidence, judged, state_digest
            )
            outcome = None if why else self._submit(
                item, source, value, confidence, given, judged, fingerprint, remember
            )
        except _PASS_FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - what cannot be checked is not settled
            log.warning(
                "triage: %s is not settled, a check failed (%s)",
                source.get("id"),
                type(exc).__name__,
            )
            why, outcome = NOT_SETTLED_ERROR, None
        if outcome is None:
            why = why or NOT_SETTLED_REFUSED
            self._report.not_settled[why] += 1
        return why, outcome

    def _submit(
        self,
        item: dict[str, Any],
        source: dict[str, Any],
        value: str,
        confidence: str,
        given: str,
        judged: dict[str, str],
        fingerprint: str,
        remember: Callable[[], None],
    ) -> TriageOutcome | None:
        """Record the answer, offer it to the sampler, then submit it.

        In this order, so that a run cut short leaves a record without an answer and never
        an answer without a record.
        """
        store, version = self._store, self._version
        outcome = TriageOutcome(
            str(source.get("id")),
            str(source.get("type") or ""),
            ROUTING_COMPETENCE,
            ACTION_SETTLED_DRY_RUN if self._dry_run else ACTION_SETTLED,
            decided_by=f"{TRIAGE_DECIDED_BY_PREFIX}{version}",
        )
        if self._dry_run:
            return outcome
        kind = item_kind(source) or ""
        remember()
        append_settled(
            store, Settled(outcome.decision_id, kind, given, confidence, version, judged)
        )
        sampled = sample_triage_decision(
            store,
            proposal_id=outcome.decision_id,
            verdict=value,
            reason=f"decided_by: {outcome.decided_by}; settled without a person",
            item_kind=kind,
            answer_class=given,
            confidence=confidence,
            researcher_version=version,
            sources=_answered_pages(store, item, self._pages),
            every=confirmed_count(store, kind, version)
            < resolve_triage_confirm_first(self._config),
            config=self._config,
        )
        submission = submit_answer(
            store,
            decision_id=outcome.decision_id,
            decision_type=outcome.decision_type,
            answer={"verdict": value},
            config=self._config,
            shown_fingerprint=fingerprint,
            adapter=SETTLED_ADAPTER,
        )
        if sampled is not None:
            outcome.sampled, outcome.audit_id = True, str(sampled["id"])
        if submission.ok:
            outcome.answer_path = submission.path
            return outcome
        log.warning(
            "triage: %s was not settled (%s)", outcome.decision_id, submission.error_code
        )
        if outcome.audit_id is not None:
            record_audit_not_applicable(
                store, audit_id=outcome.audit_id, note="the answer was not submitted"
            )
        return None

    def summary(self) -> list[dict[str, Any]]:
        return settling_now(self._store, self._config, measured=self._measured)


def settling_now(
    store: StorageFacade, config: dict[str, Any] | None, *, measured: bool
) -> list[dict[str, Any]]:
    """Whether each answer listed in ``triage.auto_settle`` may be settled now.

    With the counts and, in ``why_not``, the reason. *measured* says whether the page reader
    is the researcher that is asked. Writes nothing.
    """
    found = []
    kinds = resolve_triage_auto_settle(config)
    for kind, given in REVERSIBLE_ANSWERS:
        if kind not in kinds:
            continue
        try:
            why, figure = gate.standing(
                store,
                kind=kind,
                answer_class=given,
                confidence=CONFIDENCE_HIGH,
                researcher_version=configured_version(config),
                config=config,
                unsaved=lambda: live_comparison(store, config=config),
            )
        except _PASS_FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - said, not hidden
            log.warning("triage: cannot read the figures (%s)", type(exc).__name__)
            why, figure = NOT_SETTLED_ERROR, None
        found.append(
            {
                "kind": kind,
                "answer_class": given,
                "counted": figure.counted if figure else 0,
                "agreed": figure.agreed if figure else 0,
                "why_not": why or ("" if measured else gate.NOT_THE_READER),
            }
        )
    return found


def run_triage(
    store: StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    researcher: TriageResearcher | None = None,
    dry_run: bool = False,
) -> TriageReport:
    """Walk the unified decision queue once; prepare authority items, offer
    competence items in :data:`RECOMMENDABLE` to *researcher*, then submit
    what it resolves or store what it recommends or declines.

    ``researcher`` defaults to :func:`coordinate_request_researcher`. A result
    stored for this item state, these basis pages and this researcher version is
    reused without calling it (athenaeum#4353).
    ``dry_run=True`` runs the researcher and records what WOULD happen
    (:data:`ACTION_ABSORBED_DRY_RUN`, :data:`ACTION_RECOMMENDED_DRY_RUN`)
    without submitting, sampling, storing or withdrawing anything.

    A :class:`TriageResolution` is submitted only for
    :data:`RESEARCHABLE_DECISION_TYPES`; for any other type it is refused. One
    that the built-in deterministic researcher does not give as well has to pass
    the same check as a recommendation (:class:`_Settling`), whatever object
    returned it.
    One item's researcher failure never stops the pass.

    Routing is read from the item's own already-framed ``routing`` field
    (every item from :func:`athenaeum.decisions.list_pending_decisions` has
    one), falling back to :func:`athenaeum.decision_framing.routing_for`
    for a hand-built item dict in a test that omits it.

    A researcher that calls a model may carry ``items_read``, ``cost_usd`` and
    ``cost_billed``, which are copied to the report, and ``finish``, which is
    called when the pass ends, however it ends (athenaeum#4355).
    """
    finish = getattr(researcher, "finish", None)
    try:
        report = _run_pass(store, config=config, researcher=researcher, dry_run=dry_run)
    finally:
        if finish is not None:
            finish()
    report.items_read = getattr(researcher, "items_read", 0)
    report.cost_usd = getattr(researcher, "cost_usd", 0.0)
    report.cost_billed = getattr(researcher, "cost_billed", None)
    return report


def _run_pass(
    store: StorageFacade,
    *,
    config: dict[str, Any] | None,
    researcher: TriageResearcher | None,
    dry_run: bool,
) -> TriageReport:
    """The walk of :func:`run_triage`."""
    pages = PageMap(store)
    views = _AnswerViews(store, config, pages)
    report = TriageReport()
    settling = _Settling(store, config, researcher, pages, report, dry_run=dry_run)
    active_researcher: TriageResearcher = researcher or coordinate_request_researcher
    version = bounded(str(getattr(active_researcher, "version", "") or ""), MAX_REF_CHARS)
    if version.startswith("page-reader:") and not _is_the_reader(researcher, config):
        # What it recommends must not pass for the page reader's later (athenaeum#4361).
        # Looked at as it is stored, and rows are stored under this version only.
        version = bounded(f"not-the-{version}", MAX_REF_CHARS)
    deterministic = active_researcher is coordinate_request_researcher
    if deterministic:
        active_researcher = partial(coordinate_request_researcher, pages=pages)
    ledger: dict[tuple[str, str, str], dict[str, Any]] | None = None

    def listing() -> list[dict[str, Any]]:
        # The same caps the CLI listings use: a different cap changes a merge
        # item's payload, and with it the digest a recommendation is stored at.
        return list_pending_decisions(
            store,
            max_sources_per_merge=resolve_decisions_max_sources_per_merge(config),
            max_item_context_tokens=resolve_decisions_max_item_context_tokens(config),
        )

    items = listing()
    # The same items before framing: what a state digest is computed from
    # (listing may rewrite vault references in a payload).
    unframed = {
        str(i.get("id")): i
        for i in collect_unframed_decisions(
            store, max_sources_per_merge=resolve_decisions_max_sources_per_merge(config)
        )
    }
    if not dry_run and _withdraw_stale(store, unframed, config, pages, views):
        items = listing()  # fingerprints changed; answer against the new ones

    for item in items:
        decision_id = str(item.get("id") or "")
        decision_type = str(item.get("type") or "")
        routing = str(item.get("routing") or routing_for(decision_type))

        def record(action: str, **extra: Any) -> None:
            report.outcomes.append(
                TriageOutcome(decision_id, decision_type, routing, action, **extra)
            )

        if routing != ROUTING_COMPETENCE:
            record(ACTION_PREPARED)
            continue

        if decision_type not in RECOMMENDABLE:
            # ``audit`` above all: see the module docstring.
            record(ACTION_ESCALATED)
            continue

        blocked, check_error = _answer_waiting(store, decision_id, decision_type, config, views)
        if blocked:
            record(ACTION_SKIPPED, error_code=check_error)
            continue

        source = unframed.get(decision_id)
        if source is None:
            record(ACTION_FAILED, error_code="item_gone")
            continue
        state_digest = state_digest_for(source)

        try:
            if ledger is None:
                ledger = _ledger_index(store)
            row = ledger.get((decision_id, state_digest, version))
            if row is not None and _basis_is_current(store, row, pages):
                if "decline_reason" in row:
                    if not dry_run:
                        _withdraw_shown(store, source)
                    record(ACTION_ESCALATED, declined=True)
                    continue
                if basis_of(row):
                    if settling.kinds:
                        _why, settled = settling.settle(
                            item,
                            source,
                            value=row["value"],
                            confidence=row["confidence"],
                            basis=basis_of(row),
                            state_digest=state_digest,
                        )
                        if settled is not None:
                            report.outcomes.append(settled)
                            continue
                    if dry_run:
                        record(ACTION_RECOMMENDED_DRY_RUN)
                    elif _set_recommendation(store, source, _shown_part(row)):
                        record(ACTION_RECOMMENDED)
                    else:
                        record(ACTION_FAILED, error_code="recommendation_not_stored")
                    continue
        except _PASS_FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad item must not stop the pass
            log.warning("triage: could not reattach on %s: %s", decision_id, type(exc).__name__)
            record(ACTION_FAILED, error_code="recommendation_not_stored")
            continue

        stored_fields: dict[str, Any] = {}
        recommendation: dict[str, Any] | None = None
        dropped = 0
        try:
            resolution = active_researcher(item, store, config=config)
            if isinstance(resolution, TriageRecommendation):
                recommendation, dropped = _recommendation_record(item, store, resolution, pages)
                stored_fields = {
                    "answer_class": answer_class(source, resolution.value, config=config) or "",
                    **recommendation,
                }
            elif isinstance(resolution, TriageDecline):
                stored_fields = {
                    "answer_class": "",
                    "decline_reason": reason_code(resolution.reason),
                    "basis": _basis_rows(_read_basis(store, resolution.basis, pages)),
                }
        except _PASS_FATAL:
            raise
        except TriageNotReached as stop:
            record(ACTION_NOT_REACHED, error_code=stop.reason)
            continue
        except TriageWouldRead:
            record(ACTION_WOULD_READ)
            continue
        except TriageReadFailed as failed:
            log.warning("triage: no result for %s (%s)", decision_id, failed.reason)
            record(ACTION_FAILED, error_code=failed.reason)
            continue
        except Exception as exc:  # noqa: BLE001 - one bad item must not stop the pass
            log.warning(
                "triage: researcher failed on %s (%s): %s", decision_id, type(exc).__name__, exc
            )
            record(ACTION_FAILED, error_code="researcher_error")
            continue

        if resolution is None:
            record(ACTION_ESCALATED)
            continue

        if isinstance(resolution, (TriageRecommendation, TriageDecline)):
            result_row = {
                "at": now_iso(),
                "id": decision_id,
                "type": decision_type,
                "kind": item_kind(source) or "",
                "researcher_version": version,
                "state_digest": state_digest,
                **stored_fields,
            }
            if recommendation is not None and settling.kinds:
                _why, settled = settling.settle(
                    item,
                    source,
                    value=recommendation["value"],
                    confidence=recommendation["confidence"],
                    basis=recommendation["basis"],
                    state_digest=state_digest,
                    remember=partial(append_recommendation, store, result_row),
                )
                if settled is not None:
                    settled.quotes_dropped = dropped
                    report.outcomes.append(settled)
                    continue
            if dry_run:
                if recommendation is None:
                    record(ACTION_ESCALATED, declined=True)
                else:
                    record(ACTION_RECOMMENDED_DRY_RUN, quotes_dropped=dropped)
                continue
            try:
                # Ledger first: a refused write then leaves nothing displayed.
                append_recommendation(store, result_row)
                if recommendation is None:
                    _withdraw_shown(store, source)
                    written = True
                else:
                    written = _set_recommendation(store, source, recommendation)
            except _PASS_FATAL:
                raise
            except Exception as exc:  # noqa: BLE001 - a ScreeningError fails this item only
                log.warning(
                    "triage: could not store on %s: %s", decision_id, type(exc).__name__
                )
                written = False
            if not written:
                record(ACTION_FAILED, error_code="recommendation_not_stored")
            elif recommendation is None:
                record(ACTION_ESCALATED, declined=True)
            else:
                record(ACTION_RECOMMENDED, quotes_dropped=dropped)
            continue

        if item_kind(item) == KIND_QUESTION_FOLD:
            log.warning("triage: a fold question is never answered by triage")
            record(ACTION_REFUSED, error_code="fold_not_absorbable")
            continue

        if decision_type not in RESEARCHABLE_DECISION_TYPES:
            log.warning("triage: a %s item is never answered by triage", decision_type)
            record(ACTION_REFUSED, error_code="type_not_absorbable")
            continue

        own: TriageResolution | None = resolution
        if not deterministic:
            try:
                own = coordinate_request_researcher(item, store, config=config, pages=pages)
            except (OSError, ValueError):  # a page that cannot be read
                own = None
        if own is None or own.verdict != resolution.verdict:
            # Not what the pages already say, so the exemption does not cover it.
            why, settled = settling.settle(
                item,
                source,
                value=resolution.verdict,
                confidence=resolution.confidence,
                basis=[],  # it names no page it was judged on
                state_digest=state_digest,
            )
            if settled is not None:
                report.outcomes.append(settled)
            else:
                record(ACTION_REFUSED, error_code=why)
            continue
        resolution = own
        if was_settled(store, decision_id):
            # The values may be those of a settled answer that was then stopped, and the
            # bar would not have been asked about them (athenaeum#4361).
            record(ACTION_ESCALATED)
            continue

        decided_by = f"{TRIAGE_DECIDED_BY_PREFIX}{resolution.ref}"
        verdict_to_submit = _verdict_text_for_submission(item, resolution, decided_by)

        if dry_run:
            report.outcomes.append(
                TriageOutcome(
                    decision_id,
                    decision_type,
                    routing,
                    ACTION_ABSORBED_DRY_RUN,
                    decided_by=decided_by,
                )
            )
            continue

        submission = submit_answer(
            store,
            decision_id=decision_id,
            decision_type=decision_type,
            answer={"verdict": verdict_to_submit},
            config=config,
            shown_fingerprint=str(item.get("fingerprint") or ""),
            page_names=pages.all_names,
        )
        if not submission.ok:
            log.warning(
                "triage: submission refused for %s (%s): %s",
                decision_id,
                submission.error_code,
                submission.message,
            )
            report.outcomes.append(
                TriageOutcome(
                    decision_id,
                    decision_type,
                    routing,
                    ACTION_REFUSED,
                    error_code=submission.error_code,
                )
            )
            continue

        outcome = TriageOutcome(
            decision_id,
            decision_type,
            routing,
            ACTION_ABSORBED,
            decided_by=decided_by,
            answer_path=submission.path,
        )
        sampled_record = sample_triage_decision(
            store,
            proposal_id=decision_id,
            verdict=verdict_to_submit,
            reason=f"decided_by: {decided_by}; {resolution.rationale}",
            item_kind=item_kind(source) or "",
            answer_class=answer_class(source, resolution.verdict, config=config) or "",
            confidence=resolution.confidence,
            # One without a version is known by its name, so an overturn is traced.
            researcher_version=version or resolution.ref,
            sources=_answered_pages(store, item, pages),
            config=config,
        )
        if sampled_record is not None:
            outcome.sampled = True
            outcome.audit_id = str(sampled_record["id"])
        report.outcomes.append(outcome)

    if settling.kinds:
        report.settling = settling.summary()
    return report


__all__ = [
    "DETERMINISTIC_REF",
    "TRIAGE_DECIDED_BY_PREFIX",
    "RESEARCHABLE_DECISION_TYPES",
    "RECOMMENDABLE",
    "ACTION_PREPARED",
    "ACTION_ABSORBED",
    "ACTION_ABSORBED_DRY_RUN",
    "ACTION_ESCALATED",
    "ACTION_REFUSED",
    "ACTION_RECOMMENDED",
    "ACTION_RECOMMENDED_DRY_RUN",
    "ACTION_FAILED",
    "ACTION_SKIPPED",
    "ACTION_NOT_REACHED",
    "ACTION_WOULD_READ",
    "ACTION_SETTLED",
    "ACTION_SETTLED_DRY_RUN",
    "TriageDecline",
    "TriageEvidence",
    "TriageRecommendation",
    "TriageResolution",
    "TriageResearcher",
    "TriageSubmission",
    "TriageOutcome",
    "TriageReport",
    "coordinate_request_researcher",
    "submit_answer",
    "run_triage",
    "settling_now",
]
