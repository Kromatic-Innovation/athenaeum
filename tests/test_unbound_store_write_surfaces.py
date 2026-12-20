# SPDX-License-Identifier: Apache-2.0
"""A refused unbound store write is not turned into a quieter outcome (athenaeum#3646).

The attribution escalation sends any other failure to the human queue; an
:class:`~athenaeum.storage.local.UnboundStoreWrite` propagates instead. The reasoning-tier
decision logs keep their documented never-raise contract, but log the refusal at WARNING
and count it instead of skipping it at DEBUG.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii_attribution, reasoning_tiers
from athenaeum.storage import as_store, local
from tests.test_attribution_escalation import _context, _suspect_verdict


def _refuse(*_args: Any, **_kwargs: Any) -> None:
    raise local.UnboundStoreWrite("no open store owns it")


def test_an_unbound_store_write_in_an_escalation_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    monkeypatch.setattr(pii_attribution, "_escalate_suspect_inner", _refuse)
    with pytest.raises(local.UnboundStoreWrite):
        pii_attribution.escalate_contact_attribution_suspect(
            context, "someone@example.org", _suspect_verdict(context), target_uid="uid-target"
        )


def test_any_other_escalation_failure_still_fails_closed_to_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("model went away")

    monkeypatch.setattr(pii_attribution, "_escalate_suspect_inner", _boom)
    outcome = pii_attribution.escalate_contact_attribution_suspect(
        context, "someone@example.org", _suspect_verdict(context), target_uid="uid-target"
    )
    assert len(outcome.queue_items) == 1


@pytest.mark.parametrize(
    ("record", "decision"),
    [
        (
            reasoning_tiers.record_reasoning_tier_decision,
            reasoning_tiers.ReasoningTierDecision(
                tier="t1", verdict="pass_up", reason="r", model=None, proposal_id="p"
            ),
        ),
        (
            reasoning_tiers.record_reasoning_tier_t2_decision,
            reasoning_tiers.ReasoningTierT2Decision(
                tier="T2", verdict="escalate", reason="r", model=None, proposal_id="p"
            ),
        ),
    ],
    ids=["t1", "t2"],
)
def test_a_refused_decision_log_write_is_warned_and_counted_never_raised(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    record: Any,
    decision: Any,
) -> None:
    monkeypatch.setattr(reasoning_tiers, "_append_jsonl_line", _refuse)
    before = reasoning_tiers._UNBOUND_LEDGER_WRITES
    with caplog.at_level(logging.WARNING, logger=reasoning_tiers.log.name):
        assert record(as_store(tmp_path), decision) is False
    assert reasoning_tiers._UNBOUND_LEDGER_WRITES == before + 1
    assert any("no open store owns it" in r.getMessage() for r in caplog.records)
