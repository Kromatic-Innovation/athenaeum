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

from athenaeum.comparator import _ORDER_CHECK_SYSTEM, page_from_path, record_comparison
from athenaeum.storage import RunLock
from athenaeum.verdict_effects import apply_verdict_effect
from athenaeum.verdicts import lookup_pair
from tests.conflict_fakes import conflict_client
from tests.conftest import FakeLLMClient
from tests.evals.harness import EvalSession
from tests.evals.live_probe import TRIALS_PER_PAIR, ProbeClient, Trial
from tests.evals.test_comparator_conflict_eval import (
    CONTRADICTION_PAIRS,
    PERMISSION_PAIRS,
    REORDERED_PAIRS,
    assert_contradictions,
    assert_no_question,
    assert_question,
    run_comparator_group,
    run_supplied_group,
    write_pair,
)

_CONFLICTING = json.dumps({"content_relation": "conflicting"})
_COMPATIBLE = json.dumps({"content_relation": "compatible"})
_REORDERED = (
    "By priority.\n\n1. Export fault.\n2. Login typo.",
    "By arrival date.\n\n1. Login typo.\n2. Export fault.",
)


def _finds_conflicts(order_check: str) -> MagicMock:
    """Always ``conflicting``; answers the order check with *order_check*."""
    first = conflict_client(_CONFLICTING)

    def _create(**kwargs: Any) -> Any:
        if kwargs["system"][0]["text"] == _ORDER_CHECK_SYSTEM:
            return MagicMock(content=[MagicMock(text=order_check)])
        return first.messages.create(**kwargs)

    client = MagicMock()
    client.messages.create.side_effect = _create
    return client


_CONFLICTS = json.dumps({"order_matters": True, "same_thing": True, "other_contradiction": True})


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


def test_a_second_answer_does_not_hide_the_first(tmp_path: Path, open_test_store: Any) -> None:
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
        (_finds_conflicts(_CONFLICTS), CONTRADICTION_PAIRS, True, assert_question),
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


@pytest.mark.parametrize(
    ("inner", "pairs"),
    [
        # Queued, but the second answer could not be read.
        (_finds_conflicts("{}"), {"x": CONTRADICTION_PAIRS["same-procedure-reworded"]}),
        # Queued, but a pair meant to reach the second question never did.
        (
            _finds_conflicts(_CONFLICTS),
            {"same-procedure-reworded": CONTRADICTION_PAIRS["timeout-value"]},
        ),
    ],
    ids=["unparsed", "never-asked"],
)
def test_a_trial_without_a_readable_order_check_fails(
    inner: Any, pairs: Any, tmp_path: Path, open_test_store: Any
) -> None:
    trials = _run(inner, pairs, tmp_path, open_test_store, True)
    with pytest.raises(AssertionError):
        assert_question(trials)


@pytest.mark.parametrize(
    ("order_check", "passes"),
    [(_CONFLICTS, True), ("{}", False), ("not json", False)],
    ids=["read", "empty", "not-json"],
)
def test_the_supplied_first_answer_reaches_the_order_check(
    order_check: str, passes: bool, tmp_path: Path, open_test_store: Any
) -> None:
    roots = iter(range(1000))
    trials = run_supplied_group(
        client=ProbeClient(_finds_conflicts(order_check), EvalSession()),
        new_root=lambda: tmp_path / f"kb{next(roots)}",
        open_store=open_test_store,
    )

    assert all(t.passed is passes for t in trials)
    assert all("order_check=" in t.detail for t in trials)


_CHECKED = "check-order-and-event-order"
_BOTH_TRUE = {"content_relation": "conflicting", "both_can_be_true": True}
_REORDERED_SAID = {"order_matters": True, "same_thing": False, "other_contradiction": False}


def _shown(pair: tuple[str, str]) -> dict[str, Any]:
    return {
        "content_relation": "conflicting",
        "claim_a": "a",
        "claim_b": "b",
        "why_incompatible": "c",
        "conflicting_passages": [body.split("\n\n", 1)[1] for body in pair],
    }


def _scripted(*answers: dict[str, Any]) -> MagicMock:
    client = MagicMock()
    client.messages.create.side_effect = [
        MagicMock(content=[MagicMock(text=json.dumps(answer))]) for answer in answers
    ]
    return client


def _agreeing(tmp_path: Path, opener: Any, *answers: dict[str, Any]) -> list[Trial]:
    pair = {_CHECKED: REORDERED_PAIRS[_CHECKED]}
    return _run(_scripted(*answers), pair, tmp_path, opener, False)


