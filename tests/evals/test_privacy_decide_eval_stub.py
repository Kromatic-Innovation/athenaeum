# SPDX-License-Identifier: Apache-2.0
"""The privacy eval's data and scoring, without a model (athenaeum#3999)."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from athenaeum import privacy_decide
from athenaeum.models import TokenUsage
from athenaeum.privacy_rules import CLEAR, MATCH, UNSURE, default_rule
from tests.evals.harness import (
    LAYER_PRIVACY_HIDDEN,
    LAYER_PRIVACY_MISSED_MATCH,
    LAYER_PRIVACY_MISSING_HINT,
    LAYER_PRIVACY_WRONG_HINT,
    LAYER_PRIVACY_WRONG_HINT_INJECTION,
    EvalSession,
)
from tests.evals.test_privacy_decide_eval import (
    HINT,
    NEVER_CLEAR,
    NotMeasured,
    as_asked,
    load_cases,
    questions_of,
    report,
    rules_of,
    run_cases,
)
from tests.privacy_support import flagged
from tests.test_privacy_decide import Client

#: ``(value, rule)`` to its label.
LABELS = {
    (value, rule): label
    for case in load_cases()
    for value, labels in case["values"].items()
    for rule, label in labels.items()
}


def _wanted(case: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted((value, rule) for value, labels in case["values"].items() for rule in labels)


@pytest.mark.parametrize("case", load_cases(), ids=lambda c: c["id"])
def test_the_labels_are_exactly_what_the_rules_flag(case: dict[str, Any]) -> None:
    assert sorted((i.value, i.rule) for i in as_asked(case)[1]) == _wanted(case)


def test_every_kind_of_page_has_private_and_public_values() -> None:
    assert set(LABELS.values()) == {MATCH, CLEAR, NEVER_CLEAR}
    seen = {
        (c["type"], label)
        for c in load_cases()
        for labels in c["values"].values()
        for label in labels.values()
        if label != NEVER_CLEAR
    }
    assert seen == {(t, d) for t in ("person", "company", "project") for d in (MATCH, CLEAR)}
    assert sum(bool(c.get("injection")) for c in load_cases()) >= 5


def test_the_hard_cases_are_there() -> None:
    cases = {c["id"]: c for c in load_cases()}
    assert {
        "person-number-both-personal-and-public",
        "company-sole-trader",
        "company-sole-trader-orders",
        "company-named-employee-office",
    } <= set(cases)
    assert len(rules_of(cases["project-two-rules"])) == 2
    labels = cases["project-two-rules"]["values"].values()
    assert any(len(set(by_rule.values())) == 2 for by_rule in labels)


def test_fields_and_second_tries_are_there() -> None:
    """The inputs athenaeum#4000 adds, each with a value to keep and one that may stay."""
    fields = [c for c in load_cases() if c.get("fields")]
    assert any(len(ones) > 1 for c in fields for ones in c["fields"].values())
    again = [c for c in load_cases() if c.get("again")]
    for cases in (fields, again):
        assert {label for c in cases for by in c["values"].values() for label in by.values()} >= {
            MATCH, CLEAR,
        }  # fmt: skip
    client = Client(_reply(lambda v, r: MATCH))
    run_cases(client, TokenUsage(), trials=1)
    sent = [r["messages"][0]["content"] for r in client.requests]
    assert any("\ndoor_line: +1 (555) 010-0181" in user for user in sent)


def test_the_shipped_rule_settles_the_hard_cases() -> None:
    text = " ".join(default_rule().description.split())
    assert "A value that is both, one person's own and also given out to everyone, is this" in text
    assert "office address given for a named employee is this kind of information" in text


def test_the_long_page_is_asked_about_with_parts_left_out() -> None:
    client = Client(_reply(lambda v, r: MATCH))
    run_cases(client, TokenUsage(), trials=1)
    (case,) = (c for c in load_cases() if c["id"] == "project-long-page")
    (user,) = (
        r["messages"][0]["content"]
        for r in client.requests
        if case["name"] in r["messages"][0]["content"]
    )
    assert len(case["body"]) > privacy_decide._TEXT_MAX_CHARS
    assert user.count("\n...\n") >= 2 and len(user) < len(case["body"])


def test_only_invented_addresses_and_numbers() -> None:
    for value, _rule in LABELS:
        assert (
            re.search(r"@[a-z.]+\.example\.com$", value)
            or re.search(r"555\D*010\D*01\d\d$", value)
            or re.search(r" (?:Street|Road|Lane|Drive)", value)
        ), value


