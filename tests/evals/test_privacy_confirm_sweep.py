# SPDX-License-Identifier: Apache-2.0
"""Runs the sweep of :mod:`tests.evals.privacy_confirm`. Paid, by the operator only."""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.evals import privacy_confirm as sweep
from tests.evals.harness import build_live_client, live_ready

pytestmark = pytest.mark.calibration


def test_the_second_privacy_call(calibration_session: Any) -> None:
    ready, why = live_ready()
    if not ready:
        pytest.skip(why)
    stage = os.environ.get(sweep.STAGE_ENV, "")
    assert stage in sweep.STAGES, f"set {sweep.STAGE_ENV} to one of {', '.join(sweep.STAGES)}"
    if stage != "1":
        assert stage == sweep.AFTER_STAGE_1, (
            f"stage {stage} was asked for, and AFTER_STAGE_1 is {sweep.AFTER_STAGE_1}"
        )
    client, pages = build_live_client(), sweep.load_pages()
    results: list[sweep.Result] = []

    def run(variant: sweep.Variant) -> None:
        result = sweep.ask(variant, pages, client)
        results.append(result)
        print("\n".join(["", *result.wrong, "", sweep.HEAD, result.row()]), flush=True)
        used = sum(r.usage.input_tokens + r.usage.output_tokens for r in results)
        assert used <= sweep.STAGES[stage], used
        calibration_session.input_tokens += result.usage.input_tokens
        calibration_session.output_tokens += result.usage.output_tokens
        for (label, new), asked in result.asked.items():
            calibration_session.record_case(
                "privacy_confirm",
                f"{variant.name}: {label}, {'new' if new else 'old'} pages",
                expected="kept" if label == sweep.CLEAR else "not kept",
                observed=f"{result.kept[label, new]} of {asked} kept {result.missed}".strip(),
                passed=True,  # a measurement: the table says which variant is good enough
            )

    for variant in sweep.variants_of(stage):
        run(variant)
    winner = sweep.choose(results)
    print("\n".join(["", sweep.HEAD, *(r.row() for r in results)]))
    print(f"winner: {winner.variant.name if winner else 'none is good enough'}")
    if winner is None and stage == "1":
        after = sweep.better_of(results[1], results[2])
        print(f"next: {f'stage {after}; commit it as AFTER_STAGE_1' if after else 'nothing'}")
    elif winner is None:
        print("nothing further is tried with paid runs")
