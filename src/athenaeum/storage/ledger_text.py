# SPDX-License-Identifier: Apache-2.0
"""Which fields of an in-store ledger may carry free text (athenaeum#3457).

A ledger append is screened (:meth:`athenaeum.storage.facade.StorageFacade.append`)
like any other write, but a ledger row is structured: most of its fields are ids,
hashes, enums and timestamps, and a few can carry text copied from a note or typed
by an operator or a model. This module declares, per ledger, which fields those
are. The facade screens a declared field as free text (a private value is routed to
its vault or discarded) and **refuses** a row that carries a private value in any
other field: a writer that puts free text where it declared none has broken its
own declaration, and an unscreened value must never reach history.

``*`` stands for "every field" and is used where a row's shape is not fixed (a plan,
a queue of decisions). A ledger named in :data:`LEDGERS_WITHOUT_FREE_TEXT` carries
none. A ledger in neither table is treated as carrying none, so an undeclared
writer is refused the moment it stores a private value, and
``tests/storage/test_screening_followups.py`` fails until its author declares it.

The table is deliberately small and flat so it can move to the artifact registry
(``store.ARTIFACT_REGISTRY``'s ``free_text`` column, athenaeum#3240) unchanged:
:func:`free_text_fields` is the only reader.

Layering: the storage seam (tier 3). Standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping

__all__ = [
    "ALL",
    "LEDGERS_WITHOUT_FREE_TEXT",
    "LEDGER_FREE_TEXT",
    "OUT_OF_STORE_LEDGERS",
    "canonical",
    "free_text_fields",
]

#: Every field of the row may carry free text.
ALL = "*"

_DIRECTORY_LEDGERS = frozenset(
    {
        "_verdicts",
        "_transcript_receipts",
        "_witness_anchors",
        "_store_reviews",
        "_store_decisions",
    }
)


def _f(*names: str) -> frozenset[str]:
    return frozenset(names)


#: Ledger -> the row fields that can carry free text. A file ledger is keyed by its
#: file name, a directory of month shards by ``<directory>/``.
LEDGER_FREE_TEXT: Mapping[str, frozenset[str]] = {
    "_corrections_applied.jsonl": _f("submitter", "source"),
    "_merge_provenance.jsonl": _f("aliases_added", "links_rewritten", "folded_sources"),
    "_rename_provenance.jsonl": _f("old_name", "new_name", "reason", "by"),
    "_axiom_governance.jsonl": _f("reason"),
    "_calibration.jsonl": _f("reason", "note"),
    "_auto_apply_proposals.jsonl": _f("note"),
    "_decision_presentations.jsonl": _f("presentation"),
    "_decisions_queue.jsonl": _f(ALL),
    "_dimension_proposals.jsonl": _f(
        "separates", "example_pairs", "name", "reason", "applies_to", "backfill_plan"
    ),
    "_drops.jsonl": _f("excerpt", "reason"),
    "_field_constraint_violations.jsonl": _f("value", "name"),
    "_type_rejected.jsonl": _f("name"),
    "_store_link_rejected.jsonl": _f("violations"),
    "_page_recompiles.jsonl": _f(ALL),
    "_policy_pack_edit_proposals.jsonl": _f("rationale", "proposed_diff"),
    "_quarantine.jsonl": _f("detail", "note"),
    "_reasoning_tier_decisions.jsonl": _f("reason"),
    "_relevance_policy_audit.jsonl": _f("rule", "before", "after", "command"),
    "_relevance_policy_edit_proposals.jsonl": _f("rationale", "note", "rule", "rule_key"),
    "_resolution_claims.jsonl": _f("note", "reason"),
    "_pending_retractions.jsonl": _f("reason"),
    "_rule_proposals.jsonl": _f("rule_yaml", "projected_impact", "rationale", "rule_name", "note"),
    "_schema_amendment_proposals.jsonl": _f("proposed_amendment", "field_group"),
    "_tier_movement_proposals.jsonl": _f("rationale"),
    "_supersessions.jsonl": _f("reason", "located_passages"),
    "_verdicts_history.jsonl": _f(ALL),
    "_verdicts/": _f("decided_by", "stale_reason", "basis"),
    "_transcript_receipts/": _f(
        "witness_paste", "witness_miss", "witness_ref", "transcript_entrypoint", "transcript_origin"
    ),
    "_store_decisions/": _f("question", "pages", "other_pages", "detail"),
}

#: In-store ledgers whose rows are ids, hashes, enums, counts and timestamps only.
LEDGERS_WITHOUT_FREE_TEXT: frozenset[str] = frozenset(
    {
        "_note_corrections_applied.jsonl",
        "_decision_budget_events.jsonl",
        "_decision_budget_shapes.jsonl",
        "_raise_ledger.jsonl",
        "_raise_acceptance.jsonl",
        "_shape_rules_applied.jsonl",
        "_shape_rule_dispositions.jsonl",
        "_witness_anchors/",
        "_store_reviews/",
    }
)

#: Underscore-named ``.jsonl`` files that are not in-store ledgers: machine-local
#: kinds, the contacts root, the off-corpus surface and raw-tree files.
OUT_OF_STORE_LEDGERS: frozenset[str] = frozenset(
    {
        "_adapter_provenance_records.jsonl",
        "_attribution_log.jsonl",
        "_attribution_memo.jsonl",
        "_attribution_observe_report_acks.jsonl",
        "_attribution_observe_reports.jsonl",
        "_contact_record_retirements.jsonl",
        "_decay_sweep_records.jsonl",
        "_last_turn_topics.jsonl",
        "_ledger.jsonl",
        "_observation_supersessions.jsonl",
        "_observations.jsonl",
        "_push_records.jsonl",
        "_push_references.jsonl",
        "_redaction_ledger.jsonl",
        "_resolved_contradictions.jsonl",
        "_retirements.jsonl",
        "_store_intake_dispatch.jsonl",
    }
)


def canonical(name: str) -> str:
    """The declaration key of ledger object *name* (``wiki/``-relative or root-relative)."""
    head, sep, _rest = name.partition("/")
    if sep and head in _DIRECTORY_LEDGERS:
        return f"{head}/"
    return name


def free_text_fields(name: str) -> frozenset[str]:
    """The fields of ledger *name* that may carry free text; empty when it carries none."""
    return LEDGER_FREE_TEXT.get(canonical(name), frozenset())