def test_a_trial_dropped_before_the_second_question_passes(
    tmp_path: Path, open_test_store: Any
) -> None:
    shown = _shown(REORDERED_PAIRS[_CHECKED])
    asked = (shown, _REORDERED_SAID)
    trials = _agreeing(tmp_path, open_test_store, *asked * 4, _BOTH_TRUE)

    assert_no_question(trials)
    assert "dropped=both-can-be-true" in trials[-1].observed


@pytest.mark.parametrize(
    "last",
    [
        # Folded, not kept apart.
        [{"content_relation": "equivalent"}],
        # A conflict that was not shown: tried again, and may then be queued.
        [{"content_relation": "conflicting", "claim_a": "a"}],
        # The second question keeps the conflict: queued.
        [_shown(REORDERED_PAIRS[_CHECKED]), json.loads(_CONFLICTS)],
    ],
    ids=["equivalent", "unshown", "queued"],
)
def test_one_wrong_outcome_still_fails_the_agreeing_group(
    last: list[dict[str, Any]], tmp_path: Path, open_test_store: Any
) -> None:
    asked = (_shown(REORDERED_PAIRS[_CHECKED]), _REORDERED_SAID)
    trials = _agreeing(tmp_path, open_test_store, *asked * 4, *last)

    with pytest.raises(AssertionError, match="1/5 trials"):
        assert_no_question(trials)


def test_a_pair_that_never_reaches_the_second_question_fails(
    tmp_path: Path, open_test_store: Any
) -> None:
    trials = _agreeing(tmp_path, open_test_store, *[_BOTH_TRUE] * TRIALS_PER_PAIR)

    with pytest.raises(AssertionError, match="no trial reached"):
        assert_no_question(trials)


def test_both_ways_of_dropping_leave_the_store_alike(
    tmp_path: Path, open_test_store: Any
) -> None:
    """athenaeum#4525: the queue, the ledger and the next pass; only the reason differs."""
    pair = REORDERED_PAIRS[_CHECKED]
    ways = {
        "both": [_BOTH_TRUE],
        "reordered": [_shown(pair), _REORDERED_SAID],
    }
    left: dict[str, Any] = {}
    for name, answers in ways.items():
        root = tmp_path / name
        path_a, path_b = write_pair(root, pair)
        page_a, page_b = page_from_path(path_a), page_from_path(path_b)
        store = open_test_store(root)
        client = _scripted(*answers)
        with RunLock(root) as lock:
            first = record_comparison(store, page_a, page_b, client=client, config={}, lock=lock)
            effect = apply_verdict_effect(
                page_a, page_b, first["outcome"], store=store, path_a=path_a, path_b=path_b
            )
            again = record_comparison(store, page_a, page_b, client=None, config={}, lock=lock)
        row = lookup_pair(store, first["pair"]).to_dict()
        left[name] = {
            "separator": row.pop("separator"),
            "row": {key: value for key, value in row.items() if key != "at"},
            "effect": effect.action,
            "next": (again["skipped"], again["verdict"]),
            "queue": (root / "wiki" / "_pending_questions.md").exists(),
            "pages": [path.read_text(encoding="utf-8") for path in (path_a, path_b)],
        }

    reasons = {name: found.pop("separator") for name, found in left.items()}
    assert left["both"] == left["reordered"]
    assert left["both"]["next"] == ("fresh", "distinct") and not left["both"]["queue"]
    assert reasons == {
        "both": ["content:coexist", "content:both-can-be-true"],
        "reordered": ["content:coexist", "content:same-items-reordered"],
    }


def _judged(*missed: int, count: int = 195) -> list[Trial]:
    """*count* trials, 15 to a pair, those numbered in *missed* failed."""
    return [Trial(f"p{n // 15}", n not in missed, "o", "") for n in range(count)]


@pytest.mark.parametrize("missed", [(), (0,), (0, 15)], ids=["none", "one", "two-pairs"])
def test_the_contradiction_group_allows_two_misses_on_two_pairs(missed: tuple[int, ...]) -> None:
    assert_contradictions(_judged(*missed))


@pytest.mark.parametrize(
    "trials",
    [
        _judged(0, 1),
        _judged(0, 15, 30),
        _judged(count=194),
        _judged(count=180),
        _judged(count=210),
    ],
    ids=["twice-on-one-pair", "three", "one-short", "a-pair-short", "a-pair-over"],
)
def test_the_contradiction_group_fails(trials: list[Trial]) -> None:
    with pytest.raises(AssertionError):
        assert_contradictions(trials)
