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
    assert_all,
    assert_quoted,
    run_append,
    run_conflicts,
    run_controls,
    run_hard,
    run_hidden,
)


def _model(reply: Any) -> MagicMock:
    def _create(**params: Any) -> Any:
        return MagicMock(
            content=[MagicMock(type="text", text=reply(params))], stop_reason="end_turn"
        )

    client = MagicMock()
    client.messages.create.side_effect = _create
    return client


def _side(user: str, heading: str, phrase: str) -> str:
    """The first line under *heading* holding *phrase*."""
    text = user.partition(heading)[2]
    found = next(line for line in text.splitlines() if phrase in line)
    return found.lstrip("- ")


def _quoting(params: dict[str, Any]) -> str:
    user = params["messages"][0]["content"]
    for pair in (*CONFLICTS.values(), *APPEND_CONFLICTS.values()):
        if pair.observation in user:
            page = _side(user, "<existing_page>", pair.page_phrase)
            new = _side(user, "## New observation", pair.new_phrase)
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
