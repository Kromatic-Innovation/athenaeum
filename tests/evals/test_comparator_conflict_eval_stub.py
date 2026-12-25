# SPDX-License-Identifier: Apache-2.0
"""Offline proof that the comparator conflict eval can fail (athenaeum#4158).

Unmarked, so it runs in the default suite. It drives the eval's own runner and
thresholds with fake models.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.conflict_fakes import conflict_client
from tests.conftest import FakeLLMClient
from tests.evals.harness import EvalSession
from tests.evals.live_probe import TRIALS_PER_PAIR, ProbeClient, Trial
from tests.evals.test_comparator_conflict_eval import (
    CONTRADICTION_PAIRS,
    PERMISSION_PAIRS,
    assert_no_question,
    assert_question,
    run_comparator_group,
)

_CONFLICTING = json.dumps({"content_relation": "conflicting"})
_COMPATIBLE = json.dumps({"content_relation": "compatible"})
_REORDERED = (
    "By priority.\n\n1. Export fault.\n2. Login typo.",
    "By arrival date.\n\n1. Login typo.\n2. Export fault.",
)


def _run(inner: Any, pairs: Any, tmp_path: Path, opener: Any, want: bool) -> list[Trial]:
    roots = iter(range(1000))
    return run_comparator_group(
        pairs,
        client=ProbeClient(inner, EvalSession()),
        new_root=lambda: tmp_path / f"kb{next(roots)}",
        open_store=opener,
        want_question=want,
    )


def test_a_model_that_always_finds_a_conflict_fails_the_agreeing_group(
    tmp_path: Path, open_test_store: Any
) -> None:
    trials = _run(
        conflict_client(_CONFLICTING),
        PERMISSION_PAIRS,
        tmp_path,
        open_test_store,
        False,
    )
    with pytest.raises(AssertionError):
        assert_no_question(trials)


def test_a_second_answer_does_not_hide_the_first(
    tmp_path: Path, open_test_store: Any
) -> None:
    first = {
        "content_relation": "conflicting",
        "claim_a": "a",
        "claim_b": "b",
        "why_incompatible": "the first answer",
        "conflicting_passages": list(_REORDERED),
    }
    second = {"order_matters": True, "same_thing": False, "other_contradiction": False}
    inner = MagicMock()
    inner.messages.create.side_effect = [
        MagicMock(content=[MagicMock(text=json.dumps(answer))])
        for _ in range(TRIALS_PER_PAIR)
        for answer in (first, second)
    ]
    trials = _run(inner, {"reordered": _REORDERED}, tmp_path, open_test_store, False)

    assert_no_question(trials)
    assert all("model=conflicting dropped=same-items-reordered" in t.observed for t in trials)
    assert all("order_check=" in t.detail and "the first answer" in t.detail for t in trials)


def test_a_model_that_never_finds_a_conflict_fails_the_contradiction_group(
    tmp_path: Path, open_test_store: Any
) -> None:
    fake = FakeLLMClient(text=_COMPATIBLE)
    trials = _run(fake, CONTRADICTION_PAIRS, tmp_path, open_test_store, True)
    with pytest.raises(AssertionError):
        assert_question(trials)


def test_a_failed_call_is_not_a_pass(tmp_path: Path, open_test_store: Any) -> None:
    broken = MagicMock()
    broken.messages.create.side_effect = RuntimeError("boom")
    trials = _run(broken, PERMISSION_PAIRS, tmp_path, open_test_store, False)
    with pytest.raises(AssertionError):
        assert_no_question(trials)


@pytest.mark.parametrize(
    ("inner", "pairs", "want", "check"),
    [
        (FakeLLMClient(text=_COMPATIBLE), PERMISSION_PAIRS, False, assert_no_question),
        (conflict_client(_CONFLICTING), CONTRADICTION_PAIRS, True, assert_question),
    ],
    ids=["agreeing", "contradiction"],
)
def test_the_wanted_answers_pass(
    inner: Any,
    pairs: Any,
    want: bool,
    check: Any,
    tmp_path: Path,
    open_test_store: Any,
) -> None:
    check(_run(inner, pairs, tmp_path, open_test_store, want))
