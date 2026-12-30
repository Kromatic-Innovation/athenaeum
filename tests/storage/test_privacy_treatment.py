# SPDX-License-Identifier: Apache-2.0
"""One declared privacy treatment per stored artifact (athenaeum#3521).

Every artifact is ``route`` (free text: classify, route a private value to its vault),
``verify`` (a machine record: classify, refuse a private value, never rewrite) or
``opaque`` (not text: never classified). The declaration also says where the artifact is
placed, so no caller decides it.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import ledger_text, registry
from athenaeum.storage.facade import Space, StorageFacade
from athenaeum.storage.registry import (
    ARTIFACT_REGISTRY,
    OPAQUE,
    ROUTE,
    SEALED_LEDGERS_WITH_FREE_TEXT,
    TREATMENTS,
    VERIFY,
    privacy_treatment,
)
from athenaeum.storage.screen import ScreeningError
from athenaeum.storage.wiki_dir import DirView
from tests.storage.facade_support import facade
from tests.storage.test_screening import PRIVATE, ROUTED, SentinelClassifier, config

# The tables ``ledger_text`` held before athenaeum#3521, frozen. The test compares
# membership against these, never a count.
_OLD_FREE_TEXT: dict[str, frozenset[str]] = {
    "_answers_closed.jsonl": frozenset({"entity", "reason"}),  # athenaeum#4242
    "_corrections_applied.jsonl": frozenset({"submitter", "source"}),
    "_merge_provenance.jsonl": frozenset(
        {"aliases_added", "links_rewritten", "folded_sources"} | {"page_uids"}  # athenaeum#4462
    ),
    "_rename_provenance.jsonl": frozenset({"old_name", "new_name", "reason", "by"}),
    "_axiom_governance.jsonl": frozenset({"reason"}),
    "_calibration.jsonl": frozenset({"reason", "note"}),
    "_auto_apply_proposals.jsonl": frozenset({"note"}),
    "_decision_presentations.jsonl": frozenset({"presentation"}),
    # athenaeum#4155: added after athenaeum#3521.
    "_triage_recommendations.jsonl": frozenset(
        {"value", "rationale", "evidence", "basis", "ref"}
        # athenaeum#4353: written by a researcher.
        | {"decline_reason", "researcher_version"}
    ),
    "_decisions_queue.jsonl": frozenset({"*"}),
    "_dimension_proposals.jsonl": frozenset(
        {"separates", "example_pairs", "name", "reason", "applies_to", "backfill_plan"}
    ),
    "_drops.jsonl": frozenset({"excerpt", "reason"}),
    "_field_constraint_violations.jsonl": frozenset({"value", "name"}),
    "_type_rejected.jsonl": frozenset({"name"}),
    "_store_link_rejected.jsonl": frozenset({"violations"}),
    "_page_recompiles.jsonl": frozenset({"*"}),
    "_policy_pack_edit_proposals.jsonl": frozenset({"rationale", "proposed_diff"}),
    "_quarantine.jsonl": frozenset({"detail", "note"}),
    "_reasoning_tier_decisions.jsonl": frozenset({"reason"}),
    "_relevance_policy_audit.jsonl": frozenset({"rule", "before", "after", "command"}),
    "_relevance_policy_edit_proposals.jsonl": frozenset({"rationale", "note", "rule", "rule_key"}),
    "_resolution_claims.jsonl": frozenset({"note", "reason"}),
    "_pending_retractions.jsonl": frozenset({"reason"}),
    "_rule_proposals.jsonl": frozenset(
        {"rule_yaml", "projected_impact", "rationale", "rule_name", "note"}
    ),
    "_schema_amendment_proposals.jsonl": frozenset({"proposed_amendment", "field_group"}),
    "_tier_movement_proposals.jsonl": frozenset({"rationale"}),
    "_supersessions.jsonl": frozenset({"reason", "located_passages"}),
    "_verdicts_history.jsonl": frozenset({"*"}),
    "_verdicts/": frozenset({"decided_by", "stale_reason", "basis"}),
    "_transcript_receipts/": frozenset(
        {
            "witness_paste",
            "witness_miss",
            "witness_ref",
            "transcript_entrypoint",
            "transcript_origin",
        }
    ),
    "_store_decisions/": frozenset({"question", "pages", "other_pages", "detail"}),
}
_OLD_WITHOUT_FREE_TEXT = frozenset(
    {
        "_note_corrections_applied.jsonl",
        "_decision_budget_events.jsonl",
        "_decision_budget_shapes.jsonl",
        "_triage_agreement.jsonl",  # athenaeum#4360
        "_triage_settled.jsonl",  # athenaeum#4361
        "_privacy_clears.jsonl",  # athenaeum#3999
        "_raise_ledger.jsonl",
        "_raise_acceptance.jsonl",
        # In the store since athenaeum#3662; ``verify`` before and after the move.
        "_decay_sweep_records.jsonl",
        "_adapter_provenance_records.jsonl",
        "_redaction_ledger.jsonl",
        "_shape_rules_applied.jsonl",
        "_shape_rule_dispositions.jsonl",
        "_witness_anchors/",
        "_store_reviews/",
    }
)
_OLD_SCREENED_NAMESPACES = frozenset({"raw", "quarantine", "queue", "pages"})


def line(**record: Any) -> bytes:
    return (json.dumps(record) + "\n").encode()


@pytest.fixture
def owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def test_every_registered_artifact_has_exactly_one_treatment() -> None:
    assert ARTIFACT_REGISTRY
    for row in ARTIFACT_REGISTRY:
        assert row.privacy_treatment in TREATMENTS, row.name
        assert isinstance(row.privacy_treatment, str)
    assert TREATMENTS == frozenset({ROUTE, VERIFY, OPAQUE})


def test_undeclared_name_is_verify() -> None:
    assert privacy_treatment("ledgers", "_never_heard_of.jsonl") == VERIFY
    assert privacy_treatment("state", "anything.json") == VERIFY
    assert privacy_treatment("no-such-namespace", "x") == VERIFY


def test_treatment_matches_previous_tables() -> None:
    for name, fields in _OLD_FREE_TEXT.items():
        assert privacy_treatment("ledgers", name) == ROUTE, name
        assert ledger_text.free_text_fields(name) == fields, name
    for name in _OLD_WITHOUT_FREE_TEXT:
        assert privacy_treatment("ledgers", name) == VERIFY, name
        assert ledger_text.free_text_fields(name) == frozenset(), name
    for namespace in _OLD_SCREENED_NAMESPACES:
        assert privacy_treatment(namespace, "anything.md") == ROUTE, namespace
    # Membership both ways: the registry adds nothing the old tables did not declare.
    assert set(ledger_text.LEDGER_FREE_TEXT) == set(_OLD_FREE_TEXT)
    assert set(ledger_text.LEDGERS_WITHOUT_FREE_TEXT) == set(_OLD_WITHOUT_FREE_TEXT)
    others = {"config", "state", "ledgers"}
    assert {n for n in registry.STORE_NAMESPACES if privacy_treatment(n, "x") == ROUTE} == (
        _OLD_SCREENED_NAMESPACES
    ), others


def test_verify_refuses_a_private_value_and_keeps_clean_bytes(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    name = "_decision_budget_events.jsonl"
    assert privacy_treatment("ledgers", name) == VERIFY
    with pytest.raises(ScreeningError) as err:
        store.ledgers.append(name, line(batch_id=PRIVATE))
    assert PRIVATE not in str(err.value)
    assert store.ledgers.stat(name) is None  # nothing was written
    clean = line(batch_id="b-1", count=3)
    store.ledgers.append(name, clean)
    assert store.ledgers.read(name) == clean


@pytest.mark.parametrize("field", ["decline_reason", "researcher_version"])
def test_a_triage_decline_row_keeps_no_private_value(
    tmp_path: Path, owner: Any, field: str
) -> None:
    """athenaeum#4353: the fields a researcher writes are routed, not stored raw."""
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    name = "_triage_recommendations.jsonl"
    store.ledgers.append(name, line(id="d-1", **{field: f"{PRIVATE} {ROUTED}"}))
    kept = store.ledgers.read(name)
    assert PRIVATE.encode() not in kept and ROUTED.encode() not in kept
    assert b"d-1" in kept


