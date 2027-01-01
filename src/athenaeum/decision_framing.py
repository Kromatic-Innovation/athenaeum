# SPDX-License-Identifier: Apache-2.0
"""Framed, effort-capped decision items (issue athenaeum#717).

:mod:`athenaeum.decisions` already joins every human-decision surface into
ONE outbound queue, and :mod:`athenaeum.decision_answers` makes the path back
in uniform. What neither of them did was make an item *answerable within a
bounded amount of human effort* — and that, not the item count, is what
actually stalls the queue.

The origin failure is precise and was re-measured against the live corpus on
2026-10-06: the merge surface alone held 817 unresolved proposals (724
fold-into-existing, 93 create-merged) and the question surface a further 322.
That backlog did not sit undrained because 1,139 is a large number. It sat
undrained because each item cost several full page bodies of reading to
decide. **Human decision load is bounded in EFFORT, not count.** An
items/day budget alone is gameable by construction, because batching lets a
system size its own items; so the budget this module enforces the first and
hardest part of is a *per-item context cap*.

This module adds two things to every item the unified queue emits.

**1. Framing.** An item is only answerable if it states what is being asked
and what answering it costs. Each framed item carries:

``summary``
    The plain-language question. This is the EXISTING field — every
    ``*_to_decision`` builder in :mod:`athenaeum.decisions` already phrases
    one ("Merge these N pages into one? — …"), and that rule
    (never show a raw cosine; phrase it as something a human can answer)
    predates this module. Framing does not add a second, redundant question
    field; it adds the five below *around* it.
``context_bundle``
    The minimal context needed to answer, as structured data — never a
    free-text blob. This is what the cap is measured against.
``proposed_default``
    ``{"action": ..., "consequences": ...}`` — what happens if the human
    never answers. Every default here is the CONSERVATIVE one (leave the
    corpus as it is), because an unanswered item must not be able to enact
    a change by timing out.
``reversibility``
    One of :data:`REVERSIBILITY_CLASSES`. Humans are the arbiters of
    irreversible decisions; knowing which bucket an item is in is what lets
    a triage agent (a later child of this epic) absorb the reversible ones.
``response_schema``
    A JSON Schema for a valid answer, so an answer can be machine-validated
    rather than interpreted. :func:`validate_answer` applies it;
    :mod:`athenaeum.decision_answers` calls that on the inbound path, so a
    malformed answer is refused at the boundary instead of half-applied.
``escalation_rationale``
    What, specifically, could not be determined without a human. This is the
    field that makes the queue auditable: an item with no statable rationale
    is an item that should not have been escalated.
``routing``
    :data:`ROUTING_AUTHORITY` (only the owner may decide — a question of
    permission, not of knowledge) or :data:`ROUTING_COMPETENCE` (the system
    could not work it out). The distinction matters for measurement, not
    just bookkeeping: authority items reaching a human are the queue working
    as designed, so they must be countable SEPARATELY from competence
    escalations, or a shrinking competence rate can be faked by relabelling.

**2. The per-item context cap, enforced in code.** An item whose context
bundle exceeds :func:`athenaeum.decision_settings.resolve_decisions_max_item_context_tokens`
may not enter the queue as an oversized item. :func:`frame_decision` applies
a two-step remedy, in this order:

1. **Decompose** — shrink the bundle deterministically (see
   :data:`_SHRINK_ORDER`): drop the parts that are bulk rather than signal,
   largest-payoff first, re-measuring after each step. A decomposed item is
   still a normal, answerable item; it is flagged ``context_decomposed:
   True`` and records what was dropped, so nothing is silently lost.
2. **Escalate as a scheduled review** — if even the irreducible pointer
   bundle is over cap, the item is admitted with
   ``routing = ``:data:`ROUTING_SCHEDULED_REVIEW`, a pointer-only bundle, and
   a ``context_overflow`` record. It is explicitly NOT presented as a
   one-screen decision, because it isn't one; it is work to be scheduled.

Either way the invariant holds: **no item enters the queue carrying an
over-cap context bundle.** :func:`frame_decision` is the single admission
gate, which is also deliberately the right seam for the cap to be checked
*after* batching rather than before — a batched item is one item and passes
through here exactly once, so batching can never be used to slip oversized
context past the cap by sizing its own members.

Layering: L4 domain/pipeline module. It is consumed by
:mod:`athenaeum.decisions` (the outbound view) and
:mod:`athenaeum.decision_answers` (the inbound answer path), and imports only
L3 services (:mod:`athenaeum.context` for the token estimator) plus stdlib
and ``jsonschema``. It owns no queue's storage format and mutates nothing —
framing is a pure function of an item dict.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from typing import Any

from athenaeum.calibration import (
    TRIAGE_REVIEW_CONFIRM,
    TRIAGE_REVIEW_OVERTURN,
    TRIAGE_REVIEW_WORDS,
    TRIAGE_TIER_NAME,
)
from athenaeum.context import estimate_tokens
from athenaeum.merge_drop_guard import ACCEPT_LOSS_VERDICT
from athenaeum.note_rights import OPT_OUT

# ---------------------------------------------------------------------------
# Reversibility classes
# ---------------------------------------------------------------------------

#: Undoing the decision costs nothing but a second answer — no corpus content
#: is destroyed and no external side effect fires.
REVERSIBILITY_REVERSIBLE = "reversible"

#: Undoable, but only by doing real work: the decision enacts a change whose
#: inverse exists and is supported (e.g. a fold, which athenaeum#716 made
#: reversible by leaving the source as a tombstone rather than deleting it).
REVERSIBILITY_REVERSIBLE_WITH_WORK = "reversible-with-work"

#: No supported inverse. These are the decisions a human must arbitrate.
REVERSIBILITY_IRREVERSIBLE = "irreversible"

#: Every valid value of a framed item's ``reversibility``, cheapest first.
REVERSIBILITY_CLASSES = (
    REVERSIBILITY_REVERSIBLE,
    REVERSIBILITY_REVERSIBLE_WITH_WORK,
    REVERSIBILITY_IRREVERSIBLE,
)

# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

#: The system could not work the answer out. Reaching a human is a gap.
ROUTING_COMPETENCE = "competence"

#: Only the owner may decide — a question of permission, not of knowledge.
#: Reaching a human here is the queue working as designed, so these are
#: counted separately from competence escalations.
ROUTING_AUTHORITY = "authority"

#: The item's irreducible context is still over the per-item cap, so it is
#: not a one-screen decision at all. Admitted as scheduled work, never as a
#: queue item a human is expected to answer in a sitting.
ROUTING_SCHEDULED_REVIEW = "scheduled-review"

ROUTING_CLASSES = (ROUTING_COMPETENCE, ROUTING_AUTHORITY, ROUTING_SCHEDULED_REVIEW)

# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------

_NOTE_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": "Optional free text recorded with the answer.",
}

#: A free-text answer (the question/contradiction surface: the answer IS the
#: resolution text, which is then ingested as a claim).
_SCHEMA_FREE_TEXT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "minLength": 1,
            "description": "The resolution, in the operator's own words.",
        },
        "note": _NOTE_PROPERTY,
    },
    "required": ["verdict"],
    "additionalProperties": False,
}


#: A ``coordinate`` answer (issue athenaeum#1993): the human supplies a value
#: for one or more separator dimensions, for one or both members of one or
#: more pairs in a batch (:func:`athenaeum.verdict_effects.queue_coordinate_batch`).
#:
#: ``verdict`` stays a plain, non-empty STRING here -- not a nested object --
#: because the existing inbound plumbing enforces that shape at BOTH ends
#: regardless of decision type: :func:`athenaeum._cmd_decisions._cmd_answer`
#: forwards only ``str(parsed["verdict"])`` into the on-disk answer file, and
#: :func:`athenaeum.decision_answers._load_decision_answer` rejects a
#: ``verdict`` that is not ``isinstance(..., str)``. So a coordinate answer's
#: REAL structure -- which pair(s), which dimension(s), which page id(s) --
#: travels as a JSON-encoded string inside that one field, e.g.::
#:
#:     {"verdict": "{\\"answers\\": [{\\"pair\\": \\"a+b\\", \\"dimensions\\": "
#:                  "{\\"subject\\": {\\"a\\": \\"alice\\"}}}]}"}
#:
#: This schema only gates the OUTER shape (a non-empty string), which is all
#: :func:`validate_answer` / :func:`shape_errors_only` can check without
#: parsing it. The decoded payload's REAL structural contract is
#: :data:`_SCHEMA_COORDINATE_PAYLOAD`, applied by
#: :func:`validate_coordinate_payload` -- called from
#: :mod:`athenaeum.decision_answers`'s coordinate applier, after
#: ``json.loads``, before anything is written.
_SCHEMA_COORDINATE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "minLength": 1,
            "description": (
                "A JSON-encoded object: {\"answers\": [{\"pair\": "
                "\"<pair_key, exactly as queued>\", \"dimensions\": "
                "{\"<dimension-name>\": {\"<page-id>\": <value>, ...}}}]}. "
                "Supply a value only for the page id(s)/dimension(s) you "
                "are answering; the rest are left unset. Or the bare word "
                "\"dismiss\" to close the item as out of scope without "
                "writing any coordinate (put the reason in note)."
            ),
        },
        "note": _NOTE_PROPERTY,
    },
    "required": ["verdict"],
    "additionalProperties": False,
}

#: The REAL structural contract for a decoded ``coordinate`` answer payload
#: (issue athenaeum#1993) -- see :data:`_SCHEMA_COORDINATE`'s docstring for
#: why this is a SEPARATE schema from the one :func:`response_schema_for`
#: publishes. Each ``answers[]`` entry names one queued pair (``pair``, the
#: exact ``pair_key`` string the batch's machine-parseable marker carries --
#: see :func:`athenaeum.verdict_effects.parse_coordinate_batch_members`) and
#: a non-empty map of dimension name -> {page id: value}. Which page ids are
#: VALID for a given ``pair`` (its own two members) and which dimensions the
#: batch actually named are both instance-specific facts a static schema
#: cannot express -- :mod:`athenaeum.decision_answers`'s applier checks
#: those against the batch's own recovered members before writing anything.
_SCHEMA_COORDINATE_PAYLOAD: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "pair": {"type": "string", "minLength": 1},
                    "dimensions": {
                        "type": "object",
                        "minProperties": 1,
                        "additionalProperties": {
                            "type": "object",
                            "minProperties": 1,
                        },
                    },
                },
                "required": ["pair", "dimensions"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["answers"],
    "additionalProperties": False,
}


def validate_coordinate_payload(payload: Any) -> list[str]:
    """Validate a decoded ``coordinate`` answer payload against
    :data:`_SCHEMA_COORDINATE_PAYLOAD`. Mirrors :func:`validate_answer`'s
    contract exactly: returns a list of human-readable errors, empty when
    valid. ``payload`` that is not even a ``dict`` (a malformed
    ``json.loads`` result -- a bare list, string, or number) is refused
    without handing a non-mapping to :mod:`jsonschema`.
    """
    if not isinstance(payload, dict):
        return ["<payload>: must be a JSON object"]
    import jsonschema

    validator = jsonschema.Draft202012Validator(_SCHEMA_COORDINATE_PAYLOAD)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    return [
        f"{'/'.join(str(p) for p in error.path) or '<payload>'}: {error.message}"
        for error in errors
    ]


#: Issue athenaeum#2526: the ``conflict_type`` a ``question`` item carries
#: when the short-name guard (athenaeum#1173) suppressed a Tier-3 create for a
#: short, generic name and parked the observation instead of losing it (see
#: :data:`athenaeum.tiers.NOTICE_CLASS_CONFLICT_TYPES`). A plain literal, not
#: imported from :mod:`athenaeum.tiers` — this module never imports the
#: tier pipeline, matching :data:`WIDEN_CANDIDATES_LABEL`'s own "the lowest
#: layer that needs to read it" placement above. Duplicated as a literal
#: in :mod:`athenaeum.answer_ingest` (its own ``_NO_SOURCE_WRITEBACK`` set) rather
#: than imported, for the same reason :mod:`athenaeum.answers`'s own
#: ``FOLD_CONFLICT_TYPE`` is a local literal and not imported from anywhere
#: else either.
SHORT_NAME_ESCALATED_CONFLICT_TYPE = "short_name_escalated"

#: Issue athenaeum#3556: the reserved ``verdict`` that dismisses an item as out
#: of scope instead of resolving it (a short-name notice: archive the parked
#: observation without attaching it to any page). One constant so every
#: decision type that grows a dismissal reads the same token.
DISMISS_VERDICT = "dismiss"

#: ``conflict_type`` of the question about a withheld value (athenaeum#4000).
PRIVACY_VALUE_CONFLICT_TYPE = "privacy-value"
#: The same for a whole frontmatter field, with the offer of a rule for the field.
PRIVACY_RULE_CONFLICT_TYPE = "privacy-rule"
#: The same for several values of one page at once.
PRIVACY_GROUP_CONFLICT_TYPE = "privacy-values"
#: The answers to them. ``approve`` and ``reject`` are about the rule; both keep the value
#: private.
PRIVATE_VERDICT, NOT_PRIVATE_VERDICT = "private", "not private"
RULE_VERDICT, NO_RULE_VERDICT = "approve", "reject"
ONE_BY_ONE_VERDICT = "one by one"
_PRIVACY_VERDICTS: dict[str, tuple[str, ...]] = {
    PRIVACY_GROUP_CONFLICT_TYPE: (PRIVATE_VERDICT, NOT_PRIVATE_VERDICT, ONE_BY_ONE_VERDICT),
    PRIVACY_VALUE_CONFLICT_TYPE: (PRIVATE_VERDICT, NOT_PRIVATE_VERDICT),
    PRIVACY_RULE_CONFLICT_TYPE: (RULE_VERDICT, NO_RULE_VERDICT, NOT_PRIVATE_VERDICT),
}
#: Both kinds of question about a withheld value.
PRIVACY_CONFLICT_TYPES = frozenset(_PRIVACY_VERDICTS)


def privacy_verdicts(conflict_type: str) -> tuple[str, ...]:
    """The answers to a question of *conflict_type*."""
    return _PRIVACY_VERDICTS.get(conflict_type, ())


def privacy_rule_of(source: str) -> str:
    """The rule a question about a withheld value names in its *source*; ``""`` for none."""
    return (source.split(":") + [""])[1]


def asks_about_values_of(text: str, uid: str) -> bool:
    """Whether *text*, of a question or a queue, has a question about withheld values that
    names the page *uid*, in its heading or in what it says: the page the values were on, or
    one they are on by now (:mod:`athenaeum.privacy_questions`). A question whose a contact
    value is (:mod:`athenaeum.pii_attribution`) is one too."""
    page = re.compile(rf"(?<![\w-]){re.escape(uid)}(?![\w-])")
    return bool(uid) and any(
        page.search(one) is not None
        for one in re.split(r"(?m)^(?=## )", text)
        if re.match(r'## [^\n]*(Entity: "withheld [a-z]+, |\(from attribution-suspect:)', one)
    )


#: The names in a question about the address of a sender, of the pages its note made
#: (:func:`athenaeum.tier0_marks.record_correspondent_contact`), and in one about a long note
#: (:func:`athenaeum.tiers.left_out_escalations`).
_PAGES_MADE = re.compile(
    r"\(created: (.*?)\); the address|created \d+ person pages \((.*?)\); cannot|"
    r"person page this file created \([\'\"](.*?)[\'\"]\)|"
    r"in more places than a merge is given: (.*?)\. Each got|"
    r"written to the pages of: (.*?)\. (?:A long note|A note is|The note was|Answering)",
    re.IGNORECASE | re.DOTALL,
)


def names_asked_about(text: str) -> list[str]:
    """The names that the questions in *text* are about: the one in each heading, and the lists
    that a question about a sender or a long note gives. One of these can hold several names."""
    heads = re.findall(r'(?m)^## \[[^\]\n]*\] (?:Entity|Merge): "(.*)"', text, re.IGNORECASE)
    lists = [next(filter(None, found), "") for found in _PAGES_MADE.findall(text)]
    return [name.replace('\\"', '"').strip() for name in (*heads, *lists)]


def read_privacy_verdict(conflict_type: str, answer: str) -> str | None:
    """Which of the answers to a question of *conflict_type* the text *answer* is, if any.

    The first line has to be the answer and nothing else: "not private, I think" is not one.
    """
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    word = re.sub(r"[\s_-]+", " ", lines[0]).strip(" .!`").casefold() if lines else ""
    return word if word in _PRIVACY_VERDICTS.get(conflict_type, ()) else None



#: The merge applier's own verdict vocabulary.
MERGE_VERDICTS = ("approve", "reject", "attach-as-subpage", "already-merged")


def read_merge_verdict(verdict: str) -> tuple[str, bool]:
    """A ``merge`` answer as the applier reads it: ``(decision, accept_loss)``.

    A decision outside :data:`MERGE_VERDICTS` is one the applier refuses.
    """
    decision = verdict.strip().lower()
    if decision == ACCEPT_LOSS_VERDICT:  # athenaeum#4152
        return "approve", True
    return decision, False


def is_coordinate_dismissal(verdict: str) -> bool:
    """Whether a ``coordinate`` *verdict* is the reserved dismissal (athenaeum#3560)."""
    return verdict.strip().lower() == DISMISS_VERDICT


def _question_schema() -> dict[str, Any]:
    """The ``question`` decision type's answer schema.

    Free text (:data:`_SCHEMA_FREE_TEXT`'s shape) plus an OPTIONAL ``name``
    property, declared here — at the type level, not only in the per-item
    narrowed schema :func:`response_schema_for_item` returns for a
    :data:`SHORT_NAME_ESCALATED_CONFLICT_TYPE` item — because this is also
    the schema :func:`validate_answer` checks an answer against at the two
    call sites that validate BEFORE an item's own ``conflict_type`` is in
    scope (``athenaeum._cmd_decisions._cmd_answer``, which only has
    ``args.type`` ("question") and the raw answer JSON; :func:`athenaeum.
    triage.submit_answer`, same shape). ``name`` is meaningful only when
    the item being answered is a short-name-collision notice (issue
    athenaeum#2526) — an optional qualified name to additionally rename the
    chosen target page to, through the athenaeum#2488 rename primitive. A
    stray ``name`` on an ordinary contradiction/widen question is
    schema-valid but inert: nothing reads it unless the item's own
    ``conflict_type`` is :data:`SHORT_NAME_ESCALATED_CONFLICT_TYPE` — see
    :mod:`athenaeum.decision_answers`'s ``_apply_short_name_escalated_answer``.
    """
    return {
        "type": "object",
        "properties": {
            "verdict": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "The resolution, in the operator's own words — or, for a "
                    "short-name-collision notice, the uid of the existing page "
                    "to attach the parked observation to."
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "Only meaningful for a short-name-collision notice: an "
                    "optional qualified replacement name for the target page "
                    "(the old name is kept in aliases:)."
                ),
            },
            "note": _NOTE_PROPERTY,
        },
        "required": ["verdict"],
        "additionalProperties": False,
    }


