# SPDX-License-Identifier: Apache-2.0
"""Copies that differ only in engine bookkeeping are one record (athenaeum#4153)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.audit import AUDIT_BOOKKEEPING_KEYS, AuditVerdict, apply_verdict_to_meta
from athenaeum.decisions import list_pending_decisions
from athenaeum.name_collisions import classify_collision, scan_name_collisions
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.registry import identity_handle_keys
from tests.store_support import queue_store
from tests.test_name_collision_union_4152 import _page, _proposal, _run, _store


def _classify(wiki: Path) -> str:
    collisions = scan_name_collisions(_store(wiki))
    assert len(collisions) == 1
    return classify_collision(collisions[0])


def _bookkeeping(day: str) -> dict[str, Any]:
    return {
        "created": day,
        "last_audited": f"{day}T00:00:00Z",
        "audit_version": f"audit-{day}",
        "schema_version": int(day[-1]),
        "audit_findings": {"valid_from": f"undeterminable as of {day}"},
    }


def test_copies_differing_only_in_bookkeeping_are_unambiguous(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", **_bookkeeping("2026-01-01"))
    _page(wiki, "bbb-example.md", **_bookkeeping("2026-01-02"))
    assert _classify(wiki) == "unambiguous"


def test_every_key_the_audit_pass_writes_is_listed_as_bookkeeping(tmp_path: Path) -> None:
    meta: dict[str, Any] = {"uid": "u", "name": "n", "type": "company"}
    before = set(meta)
    verdict = AuditVerdict(
        path=tmp_path / "p.md",
        uid="u",
        audited_at="2026-01-01T00:00:00Z",
        audit_version="audit-v1",
        coordinate_fills={"claimed_scope": "org"},
        audit_findings={"valid_from": "undeterminable", "valid_until": "undeterminable"},
    )
    apply_verdict_to_meta(meta, verdict)

    written = set(meta) - before - set(verdict.coordinate_fills)
    assert "schema_version" in written
    assert written <= AUDIT_BOOKKEEPING_KEYS


def test_shared_registered_key_is_stated_when_other_fields_differ(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", apollo_organization_id="org-1", industry="Widgets")
    _page(wiki, "bbb-example.md", apollo_organization_id="org-1", industry="Gadgets")
    _run(wiki)

    rationale = _proposal(wiki).rationale
    assert "apollo_organization_id" in rationale
    assert "identity is not in question" in rationale


def test_copies_sharing_a_registered_key_are_unambiguous(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", domains=["one.example"], **_bookkeeping("2026-01-01"))
    _page(wiki, "bbb-example.md", domains=["one.example"], **_bookkeeping("2026-01-02"))
    assert _classify(wiki) == "unambiguous"


def test_different_values_for_one_registered_key_are_never_unambiguous(tmp_path: Path) -> None:
    for index, (key, first, second) in enumerate(
        [
            ("apollo_organization_id", "org-1", "org-2"),
            ("domains", ["one.example"], ["two.example"]),
        ]
    ):
        wiki = tmp_path / str(index) / "wiki"
        _page(wiki, "aaa-example.md", **{key: first})
        _page(wiki, "bbb-example.md", **{key: second})
        assert _classify(wiki) == "ambiguous"
        _run(wiki)
        assert "identity is not in question" not in _proposal(wiki).rationale


def test_a_differing_identity_key_withholds_the_identity_statement(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", domains=["one.example"], apollo_organization_id="org-1")
    _page(wiki, "bbb-example.md", domains=["one.example"], apollo_organization_id="org-2")
    _run(wiki)
    assert "identity is not in question" not in _proposal(wiki).rationale


def test_identity_keys_leave_out_handles_that_do_not_identify(tmp_path: Path) -> None:
    keys = identity_handle_keys("company")
    assert "apollo_organization_id" in keys
    assert "handles_verified" not in keys
    assert "partner_domains" not in keys
    assert identity_handle_keys(None) == ()


def test_growing_group_leaves_one_open_item(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "bbb-example.md", industry="Widgets")
    _page(wiki, "ccc-example.md", industry="Gadgets")
    _run(wiki)
    smaller = _proposal(wiki).id

    _page(wiki, "ddd-example.md", industry="Sprockets")
    _run(wiki)

    larger = _proposal(wiki)
    assert larger.id != smaller
    assert [d["id"] for d in list_pending_decisions(_store(wiki))] == [larger.id]
    archive = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert f"superseded by {larger.id}" in archive


def test_same_group_under_a_new_target_leaves_one_open_item(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", industry="Widgets")
    two = _page(wiki, "bbb-example.md", industry="Gadgets")
    _run(wiki)
    first = _proposal(wiki).id

    two.write_text(two.read_text(encoding="utf-8") + "Now the longest body.\n", encoding="utf-8")
    _run(wiki)

    assert _proposal(wiki).id != first


def test_superseded_proposal_does_not_bind_a_group_that_shrinks_back(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "bbb-example.md", industry="Widgets")
    _page(wiki, "ccc-example.md", industry="Gadgets")
    _run(wiki)
    third = _page(wiki, "ddd-example.md", industry="Sprockets")
    _run(wiki)
    third.unlink()

    counts = _run(wiki)

    assert counts["ruled_out"] == 0
    open_sources = [
        sorted(Path(s).name for s in p.sources)
        for p in parse_pending_merges(wiki / "_pending_merges.md")
        if not p.resolved
    ]
    assert ["bbb-example.md", "ccc-example.md"] in open_sources


def test_superseded_subset_stays_ruled_while_the_larger_proposal_is_open(tmp_path: Path) -> None:
    from athenaeum.pending_merges import NAME_COLLISION_RATIONALE_PREFIX, write_pending_merge
    from athenaeum.prior_rulings import load_prior_rulings, match_rulings

    wiki = tmp_path / "wiki"
    one = _page(wiki, "aaa-example.md", industry="Widgets")
    two = _page(wiki, "bbb-example.md", industry="Gadgets")
    write_pending_merge(
        wiki / "_pending_merges.md", store=queue_store(wiki / "_pending_merges.md"),
        merge_target_name=one.stem,
        sources=[str(one), str(two)],
        rationale=f"{NAME_COLLISION_RATIONALE_PREFIX}: an earlier, smaller group",
        draft_merged_body=one.read_text(encoding="utf-8"),
        confidence=0.5,
    )
    third = _page(wiki, "ccc-example.md", industry="Sprockets")
    _run(wiki)
    pair = ["aaa-example.md", "bbb-example.md"]

    assert match_rulings(load_prior_rulings(_store(wiki)), pair).in_force is not None
    third.unlink()
    assert match_rulings(load_prior_rulings(_store(wiki)), pair).in_force is None