def test_opaque_is_never_classified(tmp_path: Path, owner: Any) -> None:
    class Raising:
        def classify(self, text: str, *, page_type: str | None, source: str | None) -> list[Any]:
            raise AssertionError("an opaque write must not be classified")

    store = facade(tmp_path, config(), classifier=Raising())
    name = "_witness_anchors/proofs/2026-01.ots"
    assert privacy_treatment("ledgers", name) == OPAQUE
    store.ledgers.append(name, b"\x00\x01binary proof")
    assert store.ledgers.read(name) == b"\x00\x01binary proof"


_SELECTORS = ("treatment", "privacy", "screen", "verify", "opaque", "skip", "bypass", "route")


def test_no_public_signature_selects_a_treatment() -> None:
    checked = 0
    for cls in (DirView, Space, StorageFacade):
        for attr, member in vars(cls).items():
            if attr.startswith("_") or not callable(member):
                continue
            if not any(
                word in attr for word in ("put", "append", "write", "move", "answer", "delete")
            ):
                continue
            checked += 1
            for param in inspect.signature(member).parameters:
                assert not any(word in param.lower() for word in _SELECTORS), (
                    f"{cls.__name__}.{attr} takes {param!r}, which could select a treatment"
                )
    assert checked >= 6


def test_sealed_ledgers_with_free_text_are_listed() -> None:
    sealed_with_text = {
        row.ledger_key
        for row in ARTIFACT_REGISTRY
        if row.seals_rows and row.privacy_treatment == ROUTE
    }
    assert sealed_with_text, "survey found no sealed ledger with free text"
    assert set(SEALED_LEDGERS_WITH_FREE_TEXT) == sealed_with_text
    for key, decision in SEALED_LEDGERS_WITH_FREE_TEXT.items():
        assert decision.treatment in (ROUTE, VERIFY), key
        assert decision.reason, key
        assert privacy_treatment("ledgers", key) == decision.treatment, key