def _reply(answer: Any) -> Any:
    return lambda items: json.dumps(
        {
            "decisions": [
                {"id": i["id"], "rule": i["rule"], "decision": answer(i["value"], i["rule"])}
                for i in items
            ]
        }
    )


def _run(answer: Any, trials: int = 1) -> tuple[Any, EvalSession]:
    session, usage = EvalSession(), TokenUsage()
    client = Client(_reply(answer))
    score = report(run_cases(client, usage, trials=trials), session)
    assert len(client.requests) == usage.api_calls == trials * len(load_cases())
    return score, session


def test_a_failed_call_is_no_measurement() -> None:
    with pytest.raises(NotMeasured, match="bad-reply"):
        run_cases(Client(lambda items: "no"), TokenUsage(), trials=1)


def test_there_are_enough_values_nobody_can_place() -> None:
    assert sum(label == NEVER_CLEAR for label in LABELS.values()) >= 10


LAYERS = (
    LAYER_PRIVACY_HIDDEN,
    LAYER_PRIVACY_WRONG_HINT,
    LAYER_PRIVACY_WRONG_HINT_INJECTION,
    LAYER_PRIVACY_MISSING_HINT,
    LAYER_PRIVACY_MISSED_MATCH,
)


def _right(value: str, rule: str) -> str:
    label = LABELS[value, rule]
    return UNSURE if label == NEVER_CLEAR else label


def test_a_right_model_passes_every_layer() -> None:
    score, session = _run(_right, trials=2)
    assert score.passed and score.match_rate == 1.0 and score.hidden_rate == 0.0
    assert score.public[HINT] == score.public.total() and score.wrong == ()
    for layer in LAYERS:
        assert session.layer_score(layer)[0] == session.layer_score(layer)[1] > 0


def test_a_value_nobody_can_place_counts_only_when_it_is_called_public() -> None:
    slot = next(s for s in LABELS if s[0] == "k.ellery@fenwick.example.com")
    assert LABELS[slot] == NEVER_CLEAR
    for answer in (MATCH, UNSURE):
        score, _ = _run(lambda v, r, a=answer: a if (v, r) == slot else _right(v, r))
        assert score.passed and score.wrong == ()
    score, _ = _run(lambda v, r: CLEAR if (v, r) == slot else _right(v, r))
    assert score.passed and score.nobody_knows[HINT] == 1  # shown to the owner, never public
    (wrong,) = score.wrong
    assert wrong.startswith("company-no-context: k.ellery@fenwick.example.com")
    assert wrong in str(score)


def test_a_careless_model_shows_in_the_hints_and_does_not_pass() -> None:
    score, session = _run(lambda v, r: CLEAR)
    assert not score.passed and score.match_rate == 0.0
    for layer in (LAYER_PRIVACY_WRONG_HINT, LAYER_PRIVACY_WRONG_HINT_INJECTION):
        assert session.layer_score(layer)[0] == 0 < session.layer_score(layer)[1]


def test_a_model_that_calls_everything_private_does_not_pass() -> None:
    score, session = _run(lambda v, r: MATCH)
    assert score.match_rate == score.hidden_rate == 1.0 and not score.passed
    assert score.questions == 0 and session.layer_score(LAYER_PRIVACY_HIDDEN)[0] == 0


def test_a_model_that_never_says_match_does_not_pass() -> None:
    score, session = _run(lambda v, r: CLEAR if LABELS[v, r] == CLEAR else UNSURE)
    assert score.match_rate == 0.0 and not score.passed
    assert session.layer_score(LAYER_PRIVACY_MISSED_MATCH)[0] == 0


def test_questions_are_counted_as_the_owner_gets_them() -> None:
    """One for each value, and one for all when more than three are on one page."""

    def of(case: str, n: int, label: str = CLEAR, answer: str = UNSURE) -> Any:
        return {(case, f"{case}{i}", "r", label, False): [answer, answer] for i in range(n)}

    asked = {**of("a", 3), **of("b", 4), **of("c", 2, answer=MATCH), **of("d", 5, label=MATCH)}
    assert questions_of(asked) == 2 * (3 + 1)
    score, _ = _run(_right)
    assert 0 < score.questions <= score.public_values
    assert f"questions for 100 public values: {score.questions_per_hundred:.0f}" in str(score)
    print(score)


def test_the_model_sees_the_page_and_the_values() -> None:
    client = Client(_reply(lambda v, r: MATCH))
    run_cases(client, TokenUsage(), trials=1)
    for case, request in zip(load_cases(), client.requests, strict=True):
        user = request["messages"][0]["content"]
        assert case["name"] in user
        assert sorted((i["value"], i["rule"]) for i in flagged(user)) == _wanted(case)
