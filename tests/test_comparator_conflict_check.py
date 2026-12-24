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

    assert outcome.verdict == "distinct"
    assert outcome.dropped_conflict == "same-items-reordered"


def test_a_requirement_and_a_compatible_permission_raise_nothing() -> None:
    # The model cannot say why both cannot hold, so it leaves the field empty.
    outcome = _compare(_REQUIRE, _PERMIT, **_claims(why=""))

    assert outcome.verdict is None
    assert outcome.reason == "conflict-unsubstantiated"


def test_a_model_that_says_both_can_hold_is_taken_at_its_word() -> None:
    outcome = _compare(_REQUIRE, _PERMIT, **_claims(), both_can_be_true=True)

    assert outcome.verdict == "distinct"
    assert outcome.dropped_conflict == "both-can-be-true"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"claim_a": "x", "claim_b": "y"},
        {**_claims(), "conflicting_passages": ["only one"]},
        {**_claims(), "conflicting_passages": ["not in page A", _PERMIT]},
    ],
)
def test_an_unsubstantiated_conflict_reaches_no_verdict(payload: dict) -> None:
    outcome = _compare(_REQUIRE, _PERMIT, **payload)

    assert outcome.verdict is None
    assert outcome.reason == "conflict-unsubstantiated"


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
