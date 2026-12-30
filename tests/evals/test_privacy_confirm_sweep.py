# SPDX-License-Identifier: Apache-2.0
"""Runs the sweep of :mod:`tests.evals.privacy_confirm`. Paid, by the operator only."""

from __future__ import annotations

from typing import Any

import pytest

from athenaeum.tiers import DEFAULT_WRITE_MODEL
from tests.evals import privacy_confirm as sweep
from tests.evals.harness import build_live_client, live_ready

pytestmark = pytest.mark.calibration


def test_the_second_privacy_call(calibration_session: Any) -> None:
    ready, why = live_ready()
    if not ready:
        pytest.skip(why)
    client, pages = build_live_client(), sweep.load_pages()
    results: list[sweep.Result] = []

    def run(variant: sweep.Variant) -> sweep.Result:
        result = sweep.ask(variant, pages, client)
        results.append(result)
        print("\n".join(["", *result.wrong, "", sweep.HEAD, result.row()]), flush=True)
        used = sum(r.usage.input_tokens + r.usage.output_tokens for r in results)
        assert used <= sweep.TOKEN_CEILING, used
        calibration_session.input_tokens += result.usage.input_tokens
        calibration_session.output_tokens += result.usage.output_tokens
        for label, asked in result.asked.items():
            calibration_session.record_case(
                "privacy_confirm",
                f"{variant.name}: {label}",
                expected="kept" if label == sweep.CLEAR else "not kept",
                observed=f"{result.kept[label]} of {asked} kept",
                passed=True,  # a measurement: the table says which variant is good enough
            )
        return result

    run(sweep.variant_a())
    b, c = run(sweep.variant_b()), run(sweep.variant_c())
    run(sweep.variant_a("D (A with the stronger model)", DEFAULT_WRITE_MODEL))
    run(sweep.variant_e(b, c))
    winner = sweep.choose(results)
    print("\n".join(["", sweep.HEAD, *(r.row() for r in results)]))
    print(f"winner: {winner.variant.name if winner else 'none is good enough'}")
