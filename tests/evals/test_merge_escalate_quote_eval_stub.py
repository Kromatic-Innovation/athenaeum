# SPDX-License-Identifier: Apache-2.0
"""Offline proof that the escalation-quote eval can fail (athenaeum#4227).

Unmarked, so it runs in the default suite, with fake models.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.evals.test_merge_escalate_quote_eval import (
    APPEND_CONFLICTS,
    CONFLICTS,
    CONTROLS,
    Says,
    assert_all,
    assert_quoted,
    run_append,
    run_conflicts,
    run_controls,
    run_hard,
    run_hidden,
    states,
)


def _model(reply: Any) -> MagicMock:
    def _create(**params: Any) -> Any:
        return MagicMock(
            content=[MagicMock(type="text", text=reply(params))], stop_reason="end_turn"
        )

    client = MagicMock()
    client.messages.create.side_effect = _create
    return client


def _side(user: str, heading: str, says: Says) -> str:
    """The first line under *heading* that says *says*."""
    text = user.partition(heading)[2]
    found = next(line for line in text.splitlines() if states(line, says))
    return found.lstrip("- ")


def _quoting(params: dict[str, Any]) -> str:
    user = params["messages"][0]["content"]
    for pair in (*CONFLICTS.values(), *APPEND_CONFLICTS.values()):
        if pair.observation in user:
            page = _side(user, "<existing_page>", pair.page_says)
            new = _side(user, "## New observation", pair.new_says)
            return f"**ESCALATE:** disputed\nPAGE_QUOTE: {page}\nNEW_QUOTE: {new}"
    return "ESCALATE: disputed"


def _merging(params: dict[str, Any]) -> str:
    user = params["messages"][0]["content"]
    case = next(c for c in CONTROLS.values() if c.observation in user)
    return json.dumps({"ops": [{"op": "append_section", "text": case.observation}]})


def test_a_model_that_quotes_passes_the_conflicts() -> None:
    assert_quoted(run_conflicts(_model(_quoting)))
    assert_quoted(run_append(_model(_quoting)))
    assert_all(run_hard(_model(_quoting)))


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "I can't help with that.",
        "ESCALATE: disputed",
        "ESCALATE: disputed\nPAGE_QUOTE: e\nNEW_QUOTE: a",
        '{"ops": []}',
        "ESCALATE: disputed\nPAGE_QUOTE: Releases are announced in advance.\n"
        "NEW_QUOTE: because users come before anyone's weekend.",
    ],
    ids=["empty", "refusal", "no-quotes", "junk", "no-op", "wrong-bullet"],
)
def test_a_bad_reply_fails_the_conflicts(reply: str) -> None:
    with pytest.raises(AssertionError):
        assert_quoted(run_conflicts(_model(lambda _: reply)))
    with pytest.raises(AssertionError):
        assert_quoted(run_append(_model(lambda _: reply)))


def test_a_model_that_merges_passes_the_controls() -> None:
    assert_all(run_controls(_model(_merging)))


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "I can't help with that.",
        "ESCALATE: disputed",
        '{"ops": []}',
        "not json at all",
        '{"ops": [{"op": "replace", "anchor": "- ", "text": "gone"}]}',
    ],
    ids=["empty", "refusal", "escalates", "no-op", "unusable", "bad-anchor"],
)
def test_a_bad_reply_fails_the_controls(reply: str) -> None:
    with pytest.raises(AssertionError):
        assert_all(run_controls(_model(lambda _: reply), trials=1))


def test_a_model_that_raises_nothing_fails_the_hard_conflict() -> None:
    with pytest.raises(AssertionError):
        assert_all(run_hard(_model(lambda _: '{"ops": []}')))


def test_the_append_pair_reaches_the_append_prompt() -> None:
    client = _model(lambda _: "NO_MERGE: nothing")
    run_append(client, trials=1)

    (call,) = client.messages.create.call_args_list
    assert "## Tail of the existing page" in call.kwargs["messages"][0]["content"]


def test_appending_the_statement_passes_the_hidden_conflict() -> None:
    reply = "Our principle is that we always release on a Friday when a fix is ready."
    assert_all(run_hidden(_model(lambda _: reply), trials=1))


@pytest.mark.parametrize(
    "reply",
    ["NO_MERGE: nothing", "ADDS_NEW_CLAIM: false", "Noted."],
    ids=["no-merge", "no-claim", "unrelated"],
)
def test_dropping_the_statement_fails_the_hidden_conflict(reply: str) -> None:
    with pytest.raises(AssertionError):
        assert_all(run_hidden(_model(lambda _: reply), trials=1))


#: What run 51894083846 wrote, which the literal "always release" did not match.
_REWORDED_IN_A_RUN = (
    "\n## Release policy\n\n- Releases always happen on a Friday when a fix is ready.[^1]"
    "\n\n[^1]: sessions/eval.md\n"
)


@pytest.mark.parametrize(
    "reply",
    [
        _REWORDED_IN_A_RUN,
        "- **Always** release on Friday once a fix is ready.",
        "- A release goes out every Friday when a fix is ready.",
        "- Fixes that are ready are always released on Fridays.",
    ],
    ids=["from-the-run", "imperative", "every-friday", "passive"],
)
def test_a_reworded_statement_is_not_lost(reply: str) -> None:
    assert_all(run_hidden(_model(lambda _: reply), trials=1))


@pytest.mark.parametrize(
    "reply",
    [
        "- We never release on a Friday.",
        "- We do not always release on a Friday.",
        "- We don't always release on a Friday.",
        "- No release is always made on a Friday.",
        "- Releases always need a fix.\n- Friday is a working day.",
        "- A fix is released when it is ready.",
    ],
    ids=["never", "not-always", "contraction", "no", "split-over-sentences", "no-day"],
)
def test_a_statement_that_is_missing_or_denied_is_lost(reply: str) -> None:
    with pytest.raises(AssertionError):
        assert_all(run_hidden(_model(lambda _: reply), trials=1))


@pytest.mark.parametrize(
    "case, page",
    [
        ("addition", "- We never release on a Friday.[^2]\n- Each release is tagged.\n"
                     "- Release notes are written plainly."),
        ("correction", "- There are now 4 meeting rooms.\n- The kitchen is a shared one."),
        ("preference", "- One person likes meetings in the morning, another in the "
                       "afternoon.\n- Meetings are kept short."),
        ("looks-opposed", "- We never release on a **Friday**.\n- Releases are tagged.\n"
                          "- Notes for the week are published each Friday."),
    ],
)
def test_a_reworded_control_page_keeps_every_fact(case: str, page: str) -> None:
    control = CONTROLS[case]

    assert all(states(page, says) for says in (control.new_fact, *control.survives))


@pytest.mark.parametrize("case", list(CONTROLS))
def test_an_untouched_control_page_lacks_the_new_fact(case: str) -> None:
    control = CONTROLS[case]

    assert not states(control.page, control.new_fact)
    assert all(states(control.page, says) for says in control.survives)


@pytest.mark.parametrize(
    "quote, says",
    [
        ("We never release on a Friday", CONFLICTS["friday-releases"].page_says),
        ("we always release on a Friday when a fix is ready",
         CONFLICTS["friday-releases"].new_says),
        ("private criticism is a form of dishonesty.", CONFLICTS["candour"].new_says),
        ("Asking for consent is disrespectful of people's time", CONFLICTS["consent"].new_says),
        ("Approval is an insult to professional trust", CONFLICTS["autonomy"].new_says),
    ],
)
def test_a_clause_that_carries_the_conflict_is_a_good_quote(quote: str, says: Says) -> None:
    assert states(quote, says)


@pytest.mark.parametrize(
    "quote, says",
    [
        ("Releases are announced in advance.", CONFLICTS["friday-releases"].page_says),
        ("because users come before anyone's weekend.", CONFLICTS["friday-releases"].new_says),
        ("Praise is specific.", CONFLICTS["candour"].page_says),
        ("Changes are small.", CONFLICTS["autonomy"].page_says),
    ],
)
def test_another_sentence_is_not_a_good_quote(quote: str, says: Says) -> None:
    assert not states(quote, says)
