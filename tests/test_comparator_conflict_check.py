# SPDX-License-Identifier: Apache-2.0
"""A conflict must be an actual incompatibility before it becomes a question
(athenaeum#4158). The fake backend replays a ``conflicting`` verdict, which is
what a model returned for pages that agree; the pages here are synthetic.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from athenaeum.comparator import ComparatorPage, compare_pages

# Same subject, scope and validity window on both pages.
_COORDS = {
    "subject": "release-process",
    "claimed_scope": "engineering",
    "valid_from": "2026-01-01",
    "valid_until": "2026-12-31",
}

_CHECK_ORDER = "- Release a lock only when you own it.\n- Refresh a lock before it expires."
_EVENT_ORDER = "- Refresh a lock before it expires.\n- Release a lock only when you own it."
_REQUIRE = "Every release note must be reviewed by a second person."
_PERMIT = (
    "Do not publish a release note without a second review. "
    "Publishing after a second review is permitted."
)


def _page(page_id: str, body: str) -> ComparatorPage:
    return ComparatorPage(id=page_id, text=body, meta=dict(_COORDS), body=body)


def _compare(body_a: str, body_b: str, **payload: object):
    response = MagicMock()
    response.content = [
        MagicMock(
            text=json.dumps(
                {"content_relation": "conflicting", "conflicting_passages": [body_a, body_b]}
                | payload
            )
        )
    ]
    client = MagicMock()
    client.messages.create.return_value = response
    return compare_pages(_page("a", body_a), _page("b", body_b), client=client)


def _claims(why: str = "One forbids what the other requires.") -> dict[str, str]:
    return {"claim_a": "claim of A", "claim_b": "claim of B", "why_incompatible": why}


def test_the_same_two_rules_in_opposite_order_are_not_a_conflict() -> None:
    outcome = _compare(_CHECK_ORDER, _EVENT_ORDER, **_claims("The order differs."))

    assert outcome.dropped_conflict == "same-items-reordered"


_CHECKED = "The lock rules in the order they are checked:\n\n1. Release it.\n2. Refresh it."
_COME_UP = "The lock rules in the order they come up:\n\n1. Refresh it.\n2. Release it."
_SWAPPED = "The lock rules in the order they are checked:\n\n1. Refresh it.\n2. Release it."


def _compare_twice(body_a: str, body_b: str, second: object):
    """Compare with a ``conflicting`` first answer and *second* after it."""
    first = {"content_relation": "conflicting", "conflicting_passages": [body_a, body_b]}
    answers = [MagicMock(content=[MagicMock(text=json.dumps(first | _claims()))])]
    answers.append(
        second
        if isinstance(second, Exception)
        else MagicMock(content=[MagicMock(text=json.dumps(second))])
    )
    client = MagicMock()
    client.messages.create.side_effect = answers
    outcome = compare_pages(_page("a", body_a), _page("b", body_b), client=client)
    return outcome, client.messages.create.call_count


def test_lists_that_order_different_things_are_not_a_conflict() -> None:
    second = {"same_thing": False, "other_contradiction": False}
    outcome, calls = _compare_twice(_CHECKED, _COME_UP, second)

    assert (outcome.dropped_conflict, calls) == ("different-orderings", 2)


@pytest.mark.parametrize(
    "second",
    [
        {"same_thing": True, "other_contradiction": False},
        {"same_thing": False, "other_contradiction": True},
        {"same_thing": False},
        {"same_thing": "false", "other_contradiction": False},
        {},
        ValueError("backend down"),
    ],
    ids=["same", "also-denies", "denial-unanswered", "not-a-boolean", "empty", "call-failed"],
)
def test_a_reordering_is_queued_unless_shown_to_order_different_things(second: object) -> None:
    outcome, calls = _compare_twice(_CHECKED, _COME_UP, second)

    assert (outcome.dropped_conflict, calls) == ("", 2)


def test_swapped_steps_under_the_same_text_need_no_second_question() -> None:
    outcome, calls = _compare_twice(_CHECKED, _SWAPPED, {"same_thing": False})

    assert (outcome.dropped_conflict, calls) == ("", 1)


def test_a_requirement_and_a_compatible_permission_raise_nothing() -> None:
    # The model cannot say why both cannot hold, so it leaves the field empty.
    outcome = _compare(_REQUIRE, _PERMIT, **_claims(why=""))

    assert outcome.dropped_conflict == "conflict-unsubstantiated"


def test_a_model_that_says_both_can_hold_is_taken_at_its_word() -> None:
    outcome = _compare(_REQUIRE, _PERMIT, **_claims(), both_can_be_true=True)

    assert outcome.dropped_conflict == "both-can-be-true"


@pytest.mark.parametrize(
    "payload",
    [
        {"claim_a": "", "claim_b": "", "why_incompatible": ""},
        {"claim_a": "x", "claim_b": "y"},
        {**_claims(), "conflicting_passages": ["only one"]},
        {**_claims(), "conflicting_passages": ["not in page A", _PERMIT]},
    ],
)
def test_an_unsubstantiated_conflict_is_not_to_be_queued(payload: dict) -> None:
    outcome = _compare(_REQUIRE, _PERMIT, **payload)

    assert outcome.dropped_conflict == "conflict-unsubstantiated"


def test_unknown_dimensions_still_yield_underdetermined() -> None:
    """The check guards the contradiction question only, not the coordinate one."""
    response = MagicMock()
    response.content = [MagicMock(text=json.dumps({"content_relation": "conflicting"}))]
    client = MagicMock()
    client.messages.create.return_value = response

    outcome = compare_pages(
        ComparatorPage(id="a", text="x", meta={}, body="x"),
        ComparatorPage(id="b", text="y", meta={}, body="y"),
        client=client,
    )

    assert outcome.verdict == "underdetermined"
    assert outcome.dropped_conflict == ""


_PROD_STRICT = "- Prod\n  - needs approval\n- Staging\n  - no approval"
_STAGING_STRICT = "- Prod\n  - no approval\n- Staging\n  - needs approval"


def test_re_parented_nested_items_are_left_to_the_model() -> None:
    outcome = _compare(_PROD_STRICT, _STAGING_STRICT, **_claims())

    assert outcome.verdict == "contradiction"
    assert outcome.dropped_conflict == ""


@pytest.mark.parametrize(
    ("body_a", "body_b"),
    [
        ("Deploys must run on Friday.", "Deploys must not run on Friday."),
        ("The timeout is 30 seconds.", "The timeout is 90 seconds."),
        # A numbered list states a sequence, so its order is a claim.
        ("1. Stop the service.\n2. Migrate.", "1. Migrate.\n2. Stop the service."),
        ("- Stop the service.\n- Migrate.", "- Stop the service.\n- Never migrate."),
    ],
)
def test_a_real_conflict_still_stands(body_a: str, body_b: str) -> None:
    outcome = _compare(body_a, body_b, **_claims())

    assert outcome.verdict == "contradiction"
    assert outcome.dropped_conflict == ""


def test_a_passage_is_located_across_line_wrapping_and_quoting() -> None:
    body = "The timeout is\n30 seconds."
    outcome = _compare(
        body,
        "The timeout is 90 seconds.",
        conflicting_passages=['"The timeout is 30 seconds."', "The timeout is 90 seconds."],
        **_claims(),
    )

    assert outcome.verdict == "contradiction"


def test_the_prompt_requires_both_claims_and_why_they_cannot_hold() -> None:
    from athenaeum.comparator import _CONTENT_RELATION_SYSTEM

    for key in ('"claim_a"', '"claim_b"', '"why_incompatible"', '"both_can_be_true"'):
        assert key in _CONTENT_RELATION_SYSTEM


def test_passages_listed_in_the_other_order_are_still_located() -> None:
    outcome = _compare(
        "The timeout is 30 seconds.",
        "The timeout is 90 seconds.",
        conflicting_passages=["The timeout is 90 seconds.", "The timeout is 30 seconds."],
        **_claims(),
    )

    assert outcome.dropped_conflict == ""