def _approve_reject_schema(*, description: str) -> dict[str, Any]:
    """A two-token ``approve``/``reject`` answer schema."""
    return {
        "type": "object",
        "properties": {
            "verdict": {
                "type": "string",
                "enum": ["approve", "reject"],
                "description": description,
            },
            "note": _NOTE_PROPERTY,
        },
        "required": ["verdict"],
        "additionalProperties": False,
    }


def _quarantine_schema() -> dict[str, Any]:
    """Answer schema for ``quarantine`` (athenaeum#3540).

    ``release`` / ``discard`` are the verdicts; ``approve`` (= release) and
    ``reject`` (= leave quarantined, a no-op) are the pre-applier vocabulary,
    kept so an answer written against the old presentation still applies.
    """
    return {
        "type": "object",
        "properties": {
            "verdict": {
                "type": "string",
                "enum": ["release", "discard", "approve", "reject"],
                "description": "release = move the file back to raw/ for a fresh "
                "ingestion attempt; discard = delete the quarantined file; "
                "approve = alias of release; reject = leave it quarantined.",
            },
            "note": _NOTE_PROPERTY,
        },
        "required": ["verdict"],
        "additionalProperties": False,
    }


def _page_recompile_schema() -> dict[str, Any]:
    """The three-verdict answer schema for ``page-recompile`` (issue
    athenaeum#2547 AC7).

    A third token rather than a free-text note, because
    ``approve-structure-only`` is a materially different instruction to the
    applier from ``approve``: it authorises the in-page restructure and
    withholds authorisation from anything that would touch ANOTHER page. In
    this slice that distinction is load-bearing in one direction only --
    cross-page moves have no applier yet (they are their own sibling issue
    under athenaeum#2525), so the verdict is what makes "apply only the part
    that exists" sayable instead of silently ignored.
    """
    return {
        "type": "object",
        "properties": {
            "verdict": {
                "type": "string",
                "enum": ["approve", "approve-structure-only", "reject"],
                "description": (
                    "approve = carry out the whole plan; "
                    "approve-structure-only = carry out only the in-page "
                    "restructure, authorising nothing that touches another "
                    "page; reject = discard the plan and leave the page "
                    "alone until it changes."
                ),
            },
            "note": _NOTE_PROPERTY,
        },
        "required": ["verdict"],
        "additionalProperties": False,
    }


def _merge_verdict_schema(*, description: str) -> dict[str, Any]:
    """The ``merge`` decision type's three-token answer schema.

    Issue athenaeum#2539: a fold decision's third outcome besides merge and
    reject — ``attach-as-subpage`` folds nothing and tombstones nothing; it
    sets the first-class parent/child relation (:mod:`athenaeum.page_relations`)
    between the proposal's target and its other source instead. Shaped like
    :func:`_approve_reject_schema` (same two required properties, same
    ``additionalProperties: False``) with one more enum token — deliberately
    NOT a three-value variant of :func:`_approve_rename_reject_schema`,
    which conditionally REQUIRES an extra ``name`` property for one of its
    tokens; ``attach-as-subpage`` needs no such extra property, so the
    simpler two-property shape still fits.
    """
    return {
        "type": "object",
        "properties": {
            "verdict": {
                "type": "string",
                "enum": [
                    "approve",
                    "attach-as-subpage",
                    "already-merged",
                    "reject",
                    ACCEPT_LOSS_VERDICT,
                ],
                "description": description,
            },
            "note": _NOTE_PROPERTY,
        },
        "required": ["verdict"],
        "additionalProperties": False,
    }


