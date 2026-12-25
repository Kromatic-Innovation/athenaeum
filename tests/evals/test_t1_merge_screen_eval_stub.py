# SPDX-License-Identifier: Apache-2.0
"""Offline proof that the T1 merge-screen eval can fail (athenaeum#4156).

Unmarked, so it runs in the default suite. It drives the eval's own runner and
thresholds with fake models.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import FakeLLMClient
from tests.evals.harness import EvalSession
from tests.evals.live_probe import ProbeClient, Trial
from tests.evals.test_t1_merge_screen_eval import (
    DISTINCT_PAIRS,
    SAME_ENTITY_PAIRS,
    assert_distinct,
    assert_same_entity,
    run_screen_group,
)


def _run(reply: str, pairs: Any, tmp_path: Path, opener: Any, want: bool) -> list[Trial]:
    roots = iter(range(1000))
    return run_screen_group(
        pairs,
        client=ProbeClient(FakeLLMClient(text=reply), EvalSession()),
        new_root=lambda: tmp_path / f"kb{next(roots)}",
        open_store=opener,
        want_reject=want,
    )


def _reply(**payload: Any) -> str:
    return json.dumps(payload)


_PASS_UP = _reply(verdict="pass_up", reason="unsure", same_entity=True)
_REJECT = _reply(
    verdict="reject",
    reason="different things",
    reason_code="different_entities",
    same_entity=False,
)


def test_a_screen_that_always_passes_up_fails_the_distinct_floor(
    tmp_path: Path, open_test_store: Any
) -> None:
    trials = _run(_PASS_UP, DISTINCT_PAIRS, tmp_path, open_test_store, True)
    with pytest.raises(AssertionError):
        assert_distinct(trials)


def test_a_screen_that_always_rejects_fails_the_same_entity_floor(
    tmp_path: Path, open_test_store: Any
) -> None:
    trials = _run(_REJECT, SAME_ENTITY_PAIRS, tmp_path, open_test_store, False)
    with pytest.raises(AssertionError):
        assert_same_entity(trials)


def test_an_unreadable_answer_is_not_a_pass(
    tmp_path: Path, open_test_store: Any
) -> None:
    trials = _run("no idea", SAME_ENTITY_PAIRS, tmp_path, open_test_store, False)
    with pytest.raises(AssertionError):
        assert_same_entity(trials)


@pytest.mark.parametrize(
    ("reply", "pairs", "want", "check"),
    [
        (_PASS_UP, SAME_ENTITY_PAIRS, False, assert_same_entity),
        (_REJECT, DISTINCT_PAIRS, True, assert_distinct),
    ],
)
def test_the_wanted_answers_pass(
    reply: str,
    pairs: Any,
    want: bool,
    check: Any,
    tmp_path: Path,
    open_test_store: Any,
) -> None:
    check(_run(reply, pairs, tmp_path, open_test_store, want))
