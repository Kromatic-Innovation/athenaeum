# SPDX-License-Identifier: Apache-2.0
"""The attribution escalation as the default rule's match or clear (athenaeum#3999)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii_attribution
from athenaeum.pii_attribution import JUDGEMENT_VERDICTS, AttributionJudgement, outcome_of
from athenaeum.privacy_rules import CLEAR, MATCH, UNSURE
from tests.privacy_support import ledger_rows
from tests.test_attribution_escalation import (
    _TARGET_UID,
    _VALUE,
    _cli_caller,  # noqa: F401  (autouse)
    _context,
    _entry,
    _escalate,
    _judge_client,
    _patch_record,
    _suspect_verdict,
)

_WORDS = {"non-personal": CLEAR, "unclear": UNSURE}


@pytest.mark.parametrize("verdict", JUDGEMENT_VERDICTS)
def test_every_verdict_has_one_decision(verdict: str) -> None:
    judgement = AttributionJudgement(verdict=verdict, score=1.0)
    assert outcome_of(judgement, settled=True) == _WORDS.get(verdict, MATCH)
    assert outcome_of(judgement, settled=False) == UNSURE


@pytest.mark.parametrize(
    ("score", "apply", "decision", "rows"),
    [(0.95, True, CLEAR, 1), (0.95, False, CLEAR, 0), (0.6, True, UNSURE, 0)],
    ids=["applied", "observed", "below-threshold"],
)
def test_an_applied_non_personal_answer_records_a_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    score: float,
    apply: bool,
    decision: str,
    rows: int,
) -> None:
    _patch_record(monkeypatch, _entry("held-elsewhere"))
    context = _context(tmp_path)
    client: Any = _judge_client(verdict="non-personal", score=score, quote="relay")
    for _ in range(2):
        out = _escalate(context, _suspect_verdict(context), client=client, apply=apply)
        assert out.decision == decision
    written = ledger_rows(tmp_path / "knowledge")
    assert len(written) == rows
    for row in written:
        assert (row["page"], row["by"], row["outcome"]) == (_TARGET_UID, "librarian", "clear")
        assert row["key"] == pii_attribution.value_key_for(context, _VALUE)


def test_a_redefined_rule_is_not_cleared_by_a_judge_that_never_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_record(monkeypatch, _entry("held-elsewhere"))
    context = _context(tmp_path)
    rule = {
        "name": "contact-details",
        "description": "Any address, an organisation's too.",
        "detectors": ["email", "phone", "street-address"],
        "to": {"field": "contact_details"},
    }
    context.config = {**(context.config or {}), "privacy": {"rules": [rule]}}
    client: Any = _judge_client(verdict="non-personal", score=0.95, quote="relay")
    out = _escalate(context, _suspect_verdict(context), client=client, apply=True)
    assert out.decision == CLEAR
    assert ledger_rows(tmp_path / "knowledge") == []