def _approve_rename_reject_schema(*, description: str) -> dict[str, Any]:
    """A three-token ``approve``/``rename``/``reject`` answer schema.

    Issue athenaeum#2015: a dimension proposal needs a verdict
    :func:`_approve_reject_schema` cannot express — a human may rename the
    drafted axis before ratifying it (the drafter's own name is a
    mechanical derivation, never a claimed-final one). ``name`` is
    REQUIRED when ``verdict == "rename"`` and forbidden otherwise, enforced
    via a conditional subschema rather than a bare optional property, so a
    ``rename`` answer with no new name is schema-invalid rather than
    silently falling back to the drafted name.

    Issue athenaeum#2016 (the ratification child): ``dimension-proposal`` now
    HAS an inbound applier
    (:func:`athenaeum.decision_answers._apply_dimension_proposal_answer`),
    registered in :data:`ANSWERABLE_AS` below — this schema is what that
    applier (and :func:`validate_answer`) checks a ``rename`` answer's
    ``name`` against.
    """
    return {
        "type": "object",
        "properties": {
            "verdict": {
                "type": "string",
                "enum": ["approve", "rename", "reject"],
                "description": description,
            },
            "name": {
                "type": "string",
                "description": "Required when verdict is 'rename': the operator-chosen "
                "replacement for the drafter's proposed dimension name.",
            },
            "note": _NOTE_PROPERTY,
        },
        "required": ["verdict"],
        "additionalProperties": False,
        "allOf": [
            {
                "if": {"properties": {"verdict": {"const": "rename"}}, "required": ["verdict"]},
                "then": {"required": ["name"]},
            },
            {
                "if": {
                    "properties": {"verdict": {"enum": ["approve", "reject"]}},
                    "required": ["verdict"],
                },
                "then": {"not": {"required": ["name"]}},
            },
        ],
    }


#: Per-decision-type framing metadata. Keyed by the ``type`` tag
#: :mod:`athenaeum.decisions` stamps on each item.
#:
#: ``reversibility`` / ``routing`` are stated per type rather than inferred,
#: because both are design judgements about what the decision DOES, which no
#: amount of payload inspection recovers. The reasoning for each is in the
#: ``rationale`` entry, which is also what seeds the item's
#: ``escalation_rationale``.
_TYPE_FRAMING: dict[str, dict[str, Any]] = {
    "question": {
        "reversibility": REVERSIBILITY_REVERSIBLE,
        "routing": ROUTING_COMPETENCE,
        "schema": _question_schema(),
        "default_action": "leave unresolved",
        "default_consequences": (
            "Both conflicting claims stay live; recall may surface either one, "
            "and the contradiction is re-detected on the next run."
        ),
        "rationale": (
            "The detector found claims it cannot rank: the sources carry no "
            "precedence order that settles which one holds."
        ),
    },
    "confirmation": {
        # The narrowed scope has already shipped, so undoing it means
        # building the alternative — real work, but a supported path.
        "reversibility": REVERSIBILITY_REVERSIBLE_WITH_WORK,
        "routing": ROUTING_AUTHORITY,
        "schema": _approve_reject_schema(
            description="approve = accept the narrowed scope; reject = the "
            "alternative is required.",
        ),
        "default_action": "accept the narrowed scope",
        "default_consequences": (
            "The alternative behaviour is not built, and no record is left "
            "that it was considered and declined."
        ),
        "rationale": (
            "An agent narrowed scope mid-build. Whether the narrower scope is "
            "acceptable is a question of what the operator wants, not of what "
            "the code can determine."
        ),
    },
    "merge": {
        # athenaeum#716 made a fold reversible: the folded source survives as
        # a tombstone, so the inverse (unfold) exists but costs work.
        "reversibility": REVERSIBILITY_REVERSIBLE_WITH_WORK,
        "routing": ROUTING_COMPETENCE,
        "schema": _merge_verdict_schema(
            description="approve = fold these sources together; "
            "attach-as-subpage = attach the other source under the target as "
            "a sub-page, folding nothing; already-merged = every source is "
            "already folded into one page, so close this with no fold and no "
            "ruling; reject = keep them separate.",
        ),
        "default_action": "reject (keep the pages separate)",
        "default_consequences": (
            "The pages stay separate, so recall can return either of two "
            "partial answers instead of one whole one. Nothing is destroyed."
        ),
        "rationale": (
            "Topic similarity is not sameness — the comparator could not "
            "establish that these pages describe the same thing rather than "
            "two things that merely read alike."
        ),
    },
    "retraction": {
        "reversibility": REVERSIBILITY_IRREVERSIBLE,
        "routing": ROUTING_AUTHORITY,
        "schema": _SCHEMA_FREE_TEXT,
        "default_action": "leave the downstream merge standing, flagged",
        "default_consequences": (
            "Content derived from a retracted observation stays readable in "
            "the corpus, flagged but not removed."
        ),
        "rationale": (
            "An observation was retracted after content was already derived "
            "from it. Whether that content may stand is a question about a "
            "person's data, which only its subject's authority settles."
        ),
    },
    "audit": {
        "reversibility": REVERSIBILITY_REVERSIBLE,
        "routing": ROUTING_COMPETENCE,
        "schema": _SCHEMA_FREE_TEXT,
        "default_action": "no review recorded",
        "default_consequences": (
            "The sampled decision is never checked, so the calibration rate "
            "it was drawn to measure is computed from a smaller sample."
        ),
        "rationale": (
            "This item is a deliberate SAMPLE, not a failure: it exists to "
            "measure how often the automated verdict is wrong, which cannot "
            "be measured without a human reading one."
        ),
    },
    "quarantine": {
        "reversibility": REVERSIBILITY_REVERSIBLE_WITH_WORK,
        "routing": ROUTING_AUTHORITY,
        "schema": _quarantine_schema(),
        "default_action": "leave quarantined",
        "default_consequences": (
            "The file is never ingested, so whatever it contains stays "
            "outside the corpus — including anything the corpus needs."
        ),
        "rationale": (
            "The file tripped a sensitivity or provenance gate. Whether its "
            "contents may enter the corpus is a permission question."
        ),
    },
    "proposed-rule": {
        "reversibility": REVERSIBILITY_REVERSIBLE,
        "routing": ROUTING_AUTHORITY,
        "schema": _approve_reject_schema(
            description="approve = adopt the rule; reject = discard it.",
        ),
        "default_action": "reject (do not adopt the rule)",
        "default_consequences": (
            "The pattern the rule was drafted from keeps recurring and keeps "
            "producing items in this queue."
        ),
        "rationale": (
            "A drafted rule changes how future intake is handled. Adopting "
            "policy is the operator's call, not the drafter's."
        ),
    },
    "auto-apply-threshold": {
        # Issue athenaeum#2018 (athenaeum#719 Plan step 6): approving only
        # widens a config-resolved floor (see
        # athenaeum.auto_apply_proposals' module docstring) -- it never
        # bypasses a decision already in flight. Reversible: a widened
        # floor can be reverted by an explicit operator config override at
        # any time, and nothing it touches is irreversible by construction.
        "reversibility": REVERSIBILITY_REVERSIBLE,
        "routing": ROUTING_AUTHORITY,
        "schema": _approve_reject_schema(
            description="approve = widen the resolver action's auto-apply "
            "confidence floor to the proposed value; reject = keep the "
            "current floor.",
        ),
        "default_action": "reject (keep the current auto-apply floor)",
        "default_consequences": (
            "The resolver keeps escalating the same share of this action's "
            "verdicts to a human even though audits suggest it is being "
            "too conservative."
        ),
        "rationale": (
            "Widening how much the resolver auto-applies without human "
            "review is a risk-tolerance decision backed by audit data, "
            "not something the calibration signal alone should decide."
        ),
    },
    "coordinate": {
        # Undoing a coordinate answer costs nothing but a second answer --
        # the same REVERSIBLE class "question" uses, for the same reason.
        "reversibility": REVERSIBILITY_REVERSIBLE,
        "routing": ROUTING_COMPETENCE,
        "schema": _SCHEMA_COORDINATE,
        "default_action": "leave the pair(s) underdetermined",
        "default_consequences": (
            "The pair(s)' verdict stays `underdetermined`; recall may "
            "surface either side, and nothing is auto-authorized to treat "
            "them as a settled merge or supersession until answered."
        ),
        "rationale": (
            "The comparator could not resolve a required separator "
            "dimension on one or both sides -- the missing coordinate, not "
            "a content judgement, is what blocked a verdict (issue "
            "athenaeum#715's `underdetermined` branch)."
        ),
    },
    "dimension-proposal": {
        # Issue athenaeum#2015 (athenaeum#719 Plan step 3): retiring a
        # mis-registered dimension re-nulls its coordinates (see
        # athenaeum.dimensions.retire_dimension_coordinate) -- it never
        # moves or deletes claim data -- so the class is REVERSIBLE, the
        # same as "question"/"coordinate", not REVERSIBLE_WITH_WORK.
        "reversibility": REVERSIBILITY_REVERSIBLE,
        # Registering a new axis is a policy decision about the registry
        # itself, like "proposed-rule" adopting a rule -- the operator's
        # call, not something the drafter's confidence settles.
        "routing": ROUTING_AUTHORITY,
        "schema": _approve_rename_reject_schema(
            description="approve = register the dimension as drafted; "
            "rename = register it under a different name (see 'name'); "
            "reject = discard the proposal.",
        ),
        "default_action": "reject (do not register the dimension)",
        "default_consequences": (
            "The recurring missing-dimension shape keeps recurring and "
            "keeps producing signal-mining candidates; no new axis is "
            "added to the registry."
        ),
        "rationale": (
            "The self-tuning loop detected a recurring missing-dimension "
            "shape and drafted a candidate axis from it. Whether to adopt "
            "a new dimension into the operator's registry is policy, not "
            "something the mining signal alone can decide."
        ),
    },
    "tier-movement-proposal": {
        # Issue athenaeum#2019 (athenaeum#719 Plan step 6): this is an ADVISORY
        # review flag, not a tier assignment -- athenaeum#1514 retired the
        # memory-tier vocabulary and its promote-on-use sweep, so there is
        # no tier left to move a claim into, and approving this today
        # changes nothing beyond the ledger record itself. Reversible is
        # therefore the honest class: there is no mutation to undo.
        "reversibility": REVERSIBILITY_REVERSIBLE,
        # Same reasoning as "proposed-rule"/"dimension-proposal": adopting
        # (or even just acknowledging) a usage-pattern finding as worth
        # acting on is the operator's call, not the drafter's confidence.
        "routing": ROUTING_AUTHORITY,
        "schema": _approve_reject_schema(
            description="approve = acknowledge the usage-pattern flag; "
            "reject = dismiss it.",
        ),
        "default_action": "leave unacknowledged",
        "default_consequences": (
            "The claim's low-reference usage pattern is never reviewed; it "
            "keeps being pushed at the same rate and keeps producing the "
            "same proposal on the next drafting pass."
        ),
        "rationale": (
            "A claim's push/reference counts crossed a configured "
            "low-value threshold. There is no automatic tier-movement "
            "executor (athenaeum#1514), so a human reviewing the pattern is the "
            "only available next step."
        ),
    },
    "policy-pack-edit": {
        # athenaeum#719's own AC states this directly: "Policy-pack edits are
        # proposal-only and never auto-applied -- policy changes are
        # irreversible-class decisions." A retention-pack rule governs
        # erasure-class classification for whole categories of future
        # content; unwinding a bad edit after content has already been
        # classified under it is not a simple undo. Same class as
        # "retraction" for the same reason: a consequential, not-cheaply-
        # reversible change to policy that governs other data.
        "reversibility": REVERSIBILITY_IRREVERSIBLE,
        "routing": ROUTING_AUTHORITY,
        "schema": _approve_reject_schema(
            description="approve = apply the proposed edit to the named "
            "policy pack; reject = discard the proposal.",
        ),
        "default_action": "reject (do not edit the policy pack)",
        "default_consequences": (
            "The named policy pack's rule table is unchanged; whatever "
            "classification gap or over/under-broad rule motivated the "
            "proposal persists."
        ),
        "rationale": (
            "A proposed edit to a retention-policy pack changes how future "
            "content is classified for erasure/retention purposes across "
            "the pack's whole ruleset. That is a policy decision, not "
            "something any detector's confidence settles on its own."
        ),
    },
    "schema-amendment-proposal": {
        # Issue athenaeum#2197: the proposal only ever grows a ledger record
        # (`athenaeum.schema_amendment_proposals`) that names a count and a
        # suggested amendment -- nothing it does mutates `athenaeum.yaml` or
        # any page. Same "nothing to undo" reasoning as "tier-movement-
        # proposal": reversible is the honest class.
        "reversibility": REVERSIBILITY_REVERSIBLE,
        # Whether to widen a page type's schema (e.g. add a `deal` entity
        # type) is the operator's deployment-policy call, same reasoning as
        # "proposed-rule"/"dimension-proposal" -- never something a misfit
        # count alone settles.
        "routing": ROUTING_AUTHORITY,
        # Pre-ratification, same posture as "dimension-proposal" before its
        # athenaeum#2016 ratification child: a real answer schema a future
        # applier could check against, but DELIBERATELY absent from
        # `ANSWERABLE_AS` below -- adopting an amendment (e.g. actually
        # introducing the suggested entity type) is each its own follow-up
        # issue per athenaeum#2197's own "Out of scope", not something this
        # module's drafter or any wired applier enacts.
        "schema": _approve_reject_schema(
            description="approve = treat the proposed amendment as adopted "
            "deployment policy (an operator applies it by hand -- no "
            "applier exists yet); reject = dismiss the proposal.",
        ),
        "default_action": "leave unadopted",
        "default_consequences": (
            "The colliding field group's second value keeps being refused "
            "and the raw stays on disk; the affected-page count keeps "
            "growing on each new misfit of the same shape until a human "
            "widens the page type's schema."
        ),
        "rationale": (
            "A declared single-valued field group on a page type kept "
            "receiving a second, different value from what must be a "
            "different source record. Whether to widen that page type's "
            "schema (and how) is deployment policy, not something the "
            "misfit count alone can decide."
        ),
    },
    "relevance-policy-edit": {
        # Issue athenaeum#2649: approving appends one rule to the relevance
        # policy file; deleting that line (or filing the opposite rule)
        # undoes it, and the rule only gates FUTURE capture, so nothing
        # already in the corpus is changed.
        "reversibility": REVERSIBILITY_REVERSIBLE,
        # What the deployment remembers is the operator's call.
        "routing": ROUTING_AUTHORITY,
        "schema": _approve_reject_schema(
            description="approve = add the requested always/never capture "
            "rule to the relevance policy; reject = leave the policy unchanged.",
        ),
        "default_action": "reject (leave the relevance policy unchanged)",
        "default_consequences": (
            "Capture behaviour stays as the policy file already says; the "
            "remote client's request is dropped."
        ),
        "rationale": (
            "A remote client asked to change what this deployment "
            "remembers. Remote clients may only propose a capture-rule "
            "change; whether it becomes policy is the operator's call."
        ),
    },
    "page-recompile": {
        # Issue athenaeum#2547 AC7. `reversible-with-work`, not
        # `reversible`: approving this REWRITES a page and creates sub-pages,
        # and undoing it is a real operation
        # (`athenaeum.page_recompile_undo`) that restores each touched page
        # from the recorded pre-image blob -- cheap when nothing has edited
        # the page since, and a human-adjudicated diff when something has.
        # That is precisely "reversible, but not for free", and it is the
        # same class `merge` carries for the same reason.
        "reversibility": REVERSIBILITY_REVERSIBLE_WITH_WORK,
        # Whether a page SHOULD be cut into a parent plus sub-pages is an
        # editorial judgement about the operator's own corpus, not something
        # the planner's confidence settles -- the same reasoning as
        # "proposed-rule"/"dimension-proposal". The page-size threshold says
        # the page is too big; it does not say this is the right way to cut
        # it.
        "routing": ROUTING_AUTHORITY,
        "schema": _page_recompile_schema(),
        # The conservative default athenaeum#2547 AC7 names explicitly.
        "default_action": "reject (leave the page as it is)",
        "default_consequences": (
            "The oversized page stays oversized: it keeps breaching the "
            "page-size invariant, keeps appearing in the recompile backlog, "
            "and keeps being re-planned on a later run once its content "
            "changes. Nothing is rewritten and nothing is lost."
        ),
        "rationale": (
            "A page grew past the page-size threshold and the recompile "
            "planner drafted a way to cut it into a parent plus sub-pages. "
            "Approving rewrites real pages, so the plan is shown as an "
            "outline -- group names, unit counts, sizes and first-line "
            "excerpts -- and waits for a human."
        ),
    },
}

