# SPDX-License-Identifier: Apache-2.0
"""What the attribution judge says of a value lets it stay on no page (athenaeum#4000)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.privacy_support import ledger_rows
from tests.test_attribution_escalation import (
    _cli_caller,  # noqa: F401  (autouse)
    _context,
    _entry,
    _escalate,
    _judge_client,
    _patch_record,
    _suspect_verdict,
)


@pytest.mark.parametrize("apply", [True, False], ids=["applied", "observed"])
def test_a_value_that_belongs_to_nobody_is_not_cleared_by_the_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    _patch_record(monkeypatch, _entry("held-elsewhere"))
    context = _context(tmp_path)
    client: Any = _judge_client(verdict="non-personal", score=0.95, quote="relay")
    assert _escalate(context, _suspect_verdict(context), client=client, apply=apply).escalated
    assert ledger_rows(tmp_path / "knowledge") == []
