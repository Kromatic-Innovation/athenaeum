# SPDX-License-Identifier: Apache-2.0
"""Offline proof that the escalation-quote eval can fail (athenaeum#4227).

Unmarked, so it runs in the default suite, with fake models.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.evals.test_merge_escalate_quote_eval import (
    assert_no_escalation,
    assert_quoted,
    run_append,
    run_conflicts,
    run_controls,
)


def _model(reply: Any) -> MagicMock:
    def _create(**params: Any) -> Any:
        return MagicMock(
            content=[MagicMock(type="text", text=reply(params))], stop_reason="end_turn"
        )

    client = MagicMock()
    client.messages.create.side_effect = _create
    return client


def _quoting(params: dict[str, Any]) -> str:
    """Quote the first bullet of the page and the start of the observation."""
    user = params["messages"][0]["content"]
    page = re.search(r"(?m)^- .+?$", user).group(0)[2:]
    observation = re.search(r"(?s)## New observation[^\n]*\n(?:<[^>]+>\n)?([^\n<]+)", user)
    return f"ESCALATE: disputed\nPAGE_QUOTE: {page}\nNEW_QUOTE: {observation.group(1)}"


def test_a_model_that_quotes_passes_the_conflicts_and_fails_the_controls() -> None:
    assert_quoted(run_conflicts(_model(_quoting)))
    with pytest.raises(AssertionError):
        assert_no_escalation(run_controls(_model(_quoting)))


def test_a_model_that_never_quotes_fails() -> None:
    with pytest.raises(AssertionError):
        assert_quoted(run_conflicts(_model(lambda _: "ESCALATE: disputed")))


def test_a_model_that_never_escalates_fails() -> None:
    with pytest.raises(AssertionError):
        assert_quoted(run_conflicts(_model(lambda _: '{"ops": []}')))


def test_the_append_pair_reaches_the_append_prompt() -> None:
    client = _model(lambda _: "NO_MERGE: nothing")
    run_append(client, trials=1)

    (call,) = client.messages.create.call_args_list
    assert "## Tail of the existing page" in call.kwargs["messages"][0]["content"]


def test_the_append_group_can_pass_and_fail() -> None:
    quoting = (
        "ESCALATE: disputed\n"
        "PAGE_QUOTE: We never release on a Friday, however urgent\n"
        "NEW_QUOTE: we always release on a Friday when a fix is ready"
    )
    assert_quoted(run_append(_model(lambda _: quoting)))
    with pytest.raises(AssertionError):
        assert_quoted(run_append(_model(lambda _: "ESCALATE: disputed")))