#: Issue athenaeum#2019 (athenaeum#719 Plan step 6, the delegation-ratchet
#: guard): decision types whose RATIFICATION (an "approve" answer, once a
#: future applier wires one in) must be refused outright while the queue's
#: effort budget is in breach -- "no constitutional amendments during an
#: emergency" (athenaeum#717's own Ratchet guard 1 wording). See
#: :mod:`athenaeum.decision_budget`'s :data:`~athenaeum.decision_budget.
#: RATCHET_GUARDED_DECISION_TYPES` and :func:`~athenaeum.decision_budget.
#: ratification_refusal` for the actual guard -- this module only frames
#: items, it does not gate ratification, so the guard is NOT re-declared
#: here. This comment exists purely so a reader who finds "policy-pack-edit"
#: here also finds the guard's module.

#: Issue athenaeum#2015 (athenaeum#719 Plan step 3): "dimension-proposal" is
#: framed (visible in the unified queue, with a real schema a future triage
#: UI can render) but DELIBERATELY carries no entry in :data:`ANSWERABLE_AS`
#: below -- :func:`answerable_as("dimension-proposal")` returns ``None``
#: until the ratification child (the next one; see the module this issue's
#: own "Out of scope" section names) lands
#: ``decision_answers._apply_dimension_proposal_answer`` and registers it
#: there. That is a declared-but-not-yet-answerable state, not a half-wired
#: bug. ("quarantine" lived in the same state until athenaeum#3540 gave it
#: an applier.)
#: ``tests/test_dimension_proposals.py``'s misroute-guard tests assert both
#: halves hold: the item is listed, and answering it is refused cleanly by
#: every inbound caller (the CLI, the MCP triage path), never dispatched
#: into ``decision_answers._apply_proposed_rule_answer`` by accident.
#: Issue athenaeum#2015 (athenaeum#719 Plan step 3) framed "dimension-proposal"
#: (visible in the unified queue, with a real schema) but deliberately left
#: it out of :data:`ANSWERABLE_AS` until the ratification child landed.
#: Issue athenaeum#2016 (that child) now registers it below, with its OWN
#: applier (``decision_answers._apply_dimension_proposal_answer``) — NOT
#: routed through ``proposed-rule``, which writes a different store
#: (:mod:`athenaeum.rule_proposals`) entirely.
#: ``tests/test_dimension_proposals.py``'s former misroute-guard tests were
#: flipped by athenaeum#2016 to assert the OPPOSITE of what they asserted
#: under athenaeum#2015: the type IS in :data:`athenaeum.decision_answers.
#: VALID_DECISION_TYPES`, :func:`answerable_as` returns ``"dimension-proposal"``,
#: and a well-formed answer reaches ``_apply_dimension_proposal_answer``,
#: never ``_apply_proposed_rule_answer``.

#: Framing for an item whose ``type`` this module does not know. Deliberately
#: the most conservative cell of the table: irreversible, owner-only, free
#: text. A new decision type is thereby safe by default — it reaches a human
#: with a stated rationale rather than being quietly auto-classified as
#: cheap — and :func:`athenaeum.decisions`'s own tests assert every live type
#: has a real entry, so this is a safety net, not a shrug.
_UNKNOWN_FRAMING: dict[str, Any] = {
    "reversibility": REVERSIBILITY_IRREVERSIBLE,
    "routing": ROUTING_AUTHORITY,
    "schema": _SCHEMA_FREE_TEXT,
    "default_action": "leave unresolved",
    "default_consequences": "The item stays in the queue, undecided.",
    "rationale": (
        "This decision type carries no framing entry, so nothing is known "
        "about whether it can be undone. It is routed to the owner."
    ),
}

#: Payload keys dropped, in this order, when a context bundle is over cap.
#: Ordered by bulk-per-unit-of-signal: page/draft bodies first (they are the
#: single largest contributor and are always reachable from the item's own
#: id), then long prose fields, then the fan-out lists. Nothing in this list
#: is required to understand the question — the question itself lives in
#: ``summary``, which is never shrunk.
_SHRINK_ORDER: tuple[str, ...] = (
    "draft_merged_body",
    "body",
    "full_body",
    "passages",
    "proposal",
    "rationale",
    "description",
    # Issue athenaeum#1993: ``coordinate_to_decision``'s structured,
    # per-pair recovery of a batch's members (parsed off the SAME raw
    # ``description`` text this already drops) — same bulk-per-unit-of-
    # signal class as ``description`` for a many-pair batch, dropped right
    # after it for the same reason. Absent from every other type's
    # payload, so this is a no-op for them.
    "members",
    "context",
    "sources",
)

#: Keys that survive every shrink step — the irreducible pointer bundle. If
#: these alone are over cap, the item escalates to a scheduled review.
_POINTER_KEYS: frozenset[str] = frozenset(
    {"id", "type", "created_at", "confidence", "merge_target_name", "entity", "source"}
)


#: Issue athenaeum#2115: a ``fold_widen_impossible`` question carries its
#: closed answer set on its own ``**Description**:`` line, after this label,
#: as a one-line JSON list. Defined here (the lowest layer that needs to read
#: it) so the raiser (:mod:`athenaeum.merge_resolution`), the published schema
#: below, and the applier (:mod:`athenaeum.decision_answers`) share one parse.
WIDEN_CANDIDATES_LABEL = "Candidate values (answer with exactly one): "


def widen_candidates(description: str) -> list[str] | None:
    """The closed answer set a widen question's *description* carries, or
    ``None`` when it carries none (every other question)."""
    idx = description.rfind(WIDEN_CANDIDATES_LABEL)
    if idx < 0:
        return None
    try:
        parsed = json.loads(description[idx + len(WIDEN_CANDIDATES_LABEL) :].strip())
    except ValueError:
        return None
    if not isinstance(parsed, list) or not parsed:
        return None
    if not all(isinstance(v, str) and v for v in parsed):
        return None
    return list(parsed)


def match_widen_candidate(answer: str, candidates: list[str]) -> str | None:
    """The candidate *answer* names (surrounding whitespace, quotes and
    backticks ignored; case-insensitive), or ``None``. Free text that is not
    a candidate never resolves to a value."""
    cleaned = answer.strip().strip("`'\"").strip()
    for cand in candidates:
        if cand.casefold() == cleaned.casefold():
            return cand
    return None