def test_every_artifact_declares_where_it_is_placed() -> None:
    for row in ARTIFACT_REGISTRY:
        expected = (
            registry.PLACEMENT_BY_PAGE_TYPE
            if row.face == "store" and row.namespace == "pages"
            else registry.PLACEMENT_DEFAULT
        )
        assert row.placement == expected, row.name


def test_routing_reads_the_placement_declaration(monkeypatch: Any) -> None:
    from athenaeum.storage import routing

    cfg = config(extra_routes=[{"page_type": "secret", "to": ["vault"]}])
    secret = routing.Ref("pages", "a.md", "secret")
    placed = routing.resolve(secret, config=cfg)
    assert not isinstance(placed, routing.Discard)
    assert [loc for loc, _ in placed] == ["vault"]
    # Only an artifact whose declaration places it by page type is routed by it, so a
    # caller cannot place a ledger or a queue file by naming a page type.
    assert registry.placement("pages") == registry.PLACEMENT_BY_PAGE_TYPE
    assert registry.placement("ledgers") == registry.PLACEMENT_DEFAULT
    monkeypatch.setattr(
        routing._registry, "placement", lambda namespace, name="": registry.PLACEMENT_DEFAULT
    )
    flat = routing.resolve(secret, config=cfg)
    assert not isinstance(flat, routing.Discard)
    assert [loc for loc, _ in flat] == [routing.DEFAULT_ADAPTER_NAME]
