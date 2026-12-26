# SPDX-License-Identifier: Apache-2.0
"""Shared wiring for the repeated-trial screen evals (athenaeum#4156, athenaeum#4158).

One wrapper that keeps the model's raw answer and counts its tokens, and one
report. The tokens go to a session of their own: these evals repeat every pair,
and must not eat into ``EVAL_TOKEN_CEILING``.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from typing import Any

from athenaeum.provider import response_text
from tests.evals.harness import EvalSession

#: Every pair is asked this many times, each time against a fresh store.
TRIALS_PER_PAIR = 5

#: Ceiling for one module's own session.
PROBE_TOKEN_CEILING = 200_000
#: The comparator module's own: its contradiction group alone runs 195 trials.
#: ``test_eval_token_budgets.py`` holds each module's expected use under these.
COMPARATOR_TOKEN_CEILING = 400_000

#: Haiku list price, USD per million tokens (``athenaeum.models`` price table).
_USD_PER_MTOK = (1.0, 5.0)


class ProbeClient:
    """``client.messages.create`` that records each raw answer."""

    def __init__(self, inner: Any, session: EvalSession) -> None:
        self._inner = inner
        self._session = session
        self.answers: list[str] = []
        self.messages = self

    def create(self, **params: Any) -> Any:
        response = self._inner.messages.create(**params)
        self._session.observe_response(str(params.get("model", "")), response)
        self.answers.append(response_text(response))
        return response


@dataclass
class Trial:
    pair_id: str
    passed: bool
    observed: str
    detail: str = field(default="")


def by_pair(trials: list[Trial]) -> dict[str, tuple[int, int]]:
    scores: dict[str, tuple[int, int]] = {}
    for trial in trials:
        passed, total = scores.get(trial.pair_id, (0, 0))
        scores[trial.pair_id] = (passed + trial.passed, total + 1)
    return scores


def report(
    title: str,
    trials: list[Trial],
    *,
    layer: str,
    eval_session: Any,
    probe_session: EvalSession,
    ceiling: int = PROBE_TOKEN_CEILING,
) -> None:
    """Record every trial and print the counts into the CI log.

    A warning is the one output pytest shows for a test that passes.
    """
    for number, trial in enumerate(trials):
        eval_session.record_case(
            layer,
            f"{title}:{trial.pair_id}:{number}",
            expected=title,
            observed=trial.observed,
            passed=trial.passed,
            detail=trial.detail,
        )
    lines = [f"[{title}] {sum(t.passed for t in trials)}/{len(trials)} trials passed"]
    for pair_id, (passed, total) in by_pair(trials).items():
        seen: dict[str, int] = {}
        for trial in trials:
            if trial.pair_id == pair_id:
                seen[trial.observed] = seen.get(trial.observed, 0) + 1
        lines.append(f"  {pair_id}: {passed}/{total} {seen}")
        for trial in trials:
            if trial.pair_id == pair_id and trial.detail:
                lines.append(f"    e.g. {trial.detail[:240]}")
                break
    for trial in trials:
        if not trial.passed:
            lines.append(f"  FAILED {trial.pair_id}: {trial.observed} :: {trial.detail[:400]}")
    used_in, used_out = probe_session.input_tokens, probe_session.output_tokens
    cost = (used_in * _USD_PER_MTOK[0] + used_out * _USD_PER_MTOK[1]) / 1e6
    lines.append(f"  module tokens so far: {used_in} in, {used_out} out, ~USD {cost:.3f}")
    warnings.warn("\n" + "\n".join(lines), stacklevel=2)
    assert used_in + used_out <= ceiling, f"probe token ceiling exceeded ({ceiling})"