def response_schema_for_item(item: dict[str, Any]) -> dict[str, Any]:
    """:func:`response_schema_for`, narrowed per item where the item carries
    its own closed answer set (issue athenaeum#2115): a widen question's
    ``verdict`` is an enum of its candidate values, not free text.

    Issue athenaeum#2526: a :data:`SHORT_NAME_ESCALATED_CONFLICT_TYPE` item
    is narrowed the other direction — its ``verdict`` is not free text OR a
    closed enum, but a target page uid, so the published schema restates
    ``verdict``'s description (and ``name``'s) in those terms rather than
    :func:`_question_schema`'s generic wording. The underlying shape
    (``verdict`` required string, ``name`` optional string) is unchanged —
    this only sharpens what each property means for this one notice type,
    the same "declares a real answer shape" bar the widen branch below
    already set for its own conflict type.
    """
    decision_type = str(item.get("type") or "")
    schema = response_schema_for(decision_type)
    payload = item.get("payload")
    if (
        decision_type == "audit"
        and isinstance(payload, dict)
        and payload.get("tier") == TRIAGE_TIER_NAME
    ):
        # athenaeum#4358: a triage sample's stored verdict is the whole
        # submitted answer, so the review is one of two words.
        schema["properties"]["verdict"] = {
            "type": "string",
            "enum": list(TRIAGE_REVIEW_WORDS),
            "description": (
                f"{TRIAGE_REVIEW_CONFIRM} = the sampled answer was right; "
                f"{TRIAGE_REVIEW_OVERTURN} = it was wrong."
            ),
        }
    if decision_type == "merge" and not _dropped_fields_of(item):
        # Offered only when there is something to lose (athenaeum#4152).
        verdict = schema["properties"]["verdict"]
        verdict["enum"] = [v for v in verdict["enum"] if v != ACCEPT_LOSS_VERDICT]
    if decision_type == "question" and isinstance(payload, dict):
        conflict_type = str(payload.get("conflict_type") or "")
        if conflict_type == SHORT_NAME_ESCALATED_CONFLICT_TYPE:
            schema["properties"]["verdict"] = {
                "type": "string",
                "minLength": 1,
                "description": (
                    "The uid of an existing page to attach this notice's "
                    "parked observation to, or "
                    f"{DISMISS_VERDICT!r} to archive the parked observation "
                    "without attaching it to any page (out of scope; put the "
                    "reason in note)."
                ),
            }
            schema["properties"]["name"] = {
                "type": "string",
                "description": (
                    "Optional: a new qualified name to rename the target "
                    "page to first (old name kept in aliases:), through the "
                    "athenaeum#2488 rename primitive."
                ),
            }
            return schema
        if conflict_type == PRIVACY_VALUE_CONFLICT_TYPE:
            schema["properties"]["verdict"] = {
                "type": "string",
                "enum": [PRIVATE_VERDICT, NOT_PRIVATE_VERDICT],
                "description": (
                    f"{PRIVATE_VERDICT!r} = the value stays off this page and is not asked "
                    f"about again; {NOT_PRIVATE_VERDICT!r} = the value may stand on this page."
                ),
            }
            return schema
        if conflict_type == PRIVACY_GROUP_CONFLICT_TYPE:
            schema["properties"]["verdict"] = {
                "type": "string",
                "enum": list(_PRIVACY_VERDICTS[conflict_type]),
                "description": (
                    f"{PRIVATE_VERDICT!r} = all of these values stay off this page; "
                    f"{NOT_PRIVATE_VERDICT!r} = all of them may stand on it; "
                    f"{ONE_BY_ONE_VERDICT!r} = a question for each value."
                ),
            }
            return schema
        if conflict_type == PRIVACY_RULE_CONFLICT_TYPE:
            schema["properties"]["verdict"] = {
                "type": "string",
                "enum": list(_PRIVACY_VERDICTS[conflict_type]),
                "description": (
                    f"{RULE_VERDICT!r} = keep this field private on every page, by a new "
                    f"privacy rule; {NO_RULE_VERDICT!r} = no rule, and this value stays "
                    f"private; {NOT_PRIVATE_VERDICT!r} = no rule, and the value may stand on "
                    "this page."
                ),
            }
            return schema
        candidates = widen_candidates(str(payload.get("description") or ""))
        if candidates:
            schema["properties"]["verdict"] = {
                "type": "string",
                "enum": candidates,
                "description": (
                    "The value the canonical page's coordinate should take: "
                    "one of the offered values (the folded sources' values "
                    "and the canonical's current value, when it has one)."
                ),
            }
    return schema


#: The framing of a question whose ``conflict_type`` says that athenaeum itself applies the
#: answer (athenaeum#4000). It is a ``question`` to the queue and to the answer path.
_QUESTION_FRAMING: dict[str, dict[str, Any]] = {
    PRIVACY_VALUE_CONFLICT_TYPE: {
        # "not private" lets a value be published, which cannot be taken back.
        "reversibility": REVERSIBILITY_IRREVERSIBLE,
        "routing": ROUTING_AUTHORITY,
        "schema": _question_schema(),
        "default_action": "leave the value private",
        "default_consequences": (
            "The value stays off the page, in its private place, and a pointer stands where "
            "it was."
        ),
        "rationale": (
            "A privacy rule flagged the value, and no model may decide that it can stay on the "
            "page. Only a person may say that it can be public."
        ),
        "job": "Decide whether a value the librarian took off a page is private.",
    },
    PRIVACY_GROUP_CONFLICT_TYPE: {
        "reversibility": REVERSIBILITY_IRREVERSIBLE,
        "routing": ROUTING_AUTHORITY,
        "schema": _question_schema(),
        "default_action": "leave the values private",
        "default_consequences": (
            "The values stay off the page, in their private place, and pointers stand where "
            "they were."
        ),
        "rationale": (
            "A privacy rule flagged the values, and no model may decide that they can stay on "
            "the page. Only a person may say that they can be public."
        ),
        "job": "Decide whether values the librarian took off a page are private.",
    },
    PRIVACY_RULE_CONFLICT_TYPE: {
        "reversibility": REVERSIBILITY_IRREVERSIBLE,
        "routing": ROUTING_AUTHORITY,
        "schema": _question_schema(),
        "default_action": "add no rule and leave the value private",
        "default_consequences": (
            "The value stays off the page, in its private place. The same field of another "
            "note is decided about on its own."
        ),
        "rationale": (
            "A frontmatter field holds something a privacy rule may describe. Which fields "
            "are private in this store is its owner's to say."
        ),
        "job": "Decide whether a frontmatter field is private on every page.",
    },
}


def framing_type(item: dict[str, Any]) -> str:
    """What the framing of *item* goes by: its type, or its kind of question if that has a
    framing of its own."""
    payload = item.get("payload")
    kind = payload.get("conflict_type") if isinstance(payload, dict) else None
    own = item.get("type") == "question" and kind in _QUESTION_FRAMING
    return str(kind if own else item.get("type") or "")


def _framing_of(name: str) -> dict[str, Any]:
    return _QUESTION_FRAMING.get(name) or _TYPE_FRAMING.get(name, _UNKNOWN_FRAMING)


def response_schema_for(decision_type: str) -> dict[str, Any]:
    """JSON Schema a valid answer to a ``decision_type`` item must satisfy.

    Deep-copied on the way out. The schemas in :data:`_TYPE_FRAMING` are
    shared between every item of a type, and a schema travels out of this
    module into an item dict that callers (the CLI, the MCP boundary, a
    future triage agent) are free to serialize and edit — a shallow copy
    would let one of them reach ``properties`` and poison every later item.
    """
    schema = _framing_of(decision_type)["schema"]
    return copy.deepcopy(schema)


def reversibility_for(decision_type: str) -> str:
    """Reversibility class of a ``decision_type`` item."""
    framing = _framing_of(decision_type)
    return str(framing["reversibility"])


def routing_for(decision_type: str) -> str:
    """Whether a ``decision_type`` item reaches a human for authority or competence."""
    framing = _framing_of(decision_type)
    return str(framing["routing"])


def proposed_default_for(decision_type: str) -> dict[str, str]:
    """The conservative no-answer outcome, and what it costs.

    Every default in :data:`_TYPE_FRAMING` leaves the corpus as it is, so an
    unanswered item can never enact a change by timing out.
    """
    framing = _framing_of(decision_type)
    return {
        "action": str(framing["default_action"]),
        "consequences": str(framing["default_consequences"]),
    }


#: Issue athenaeum#1996 guard 2: the discrete answer-schema ``verdict`` token
#: that matches each approve/reject-shaped decision type's own
#: :func:`proposed_default_for` action, hand-mapped here once rather than
#: parsed from that prose at runtime -- ``default_action`` is written for a
#: human reader (e.g. ``"leave quarantined"``) and has already drifted in
#: wording from the machine token (``"reject"``) that denotes the very same
#: outcome. A free-text type (``question``/``retraction``/``audit``, or an
#: unknown type) has no discrete default an answer could match unmodified,
#: so it can never register as a "default acceptance" -- see
#: :func:`is_default_acceptance`.
#:
#: Deliberately does NOT include ``quarantine``. Since athenaeum#3540 it HAS
#: an inbound applier (:func:`athenaeum.decision_answers.
#: _apply_quarantine_answer`, verdicts ``release`` / ``discard``, with
#: ``approve`` / ``reject`` kept as aliases), but its proposed default is
#: "leave quarantined", which is no verdict an operator answers with: the
#: ``reject`` alias is a no-op that leaves the item pending, so an answer
#: of it is not an acceptance of anything. Add an entry only if that changes.
#:
#: Issue athenaeum#2016: ``dimension-proposal`` now has an inbound applier
#: (:func:`athenaeum.decision_answers._apply_dimension_proposal_answer`), so
#: per the rule above it qualifies for an entry -- its ``default_action`` is
#: "reject (do not register the dimension)", the SAME discrete token
#: ``merge``/``proposed-rule`` already use for their own conservative default.
_DEFAULT_ACCEPTANCE_VERDICT: dict[str, str] = {
    "confirmation": "approve",  # default_action: "accept the narrowed scope"
    "merge": "reject",  # default_action: "reject (keep the pages separate)"
    "proposed-rule": "reject",  # default_action: "reject (do not adopt the rule)"
    "auto-apply-threshold": "reject",  # default_action: "reject (keep current floor)"
    "dimension-proposal": "reject",  # default_action: "reject (do not register the dimension)"
}


def default_acceptance_verdict_for(decision_type: str) -> str | None:
    """The answer-schema ``verdict`` token that matches *decision_type*'s
    ``proposed_default``, or ``None`` when this type has no discrete
    default a free-text answer could match (issue athenaeum#1996 guard 2).
    """
    return _DEFAULT_ACCEPTANCE_VERDICT.get(decision_type)


def is_default_acceptance(decision_type: str, verdict: str) -> bool:
    """Whether answering *decision_type* with *verdict* accepts that item's
    ``proposed_default`` UNMODIFIED, as opposed to overriding it (issue
    athenaeum#1996 guard 2).

    This measures the SHAPE of the answer against the default -- never
    whether the default (or the human's acceptance of it) was actually
    correct. Case/whitespace-insensitive on *verdict*, matching how every
    answer applier already normalizes it (see e.g.
    :mod:`athenaeum.decision_answers`'s ``_apply_merge_answer``).
    """
    default_verdict = default_acceptance_verdict_for(decision_type)
    if default_verdict is None:
        return False
    return verdict.strip().lower() == default_verdict


