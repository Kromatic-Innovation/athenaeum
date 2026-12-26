# SPDX-License-Identifier: Apache-2.0
"""``decisions count`` leads with what can be answered (athenaeum#4238)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter


from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import decision_framing, decision_notify, storage, tier_movement_proposals
from athenaeum.cli import main
from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import list_pending_decisions
from athenaeum.librarian import _run_tier_movement_proposals_phase
from athenaeum.pending_merges import render_block
from athenaeum.tier_movement_proposals import (
    default_tier_movement_proposals_ledger_path,
    list_pending_tier_movement_proposals,
    run_tier_movement_proposal_drafting,
    withdraw_unanswerable_tier_movement_proposals,
)
from athenaeum.usage_report import ClaimUsage
from tests.test_held_approve_listing_4195 import _held_approve, kb  # noqa: F401
from tests.test_sibling_proposal_rail_phases import _make_ctx, _master_config

CONFIG = {"librarian": {"tier_movement_proposals_enabled": True}}


def _usage(claim: str, pushed: int) -> ClaimUsage:
    return ClaimUsage(
        id=claim,
        pushed_count=pushed,
        referenced_count=0,
        last_pushed="2026-01-01T00:00:00+00:00",
        last_referenced=None,
    )


def _draft(store: Any, pushed: int) -> Any:
    return run_tier_movement_proposal_drafting(
        store=store, config=CONFIG, usages={"claim-1": _usage("claim-1", pushed)}
    )


def _report(store: Any) -> list[dict]:
    path = store.directory("wiki") / "_tier_movement_report.json"
    return json.loads(path.read_text(encoding="utf-8"))["claims"]


def _old_proposals(store: Any, count: int) -> None:
    """A ledger as an earlier release left it: one pending proposal per snapshot."""
    path = default_tier_movement_proposals_ledger_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps(
                {
                    "kind": "proposal",
                    "id": f"old-{n}",
                    "claim_id": f"claim-{n % 10}",
                    "created_at": "2026-01-01T00:00:00Z",
                }
            )
            + "\n"
            for n in range(count)
        ),
        encoding="utf-8",
    )


def _unanswerable(kb: Path) -> None:
    (kb / "wiki" / "_policy_pack_edit_proposals.jsonl").write_text(
        json.dumps(
            {
                "kind": "proposal",
                "id": "edit-1",
                "created_at": "2026-01-01T00:00:00Z",
                "rationale": "r",
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_two_drafts_with_changed_counts_leave_one_row_and_no_queue_item(store: Any) -> None:
    _draft(store, 10)
    second = _draft(store, 11)

    assert [(r["claim_id"], r["pushed_count"]) for r in _report(store)] == [("claim-1", 11)]
    assert (second.proposed, second.skipped_pending) == (0, 1)
    assert list_pending_tier_movement_proposals(store) == []
    assert list_pending_decisions(store) == []


def test_a_claim_that_no_longer_crosses_the_threshold_leaves_the_report(store: Any) -> None:
    _draft(store, 10)
    _draft(store, 1)

    assert _report(store) == []


def test_old_pending_proposals_are_not_listed_even_before_the_pass(store: Any) -> None:
    _old_proposals(store, 3)

    assert list_pending_decisions(store) == []


def test_three_thousand_are_withdrawn_in_one_append_and_only_once(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_proposals(store, 3000)
    appends: list[int] = []
    real = tier_movement_proposals._append_jsonl_line

    def counted(path: Path, line: str) -> None:
        appends.append(line.count("\n"))
        real(path, line)

    monkeypatch.setattr(tier_movement_proposals, "_append_jsonl_line", counted)

    assert withdraw_unanswerable_tier_movement_proposals(store=store) == 3000
    assert appends == [3000]
    assert list_pending_tier_movement_proposals(store) == []
    assert withdraw_unanswerable_tier_movement_proposals(store=store) == 0
    assert appends == [3000]
    ledger = default_tier_movement_proposals_ledger_path(store).read_text(encoding="utf-8")
    last = json.loads(ledger.splitlines()[-1])
    assert (last["kind"], last["id"]) == ("withdraw", "old-2999")
    assert "nothing can answer" in last["reason"]


def test_nothing_is_withdrawn_once_the_type_can_be_answered(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_proposals(store, 2)
    monkeypatch.setitem(
        decision_framing.ANSWERABLE_AS, "tier-movement-proposal", "tier-movement-proposal"
    )

    assert withdraw_unanswerable_tier_movement_proposals(store=store) == 0
    assert len(list_pending_tier_movement_proposals(store)) == 2


def test_count_agrees_with_the_digest_and_counts_held_apart(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _held_approve(kb, capsys)
    _unanswerable(kb)

    assert main(["decisions", "count", "--json", "--path", str(kb)]) == 0
    counted = json.loads(capsys.readouterr().out)
    digest = queue_digest(storage.facade_for(kb))

    assert counted["unanswerable"] == digest["unanswerable_total"] == 1
    assert counted["answerable"] == digest["pending_total"] - digest["unanswerable_total"] == 0
    assert counted["held"] == digest["held_total"] == 1
    assert counted["by_type"] == {"policy-pack-edit": 1}
    assert counted["count"] == 1
    assert main(["decisions", "count", "--path", str(kb)]) == 0
    assert capsys.readouterr().out.startswith(
        "0 decisions pending; 1 held answer to finish; 1 more cannot be answered yet; "
        "oldest pending "
    )


def test_count_text_leads_with_what_can_be_answered(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (kb / "wiki" / "_pending_questions.md").write_text(
        "# Pending Questions\n\n"
        '## [2026-07-01] Entity: "Acme Corp" (from sessions/x.md)\n'
        "- [ ] Is Acme still Series A?\n"
        "**Conflict type**: principled\n"
        "**Description**: two conflicting statements\n",
        encoding="utf-8",
    )
    _unanswerable(kb)

    assert main(["decisions", "count", "--path", str(kb)]) == 0
    text = capsys.readouterr().out.strip()

    assert text.startswith(
        "1 decision pending (1 question, 0 merges); 1 more cannot be answered yet; "
        "oldest pending "
    )


def _ledger_bytes(store: Any) -> bytes:
    return default_tier_movement_proposals_ledger_path(store).read_bytes()


def test_an_unchanged_report_is_not_written_again(store: Any) -> None:
    _draft(store, 10)
    path = store.directory("wiki") / "_tier_movement_report.json"
    path.write_text(path.read_text(encoding="utf-8") + " \n", encoding="utf-8")
    first = path.read_bytes()

    _draft(store, 10)
    assert path.read_bytes() == first
    _draft(store, 11)
    assert path.read_bytes() != first


def test_a_damaged_report_is_replaced(store: Any) -> None:
    path = store.directory("wiki") / "_tier_movement_report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff not json")

    _draft(store, 10)

    assert [r["claim_id"] for r in _report(store)] == ["claim-1"]


@pytest.mark.parametrize(
    "tail",
    [b'{"kind": "proposal", "id": "torn', b"\xff\n"],
    ids=["torn-last-line", "invalid-byte"],
)
def test_a_spoiled_line_does_not_stop_the_withdrawal(tail: bytes, store: Any) -> None:
    _old_proposals(store, 3)
    path = default_tier_movement_proposals_ledger_path(store)
    path.write_bytes(path.read_bytes() + tail)

    assert withdraw_unanswerable_tier_movement_proposals(store=store) == 3
    assert list_pending_tier_movement_proposals(store) == []


def test_an_answered_proposal_is_not_withdrawn(store: Any) -> None:
    _old_proposals(store, 3)
    path = default_tier_movement_proposals_ledger_path(store)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"kind": "approve", "id": "old-0"}) + "\n")

    assert withdraw_unanswerable_tier_movement_proposals(store=store) == 2
    assert b'"id": "old-0", "kind": "withdraw"' not in _ledger_bytes(store)


def test_a_dry_librarian_run_neither_withdraws_nor_reports(tmp_path: Path, store: Any) -> None:
    ctx = _make_ctx(tmp_path, config=_master_config(enabled=True), dry_run=True)
    path = ctx.wiki_root / "_tier_movement_proposals.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"kind": "proposal", "id": "old-1", "claim_id": "c"}) + "\n",
        encoding="utf-8",
    )
    before = path.read_bytes()

    _run_tier_movement_proposals_phase(ctx)

    assert path.read_bytes() == before
    assert not (ctx.wiki_root / "_tier_movement_report.json").exists()


def test_a_surface_keeps_its_own_ledger_and_report(tmp_path: Path) -> None:
    other = tmp_path / "surface"
    other.mkdir()
    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "notes": {"backing_store": "markdown", "surface_root": str(other)}
            },
        },
        **CONFIG,
    }
    (tmp_path / "knowledge" / "wiki").mkdir(parents=True)
    with storage.acting_as(storage.Caller.system("cli")):
        facade = storage.facade_for(tmp_path / "knowledge", config)
        (other / "_tier_movement_proposals.jsonl").write_text(
            json.dumps({"kind": "proposal", "id": "old-1", "claim_id": "c"}) + "\n",
            encoding="utf-8",
        )

        run_tier_movement_proposal_drafting(
            store=facade,
            location="notes",
            config=config,
            usages={"claim-1": _usage("claim-1", 10)},
        )
        count = withdraw_unanswerable_tier_movement_proposals(store=facade, location="notes")

    assert count == 1
    assert (other / "_tier_movement_report.json").exists()
    assert not (tmp_path / "knowledge" / "wiki" / "_tier_movement_report.json").exists()


def test_every_surface_counts_the_same_open_held_and_not_offered_items(
    kb: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _held_approve(kb, capsys)
    pending = kb / "wiki" / "_pending_questions.md"
    pending.write_text(
        pending.read_text(encoding="utf-8")
        + "\n---\n\n"
        + '## [2026-07-01] Entity: "Acme Corp" (from sessions/x.md)\n'
        "- [ ] Is Acme still Series A?\n"
        "**Conflict type**: principled\n"
        "**Description**: two conflicting statements\n",
        encoding="utf-8",
    )
    hexes = ["0a1b2c3d4e5f6071", "9f8e7d6c5b4a3021"]
    for name in hexes:
        (kb / "wiki" / f"{name}.md").write_text(
            f"---\nname: {name}\ntype: concept\n---\n", encoding="utf-8"
        )
    merges = kb / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="acme",
            sources=[str(kb / "wiki" / f"{name}.md") for name in hexes],
            rationale="r",
            draft_merged_body="d",
            confidence=0.9,
            created_at="2026-01-01",
        ),
        encoding="utf-8",
    )
    sent: list[dict] = []
    store = storage.facade_for(kb)

    def run_command(_argv: list[str], payload: dict) -> bool:
        sent.append(payload)
        return True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_notify, "run_command", run_command)
        result = decision_notify.maybe_notify(
            store,
            settings=decision_notify.NotifySettings(
                attention="push", commands=[["/bin/true"]], min_interval_minutes=0
            ),
        )
    assert result.status == "sent"
    (payload,) = sent
    digest = queue_digest(store)
    main(["decisions", "count", "--json", "--path", str(kb)])
    counted = json.loads(capsys.readouterr().out)
    main(["decisions", "next", "--json", "--path", str(kb)])
    following = json.loads(capsys.readouterr().out)

    open_items, held, left_out = 2, 1, 1
    assert [digest["pending_total"], payload["pending_total"], counted["count"]] == [
        open_items
    ] * 3
    assert [
        digest["held_total"],
        payload["held_total"],
        counted["held"],
        following["held"],
    ] == [held] * 4
    assert [
        digest["not_offered_total"],
        payload["not_offered_total"],
        counted["not_offered"],
    ] == [left_out] * 3
    assert digest["headline"] == payload["headline"]
    assert "1 held answer needs a correction" in digest["headline"]
    assert "1 not offered" in digest["headline"]
