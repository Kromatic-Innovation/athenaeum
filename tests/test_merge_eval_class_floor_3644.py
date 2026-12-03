# SPDX-License-Identifier: Apache-2.0
"""Offline proof that the merge eval's per-class floor discriminates (athenaeum#3644)."""

from __future__ import annotations

from tests.evals.harness import LAYER_MERGE, CaseResult
from tests.evals.test_merge_eval import (
    MERGE_CLASS_FLOORS,
    _load_cases,
    merge_class_floor_failures,
)


def _results(failing: set[str]) -> list[CaseResult]:
    return [CaseResult(LAYER_MERGE, c["id"], "", "", c["id"] not in failing) for c in _load_cases()]


def test_all_pass_has_no_class_failures() -> None:
    assert merge_class_floor_failures(_load_cases(), _results(set())) == []


def test_one_tangential_miss_fails_even_when_the_aggregate_would_pass() -> None:
    cases = _load_cases()
    tangential = [c["id"] for c in cases if c.get("outcome_class") == "tangential_record"]
    assert len(tangential) == MERGE_CLASS_FLOORS["tangential_record"] == 2
    results = _results({tangential[0]})
    passed = sum(r.passed for r in results)
    assert passed >= 7  # the aggregate floor (MERGE_FLOOR) still passes
    assert merge_class_floor_failures(cases, results)


def test_missing_class_results_fail_the_floor() -> None:
    assert merge_class_floor_failures(_load_cases(), [])