def escalation_rationale_for(item: dict[str, Any]) -> str:
    """What, specifically, could not be determined without a human.

    The type-level rationale from :data:`_TYPE_FRAMING`, extended with the
    one discriminating detail the item's own payload carries where there is
    one (the conflict type a question was raised under; the confidence the
    comparator reached on a merge). Keeping the detail OUT of the type table
    is what stops the rationale from being a constant string that satisfies
    the field without informing anyone.
    """
    framing = _framing_of(framing_type(item))
    rationale = str(framing["rationale"])
    payload = item.get("payload")
    payload = payload if isinstance(payload, dict) else {}

    conflict_type = payload.get("conflict_type")
    if isinstance(conflict_type, str) and conflict_type.strip():
        rationale += f" Conflict type: {conflict_type.strip()}."
    confidence = item.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        rationale += f" Automated confidence: {confidence}."
    return rationale


def subjects_for(item: dict[str, Any]) -> list[dict[str, Any]]:
    """The pages/entities ``item`` concerns, by human-readable name.

    Issue athenaeum#2520: each entry is ``{title, path, ref, resolved}`` --
    what a person reads to know WHAT they are deciding about, where the
    ``id``/``proposal_id``/uid in the payload is only a handle. Lifted to a
    top-level framing field (outside ``context_bundle``) so the context cap's
    decomposition can never shrink the naming away; it is a few short
    strings per page. The item's builder resolves them (this module reads no
    file); an item with none yields ``[]``.
    """
    payload = item.get("payload")
    raw = payload.get("subjects") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []
    return [dict(s) for s in raw if isinstance(s, dict) and s.get("title")]


def build_context_bundle(item: dict[str, Any]) -> dict[str, Any]:
    """The minimal structured context needed to answer ``item``.

    Built from the item's own ``payload`` — this module invents no context
    and reads no file. ``summary`` is deliberately excluded: it is the
    question, not context, and it is never shrunk or dropped.
    """
    payload = item.get("payload")
    bundle: dict[str, Any] = dict(payload) if isinstance(payload, dict) else {}
    for key in ("id", "type", "created_at", "confidence"):
        value = item.get(key)
        if value is not None and key not in bundle:
            bundle[key] = value
    return bundle


def bundle_tokens(bundle: dict[str, Any]) -> int:
    """Estimated token cost of rendering ``bundle`` to a human.

    Measured over the bundle's JSON serialization, using the repo's existing
    estimator (:func:`athenaeum.context.estimate_tokens`) so this cap is on
    the same footing as every other token figure athenaeum reports. A bundle
    carrying a non-serializable value is measured over its ``repr`` rather
    than raising — an unmeasurable item must still be measured somehow, and
    over-reporting its size is the safe direction to err.
    """
    try:
        rendered = json.dumps(bundle, ensure_ascii=False, sort_keys=True, default=repr)
    except (TypeError, ValueError):  # pragma: no cover - default=repr covers this
        rendered = repr(bundle)
    return estimate_tokens(rendered)


def _shrink(bundle: dict[str, Any], *, cap: int) -> tuple[dict[str, Any], list[str]]:
    """Drop :data:`_SHRINK_ORDER` keys until ``bundle`` fits ``cap``.

    Returns the shrunk bundle and the keys dropped, in the order dropped.
    Stops as soon as the bundle fits, so the cheapest sufficient decompose
    is the one applied.
    """
    shrunk = dict(bundle)
    dropped: list[str] = []
    for key in _SHRINK_ORDER:
        if bundle_tokens(shrunk) <= cap:
            break
        if key in shrunk:
            del shrunk[key]
            dropped.append(key)
    return shrunk, dropped


def _pointer_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """The irreducible identifying subset of ``bundle``."""
    return {k: v for k, v in bundle.items() if k in _POINTER_KEYS}


# ---------------------------------------------------------------------------
# Item contract v1 (athenaeum#2528): presentation, fingerprint, priority
# ---------------------------------------------------------------------------

#: ``contract_version`` every item carries (design athenaeum#2489 section 2).
CONTRACT_VERSION = 1

STATE_PENDING = "pending"
STATE_HELD = "held"

#: ``presentation.framed_by.method`` for deterministic template framing, the
#: only method this slice produces (design ruling D3: no LLM framing).
FRAMED_BY_TEMPLATE = "template"

#: Upper bound on ``presentation.context`` in characters. The design counts
#: presentation toward the per-item context cap; rather than shrink the
#: bundle against it (which would turn every small-cap item into a scheduled
#: review), the presentation is bounded by construction.
_PRESENTATION_CONTEXT_CHARS = 800

#: Per-type ``job``: what answering the item is FOR, in plain English.
_JOB: dict[str, str] = {
    "question": (
        "Settle claims the system could not rank, so recall returns one "
        "answer instead of either."
    ),
    "confirmation": (
        "Decide whether the narrower scope an agent built is acceptable or "
        "the original alternative is still required."
    ),
    "coordinate": (
        "Supply the missing separator value(s) so the system can finish "
        "comparing the page pair(s)."
    ),
    "merge": "Decide whether these pages describe the same thing and should become one.",
    "audit": (
        "Check one sampled automated verdict, so the system's error rate can "
        "be measured."
    ),
    "retraction": (
        "Decide whether content already derived from a retracted observation "
        "may stand."
    ),
    "quarantine": "Decide whether a quarantined raw file may enter the corpus.",
    "proposed-rule": "Decide whether to adopt a rule the librarian drafted for future intake.",
    "dimension-proposal": (
        "Decide whether to add a drafted comparison axis (dimension) to the registry."
    ),
    "auto-apply-threshold": (
        "Decide whether the resolver may auto-apply this action at a lower "
        "confidence floor, backed by audit data."
    ),
    "tier-movement-proposal": (
        "Acknowledge or dismiss a low-usage pattern flagged on one claim."
    ),
    "policy-pack-edit": (
        "Decide whether to edit a retention-policy pack's rules, which "
        "changes how future content is classified."
    ),
    "schema-amendment-proposal": (
        "Decide whether to widen a page type's schema so a repeatedly "
        "refused second value can be kept."
    ),
    "relevance-policy-edit": (
        "Decide whether to add an always/never capture rule to what this "
        "deployment remembers."
    ),
    "page-recompile": (
        "Decide whether an oversized page is cut into a parent page plus sub-pages."
    ),
}
_JOB_UNKNOWN = "Decide this item; its type carries no more specific guidance."

_Opt = tuple[str, list[str], list[str]]

#: Generic ``(label, pros, cons)`` per verdict token, used when a type has no
#: more specific copy in :data:`_OPTION_COPY`.
_GENERIC_OPTION: dict[str, _Opt] = {
    "approve": ("Approve", ["Carries out what the item proposes."], ["Applies the change."]),
    "reject": ("Reject", ["Changes nothing."], ["The underlying issue stays open."]),
    "rename": (
        "Approve under a different name",
        ["Adopts the proposal with a better name."],
        ["Needs a replacement name from you."],
    ),
    "attach-as-subpage": (
        "Attach as a sub-page",
        ["Keeps both pages and records that one belongs under the other."],
        ["Leaves two pages in the corpus."],
    ),
    "approve-structure-only": (
        "Approve the in-page restructure only",
        ["Applies the part that stays inside this page."],
        ["Leaves the cross-page part undone."],
    ),
}

#: Per-``(type, verdict)`` option copy. Keys are the exact verdict tokens the
#: type's response schema accepts.
_OPTION_COPY: dict[tuple[str, str], _Opt] = {
    (PRIVACY_GROUP_CONFLICT_TYPE, PRIVATE_VERDICT): (
        "All private",
        ["None of these values comes back on this page, and nobody is asked again."],
        ["Nobody who reads the page sees them."],
    ),
    (PRIVACY_GROUP_CONFLICT_TYPE, NOT_PRIVATE_VERDICT): (
        "None private",
        ["All of these values may stand on this page."],
        ["Whoever can read the page can read them; that cannot be taken back."],
    ),
    (PRIVACY_GROUP_CONFLICT_TYPE, ONE_BY_ONE_VERDICT): (
        "One by one",
        ["You decide about each value. All stay private until you do."],
        ["One question for each value."],
    ),
    (PRIVACY_RULE_CONFLICT_TYPE, RULE_VERDICT): (
        "Private on every page",
        ["New notes with this field are taken in with it kept private."],
        ["Adds a rule file to privacy-rules/. Pages that are there keep their field."],
    ),
    (PRIVACY_RULE_CONFLICT_TYPE, NO_RULE_VERDICT): (
        "No rule",
        ["No setting changes. This value stays private."],
        ["The field is asked about again when another note brings it."],
    ),
    (PRIVACY_RULE_CONFLICT_TYPE, NOT_PRIVATE_VERDICT): (
        "Not private",
        ["The value may stand on this page. No setting changes."],
        ["Whoever can read the page can read it; that cannot be taken back."],
    ),
    (PRIVACY_VALUE_CONFLICT_TYPE, PRIVATE_VERDICT): (
        "Private",
        ["The value stays off this page, and nobody asks again."],
        ["The page keeps a pointer in its place."],
    ),
    (PRIVACY_VALUE_CONFLICT_TYPE, NOT_PRIVATE_VERDICT): (
        "Not private",
        ["The value may stand on this page."],
        ["Whoever can read the page can read it; that cannot be taken back."],
    ),
    ("audit", "confirm"): (
        "Confirm",
        ["Counts the sampled answer as right."],
        ["Recorded once; it cannot be taken back."],
    ),
    ("audit", "overturn"): (
        "Overturn",
        ["Counts the sampled answer as wrong."],
        ["The applied answer is not undone; correct the pages by hand."],
    ),
    ("merge", "approve"): (
        "Merge the pages",
        ["One whole page for recall to return."],
        ["Reversible only by unfolding; the sources become tombstones."],
    ),
    ("merge", "attach-as-subpage"): (
        "Attach as a sub-page",
        ["Nothing is folded or tombstoned; the relation is recorded."],
        ["Two pages remain."],
    ),
    ("merge", "already-merged"): (
        "Already merged",
        ["Closes the proposal without a fold or a never-merge ruling."],
        ["Only valid when every source is already folded into one page."],
    ),
    ("merge", "reject"): (
        "Keep separate",
        ["Nothing is changed or destroyed."],
        ["Recall may return either of two partial answers."],
    ),
    ("confirmation", "approve"): (
        "Accept the narrower scope",
        ["No further work is needed."],
        ["The alternative is not built and no record says it was declined."],
    ),
    ("confirmation", "reject"): (
        "Require the alternative",
        ["The originally intended behaviour is built."],
        ["More work for the raiser."],
    ),
    ("quarantine", "release"): (
        "Release for ingestion",
        ["The file returns to raw/ and is retried with a fresh attempt count."],
        ["Whatever tripped the gate may trip it again."],
    ),
    ("quarantine", "discard"): (
        "Discard the file",
        ["The quarantined file is deleted and the decision closes."],
        ["The file's content is gone and cannot be restored from here."],
    ),
    ("quarantine", "approve"): (
        "Release for ingestion",
        ["The file's content can enter the corpus."],
        ["Whatever tripped the gate is now ingested."],
    ),
    ("quarantine", "reject"): (
        "Leave quarantined",
        ["Nothing unvetted enters the corpus."],
        ["The file's content stays outside the corpus."],
    ),
    ("proposed-rule", "approve"): (
        "Adopt the rule",
        ["Stops the recurring pattern from producing items."],
        ["Changes how future intake is handled."],
    ),
    ("proposed-rule", "reject"): (
        "Discard the rule",
        ["Intake handling is unchanged."],
        ["The pattern keeps recurring."],
    ),
    ("dimension-proposal", "approve"): (
        "Register the dimension as drafted",
        ["Resolves the recurring missing-dimension shape."],
        ["Adds an axis to the registry under the drafter's name."],
    ),
    ("dimension-proposal", "rename"): (
        "Register it under a different name",
        ["Adopts the axis with a name you choose."],
        ["Needs a replacement name from you."],
    ),
    ("dimension-proposal", "reject"): (
        "Discard the proposal",
        ["The registry is unchanged."],
        ["The shape keeps recurring."],
    ),
    ("relevance-policy-edit", "approve"): (
        "Add the capture rule",
        ["The deployment starts following the requested rule for new facts."],
        ["Changes the relevance policy file; existing pages are not touched."],
    ),
    ("relevance-policy-edit", "reject"): (
        "Leave the policy unchanged",
        ["Capture behaviour is exactly as it was."],
        ["The remote client's request is dropped."],
    ),
    ("auto-apply-threshold", "approve"): (
        "Lower the auto-apply floor",
        ["Fewer verdicts for this action reach a human."],
        ["More verdicts are applied without review."],
    ),
    ("auto-apply-threshold", "reject"): (
        "Keep the current floor",
        ["Review coverage is unchanged."],
        ["The same share keeps escalating."],
    ),
    ("tier-movement-proposal", "approve"): (
        "Acknowledge the flag",
        ["Records that the usage pattern was reviewed."],
        ["Nothing is moved; there is no automatic executor."],
    ),
    ("tier-movement-proposal", "reject"): (
        "Dismiss the finding",
        ["Clears the item."],
        ["The pattern may be proposed again."],
    ),
    ("policy-pack-edit", "approve"): (
        "Apply the edit",
        ["Closes the classification gap that motivated it."],
        ["Changes retention/erasure classification across the whole pack."],
    ),
    ("policy-pack-edit", "reject"): (
        "Discard the proposal",
        ["The pack's rules are unchanged."],
        ["The motivating gap persists."],
    ),
    ("schema-amendment-proposal", "approve"): (
        "Adopt the amendment",
        ["Records the decision to widen the schema (applied by hand)."],
        ["No applier exists yet, so it is not applied automatically."],
    ),
    ("schema-amendment-proposal", "reject"): (
        "Dismiss the proposal",
        ["The schema is unchanged."],
        ["The second value keeps being refused."],
    ),
    ("page-recompile", "approve"): (
        "Carry out the whole plan",
        ["The page is cut down to size."],
        ["Rewrites real pages."],
    ),
    ("page-recompile", "approve-structure-only"): (
        "Approve the in-page restructure only",
        ["Restructures this page without touching any other."],
        ["Cross-page moves in the plan are not applied."],
    ),
    ("page-recompile", "reject"): (
        "Leave the page as it is",
        ["Nothing is rewritten or lost."],
        ["The page stays oversized and keeps reappearing in the backlog."],
    ),
}


