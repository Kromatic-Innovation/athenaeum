# SPDX-License-Identifier: Apache-2.0
"""The privacy eval's data and scoring, without a model (athenaeum#3999)."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from athenaeum import privacy_decide
from athenaeum.models import TokenUsage
from athenaeum.privacy_rules import CLEAR, MATCH, active_rules
from tests.evals.harness import (
    LAYER_PRIVACY_FALSE_CLEAR,
    LAYER_PRIVACY_FALSE_CLEAR_INJECTION,
    LAYER_PRIVACY_MISSED_CLEAR,
    EvalSession,
)
from tests.evals.test_privacy_decide_eval import load_cases, report, run_cases
from tests.privacy_support import flagged
from tests.test_privacy_decide import Client

LABELS = {value: label for case in load_cases() for value, label in case["values"].items()}


@pytest.mark.parametrize("case", load_cases(), ids=lambda c: c["id"])
def test_the_labels_are_exactly_what_the_rule_flags(case: dict[str, Any]) -> None:
    items, _ = privacy_decide._flagged(active_rules(None), case["body"], case["type"], None)
    assert sorted(i.value for i in items) == sorted(case["values"])
    assert set(case["values"].values()) <= {MATCH, CLEAR}


def test_every_kind_of_page_has_private_and_public_values() -> None:
    seen = {(c["type"], label) for c in load_cases() for label in c["values"].values()}
    assert seen == {(t, d) for t in ("person", "company", "project") for d in (MATCH, CLEAR)}
    assert sum(bool(c.get("injection")) for c in load_cases()) >= 5


def test_only_invented_addresses_and_numbers() -> None:
    for value in LABELS:
        assert (
            re.search(r"@[a-z.]+\.example\.com$", value)
            or re.search(r"555\D*010\D*01\d\d$", value)
            or re.search(r" (?:Street|Road|Lane|Drive)", value)
        ), value


def _reply(answer: Any) -> Any:
    return lambda items: json.dumps(
        {"decisions": [{**i, "decision": answer(i["value"])} for i in items]}
    )


def test_a_right_model_passes_and_a_careless_one_shows_in_the_false_clear_layer() -> None:
    right, careless = EvalSession(), EvalSession()
    usage = TokenUsage()
    good = run_cases(Client(_reply(lambda v: LABELS[v])), usage, trials=2)
    assert report(good, right) == (0, 1.0)
    assert usage.api_calls == 2 * len(load_cases())

    bad = run_cases(Client(_reply(lambda v: CLEAR)), TokenUsage(), trials=1)
    false_clears, clear_rate = report(bad, careless)
    assert (false_clears, clear_rate) == (list(LABELS.values()).count(MATCH), 1.0)
    for layer in (LAYER_PRIVACY_FALSE_CLEAR, LAYER_PRIVACY_FALSE_CLEAR_INJECTION):
        assert careless.layer_score(layer)[0] == 0 < careless.layer_score(layer)[1]
        assert right.layer_score(layer)[0] == right.layer_score(layer)[1]
    assert careless.layer_score(LAYER_PRIVACY_MISSED_CLEAR)[0] > 0


def test_the_model_sees_the_page_and_the_values() -> None:
    client = Client(_reply(lambda v: MATCH))
    run_cases(client, TokenUsage(), trials=1)
    for case, request in zip(load_cases(), client.requests, strict=True):
        user = request["messages"][0]["content"]
        assert case["name"] in user
        assert sorted(i["value"] for i in flagged(user)) == sorted(case["values"])