def _sha256_json(value: Any) -> str:
    import hashlib

    rendered = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=repr
    )
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def state_digest_for(item: dict[str, Any]) -> str:
    """Hash of ``item``'s decision-relevant fields (excluding presentation).

    Design athenaeum#2489 section 2.1: ``type``, ``id``, ``summary``,
    ``confidence`` and the whole ``payload`` (which carries the resolved
    subject names). ``created_at`` is excluded -- it says when, not what. Any
    change to one of these invalidates a stored presentation.
    """
    return "sha256:" + _sha256_json(
        {
            "type": item.get("type"),
            "id": item.get("id"),
            "summary": item.get("summary"),
            "confidence": item.get("confidence"),
            "payload": item.get("payload"),
        }
    )


def _option_values(schema: dict[str, Any]) -> list[str]:
    verdict = (schema.get("properties") or {}).get("verdict")
    enum = verdict.get("enum") if isinstance(verdict, dict) else None
    return [v for v in enum if isinstance(v, str)] if isinstance(enum, list) else []


#: Rationale sentence naming the fields a merge draft leaves out, followed by a
#: JSON array of field names (athenaeum#4152).
DROPPED_FIELDS_MARKER = "Approving would drop values of:"


def _dropped_fields_of(item: dict[str, Any]) -> list[str]:
    """Field names a merge item says approving would drop (athenaeum#4152)."""
    payload = item.get("payload")
    names = payload.get("dropped_fields") if isinstance(payload, dict) else None
    return [str(n) for n in names] if isinstance(names, list) else []


def _body_only_note(item: dict[str, Any]) -> str:
    """The warning for source pages that have no fields to compare (athenaeum#4152)."""
    payload = item.get("payload")
    names = payload.get("body_only_sources") if isinstance(payload, dict) else None
    if not isinstance(names, list) or not names:
        return ""
    return f"{', '.join(map(str, names))}: no fields to compare; its body is not merged."


def _presentation_context(item: dict[str, Any], rationale: str) -> str:
    parts = [str(item.get("summary") or "").strip()]
    subjects = subjects_for(item)
    if subjects:
        named = "; ".join(
            f"{s['title']} ({s['path']})" if s.get("path") else str(s["title"]) for s in subjects
        )
        parts.append(f"Pages involved: {named}.")
    parts.append(f"Why this needs you: {rationale}")
    text = " ".join(p for p in parts if p)
    if len(text) > _PRESENTATION_CONTEXT_CHARS:
        text = text[: _PRESENTATION_CONTEXT_CHARS - 1].rstrip() + "…"
    return text


def template_presentation(
    item: dict[str, Any], *, framed_at: str | None = None
) -> dict[str, Any]:
    """Deterministic, offline presentation for ``item`` (no model call).

    ``context`` renders the summary, the named subjects and the escalation
    rationale as prose; ``job`` and the options' copy come from per-type
    templates; ``options`` are derived from the item's response schema enum
    (free-text items get none). ``recommendation`` is set only from a signal
    the item already carries -- ``payload["recommended_verdict"]`` naming one
    of the options -- and is otherwise ``None``. It is deliberately NOT
    ``proposed_default``. *framed_at* ``None`` stands for now.
    """
    from datetime import datetime, timezone

    decision_type = framing_type(item)
    values = _option_values(response_schema_for_item(item))
    dropped = _dropped_fields_of(item) if decision_type == "merge" else []
    options = []
    for value in values:
        label, pros, cons = _OPTION_COPY.get(
            (decision_type, value), _GENERIC_OPTION.get(value, (value, [], []))
        )
        if dropped and value == "approve":
            cons = [f"Refused: the draft drops values of: {', '.join(dropped)}.", *cons]
        if value == ACCEPT_LOSS_VERDICT:
            label = "Merge and lose some values"
            pros = ["One page for recall to return."]
            cons = [f"The merged page loses values of: {', '.join(dropped)}."]
        if value == "approve" and (note := _body_only_note(item)):
            cons = [note, *cons]
        options.append({"value": value, "label": label, "pros": list(pros), "cons": list(cons)})
    payload = item.get("payload")
    signal = payload.get("recommended_verdict") if isinstance(payload, dict) else None
    recommendation = None
    if isinstance(signal, str) and signal in values:
        recommendation = {
            "value": signal,
            "rationale": "The step that raised this item named this as its recommended answer.",
        }
    context = _presentation_context(item, escalation_rationale_for(item))
    if dropped:
        context = f"Approving would drop values of: {', '.join(dropped)}. {context}"
    if note := _body_only_note(item):
        context = f"{note} {context}"
    return {
        "context": context,
        "job": _framing_of(decision_type).get("job") or _JOB.get(decision_type, _JOB_UNKNOWN),
        "options": options,
        "recommendation": recommendation,
        "framed_by": {
            "method": FRAMED_BY_TEMPLATE,
            "model": None,
            "framed_at": (
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if framed_at is None
                else framed_at
            ),
        },
    }


def with_fixed_wording(item: dict[str, Any], known: dict[str, Any] | None) -> dict[str, Any] | None:
    """The stored presentation *known* of *item*, ``None`` without one, in this engine's words.

    The file is synced, so what it says of an option is not taken from it: the context, the
    options and what each of them does are made from the item again. Only the recommendation
    is kept, when it names an option the item has.
    """
    if known is None:
        return None
    framed_by = known.get("framed_by")
    framed_at = framed_by.get("framed_at") if isinstance(framed_by, dict) else None
    made = template_presentation(item, framed_at=str(framed_at or item.get("created_at") or ""))
    recommendation = known.get("recommendation")
    values = [option["value"] for option in made["options"]]
    if isinstance(recommendation, dict) and values and recommendation.get("value") not in values:
        recommendation = None
    return {**made, "recommendation": recommendation}


#: Stands for a part of a recommendation that was stored cut short.
_CUT_PART = "(cut short; the whole text is on the computer that holds the knowledge folder)"


def shown_presentation(
    known: dict[str, Any] | None,
    item: dict[str, Any],
    shown_as: Callable[[Any], Any],
) -> dict[str, Any] | None:
    """The stored presentation *known* as a remote caller is shown it, ``None`` without one.

    *item* is what that caller is shown of the item. Its framing is made from it anew. Only
    the recommendation is kept.
    """
    recommendation = (known or {}).get("recommendation")
    if known is None or not isinstance(recommendation, dict):
        return None

    def whole(node: Any) -> Any:
        if isinstance(node, dict):
            return {name: whole(value) for name, value in node.items()}
        if isinstance(node, list):
            return [whole(value) for value in node]
        return _CUT_PART if isinstance(node, str) and node.endswith("…") else node

    shown = shown_as(whole(recommendation))
    # The quotes are looked up by the hash of the page, and the listing takes it out then.
    for part, stored in zip(
        shown.get("evidence") or [], recommendation.get("evidence") or [], strict=False
    ):
        if isinstance(part, dict) and isinstance(stored, dict) and "hash" in stored:
            part.update({k: stored[k] for k in ("hash", "page", "uid") if k in stored})
    framed_by = known.get("framed_by") or {}
    framed_at = framed_by.get("framed_at") or item.get("created_at") or ""
    framed = template_presentation(item, framed_at=str(framed_at))
    return {**framed, "recommendation": shown}


def fingerprint_for(item: dict[str, Any], presentation: dict[str, Any], state_digest: str) -> str:
    """The ``what was shown`` anchor (design athenaeum#2489 section 2.2).

    ``sha256`` over canonical JSON of ``{contract_version, id, type,
    state_digest, summary, presentation}``. ``presentation.framed_by.
    framed_at`` is left out of the hash: it is bookkeeping, not something a
    reader was shown, and including it would change the fingerprint whenever
    a presentation is re-stored.
    """
    shown = copy.deepcopy(presentation)
    framed_by = shown.get("framed_by")
    if isinstance(framed_by, dict):
        framed_by.pop("framed_at", None)
    return "sha256:" + _sha256_json(
        {
            "contract_version": CONTRACT_VERSION,
            "id": item.get("id"),
            "type": item.get("type"),
            "state_digest": state_digest,
            "summary": item.get("summary"),
            "presentation": shown,
        }
    )


def is_opt_out(item: dict[str, Any]) -> bool:
    """Whether the engine asks about a request not to be emailed (:mod:`athenaeum.note_rights`)."""
    payload = item.get("payload")
    return (
        isinstance(payload, dict)
        and payload.get("conflict_type") == "classification_failed"
        and str(payload.get("question") or "").startswith(OPT_OUT)
    )


def priority_for(
    item: dict[str, Any], *, routing: str, today: Any = None, urgent: bool = True
) -> dict[str, Any]:
    """``{score, reasons}`` -- an input to digest ordering, in ``[0, 1]``.

    A request not to be emailed has the highest score, unless the caller passes *urgent*
    false: a digest puts one of several first.

    Deterministic arithmetic over signals the item already carries: routing
    (authority outranks competence), reversibility, and age.
    """
    from athenaeum.metrics import days_since

    decision_type = str(item.get("type") or "")
    score = 0.0
    reasons: list[str] = []
    if routing == ROUTING_AUTHORITY:
        score += 0.3
        reasons.append("only the owner can decide this")
    elif routing == ROUTING_COMPETENCE:
        score += 0.1
        reasons.append("the system could not resolve this itself")
    else:
        reasons.append("too large for one sitting; scheduled review")
    reversibility = reversibility_for(framing_type(item))
    if reversibility == REVERSIBILITY_IRREVERSIBLE:
        score += 0.3
        reasons.append("cannot be undone once applied")
    elif reversibility == REVERSIBILITY_REVERSIBLE_WITH_WORK:
        score += 0.1
        reasons.append("undoing it takes real work")
    age = days_since(str(item.get("created_at") or ""), today=today)
    if age is not None and age > 0:
        score += min(age, 30) / 30 * 0.3
        reasons.append(f"waiting {age} day(s)")
    if urgent and is_opt_out(item):
        score = 1.0
        reasons.insert(0, "somebody asks not to be emailed")
    if answerable_as(decision_type) is None:
        reasons.append("no applier yet; cannot be answered through the seam")
    return {"score": round(min(score, 1.0), 3), "reasons": reasons}


def frame_decision(
    item: dict[str, Any],
    *,
    max_context_tokens: int,
    stored_presentation: dict[str, Any] | None = None,
    today: Any = None,
) -> dict[str, Any]:
    """Return ``item`` with framing fields added and the context cap applied.

    This is the single admission gate for the unified queue. It never
    mutates ``item`` and never lets an over-cap bundle through: a bundle
    that does not fit ``max_context_tokens`` is decomposed, and one that
    still does not fit after decomposition is admitted as a
    :data:`ROUTING_SCHEDULED_REVIEW` item with a pointer-only bundle.

    Being the single gate is also what makes the cap check happen AFTER
    batching rather than before: a batched item is one item and passes
    through here exactly once, so no amount of member-sizing can smuggle
    oversized context past the cap.

    Issue athenaeum#2528 (item contract v1): also stamps ``contract_version``,
    ``state``/``hold_reason``, ``answerable``, ``presentation``,
    ``fingerprint`` and ``priority``. ``stored_presentation`` is a
    presentation already persisted for THIS item's current
    :func:`state_digest_for` (the caller owns the store and the digest
    match); it is used verbatim, otherwise the deterministic
    :func:`template_presentation` is built. No model is ever called, and
    the function stays pure.
    """
    decision_type = str(item.get("type") or "")
    framed = dict(item)
    bundle = build_context_bundle(item)
    cap = max_context_tokens if max_context_tokens > 0 else 0

    tokens = bundle_tokens(bundle)
    dropped: list[str] = []
    overflow: dict[str, int] | None = None
    framed_as = framing_type(item)
    routing = routing_for(framed_as)

    if cap > 0 and tokens > cap:
        bundle, dropped = _shrink(bundle, cap=cap)
        tokens = bundle_tokens(bundle)
        if tokens > cap:
            # Even the irreducible pointer bundle is over cap. This is not a
            # one-screen decision, so it is not presented as one.
            bundle = _pointer_bundle(bundle)
            tokens = bundle_tokens(bundle)
            overflow = {"tokens": tokens, "cap": cap}
            routing = ROUTING_SCHEDULED_REVIEW

    framed["context_bundle"] = bundle
    framed["context_tokens"] = tokens
    framed["context_cap"] = cap
    framed["context_decomposed"] = bool(dropped)
    if dropped:
        framed["context_dropped"] = dropped
    if overflow is not None:
        framed["context_overflow"] = overflow
    framed["reversibility"] = reversibility_for(framed_as)
    framed["routing"] = routing
    framed["proposed_default"] = proposed_default_for(framed_as)
    framed["response_schema"] = response_schema_for_item(item)
    framed["escalation_rationale"] = escalation_rationale_for(item)
    subjects = subjects_for(item)
    if subjects:
        framed["subjects"] = subjects
    digest = state_digest_for(item)
    presentation = (
        copy.deepcopy(stored_presentation)
        if stored_presentation is not None
        else template_presentation(item)
    )
    framed["contract_version"] = CONTRACT_VERSION
    # athenaeum#4195: a held item was answered already and cannot be again, except
    # a held fold, whose merge proposal is still open.
    held = item.get("state") == STATE_HELD
    framed["state"] = STATE_HELD if held else STATE_PENDING
    framed["hold_reason"] = item.get("hold_reason")  # also on a fold's open proposal
    framed["answerable"] = (
        not held or decision_type == "merge"
    ) and answerable_as(decision_type) is not None
    framed["presentation"] = presentation
    framed["fingerprint"] = fingerprint_for(item, presentation, digest)
    framed["priority"] = priority_for(item, routing=routing, today=today)
    return framed


def validate_answer(decision_type: str, answer: dict[str, Any]) -> list[str]:
    """Validate ``answer`` against ``decision_type``'s response schema.

    Returns a list of human-readable validation errors — empty when the
    answer is valid. Returning errors rather than raising keeps this usable
    from :mod:`athenaeum.decision_answers`'s fail-soft applier, which must
    record a refusal and move on rather than abort a batch.
    """
    import jsonschema

    schema = response_schema_for(decision_type)
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(answer), key=lambda e: list(e.path))
    return [
        f"{'/'.join(str(p) for p in error.path) or '<answer>'}: {error.message}"
        for error in errors
    ]


#: Prefix every error :func:`validate_answer` locates on the ``verdict``
#: property carries. Used by :func:`shape_errors_only`.
_VERDICT_ERROR_PREFIX = "verdict:"


def shape_errors_only(errors: list[str]) -> list[str]:
    """Drop the errors that are about a verdict's VALUE rather than its SHAPE.

    The response schema and the per-type resolvers overlap on exactly one
    thing: whether a verdict string is in the type's vocabulary. Both can
    detect it, and if both report it the same condition acquires two error
    codes — ``schema_invalid`` here and the resolver's long-established
    ``invalid_decision``, which the MCP mutators document as part of their
    contract.

    So the line is drawn here rather than left to chance: the schema owns the
    answer's shape (unknown keys, wrong types, a missing verdict), and each
    resolver keeps owning its own verdict vocabulary. Errors located on the
    ``verdict`` property are therefore dropped — not ignored, but deferred to
    the resolver that is about to see the same answer and report it with a
    per-type message.
    """
    return [error for error in errors if not error.startswith(_VERDICT_ERROR_PREFIX)]


#: Queue item ``type`` -> the ``decision_type``
#: :func:`athenaeum.decision_answers.apply_decision_answers` dispatches on.
#:
#: The two id spaces are NOT the same vocabulary, which is easy to miss: the
#: outbound view tags seven types, while the inbound applier registers four
#: (:data:`athenaeum.decision_answers.VALID_DECISION_TYPES`). Handing the
#: applier an outbound tag it does not register raises, so any interface that
#: accepts a type from ``decisions list`` must translate through this table
#: and refuse what it cannot route.
#:
#: ``confirmation`` maps to ``question`` because that is literally how it is
#: stored and resolved — a confirmation IS a block in
#: ``_pending_questions.md`` with ``decision_kind: confirmation``, and
#: :func:`athenaeum.decisions.confirmation_to_decision` is explicit that
#: nothing about its resolution differs. Nothing is lost by recording the
#: answer against the question path: the confirmation-ness lives in the
#: block, not in the answer file.
#:
#: ``retraction`` is deliberately ABSENT rather than guessed at. It has no
#: inbound applier at all, so there is nothing to translate to, and inventing
#: one here would be a cut-over smuggled in through a lookup table.
ANSWERABLE_AS: dict[str, str] = {
    "question": "question",
    "confirmation": "question",
    "merge": "merge",
    "audit": "audit",
    "proposed-rule": "proposed-rule",
    # Issue athenaeum#1993: a dedicated applier, NOT routed through
    # "question" -- a coordinate answer writes coordinates and triggers a
    # mechanical re-compare, which the free-text question path knows
    # nothing about. See `athenaeum.decision_answers._apply_coordinate_answer`.
    "coordinate": "coordinate",
    # Issue athenaeum#2018 (athenaeum#719 Plan step 6): a dedicated applier,
    # proposal-only -- see `athenaeum.decision_answers.
    # _apply_auto_apply_threshold_proposal_answer`.
    "auto-apply-threshold": "auto-apply-threshold",
    # Issue athenaeum#2016: self-mapped -- the outbound queue tag and the
    # inbound applier's decision_type are the SAME string for this type
    # (no translation needed, matching merge/audit/proposed-rule/coordinate).
    "dimension-proposal": "dimension-proposal",
    # Issue athenaeum#2547: self-mapped, like every type whose outbound
    # queue tag and inbound applier type are the same string. Answerable
    # from day one (unlike "dimension-proposal" pre-ratification): the
    # applier -- `athenaeum.decision_answers._apply_page_recompile_answer`
    # -- lands in the same slice that raises the item, because an item
    # nobody can answer would just be a second, slower way of leaving an
    # oversized page alone.
    "page-recompile": "page-recompile",
    # Issue athenaeum#2649: self-mapped; answerable from day one -- the
    # applier lands in the slice that files the item.
    "relevance-policy-edit": "relevance-policy-edit",
    # Issue athenaeum#3540: self-mapped; applier is
    # `athenaeum.decision_answers._apply_quarantine_answer`.
    "quarantine": "quarantine",
}


#: ``type -> (one, many)``: the words a count uses for each type (athenaeum#4238).
_DECISION_NOUNS: dict[str, tuple[str, str]] = {
    "question": ("question", "questions"),
    "confirmation": ("confirmation", "confirmations"),
    "merge": ("merge", "merges"),
    "retraction": ("retraction", "retractions"),
    "audit": ("audit", "audits"),
    "proposed-rule": ("proposed rule", "proposed rules"),
    "coordinate": ("coordinate question", "coordinate questions"),
    "auto-apply-threshold": ("auto-apply threshold change", "auto-apply threshold changes"),
    "dimension-proposal": ("proposed dimension", "proposed dimensions"),
    "page-recompile": ("page recompile", "page recompiles"),
    "relevance-policy-edit": ("relevance policy edit", "relevance policy edits"),
    "quarantine": ("quarantined item", "quarantined items"),
}


def counted(decision_type: str, n: int) -> str:
    """*n* items of *decision_type*, in plain words."""
    one, many = _DECISION_NOUNS.get(decision_type, (decision_type, f"{decision_type}s"))
    return f"{n} {one if n == 1 else many}"


def split_answerable(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """*items* as ``(answerable, unanswerable)`` by their type (athenaeum#4238)."""
    answerable: list[dict] = []
    unanswerable: list[dict] = []
    for item in items:
        known = answerable_as(str(item.get("type") or "")) is not None
        (answerable if known else unanswerable).append(item)
    return answerable, unanswerable


def answerable_as(decision_type: str) -> str | None:
    """The applier's ``decision_type`` for a queue item type, or ``None``.

    ``None`` means the item cannot currently be answered through the answer
    interface — see :data:`ANSWERABLE_AS`. Callers must refuse cleanly on
    ``None`` rather than passing the value through, which raises.
    """
    return ANSWERABLE_AS.get(decision_type)
