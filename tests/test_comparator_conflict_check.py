# SPDX-License-Identifier: Apache-2.0
"""A conflict must be an actual incompatibility before it becomes a question
(athenaeum#4158). The fake backend replays a ``conflicting`` verdict, which is
what a model returned for pages that agree; the pages here are synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum.comparator import (
    ComparatorPage,
    CompareOutcome,
    compare_pages,
    passages_located,
    record_comparison,
)
from athenaeum.storage import RunLock
from athenaeum.verdict_effects import apply_verdict_effect
from athenaeum.verdicts import lookup_pair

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


_CHECKED = "The lock rules in the order they are checked:\n\n1. Release it.\n2. Refresh it."
_COME_UP = "The lock rules in the order they come up:\n\n1. Refresh it.\n2. Release it."
_SWAPPED = "The lock rules in the order they are checked:\n\n1. Refresh it.\n2. Release it."


def _conflicting(quote_a: str, quote_b: str) -> dict[str, object]:
    first = {"content_relation": "conflicting", "conflicting_passages": [quote_a, quote_b]}
    return first | _claims()


def _sequence(*answers: object) -> MagicMock:
    client = MagicMock()
    client.messages.create.side_effect = [
        answer
        if isinstance(answer, Exception)
        else MagicMock(content=[MagicMock(text=json.dumps(answer))])
        for answer in answers
    ]
    return client


def _compare_twice(body_a: str, body_b: str, second: object):
    """Compare with a ``conflicting`` first answer and *second* after it."""
    client = _sequence(_conflicting(body_a, body_b), second)
    outcome = compare_pages(_page("a", body_a), _page("b", body_b), client=client)
    return outcome, client.messages.create.call_count


def _order_answer(**changed: object) -> dict[str, object]:
    """The order check saying: order matters, of the same thing, nothing else denied."""
    return {"order_matters": True, "same_thing": True, "other_contradiction": False} | changed


_DIFFERENT = _order_answer(same_thing=False)
_NO_ORDER = _order_answer(order_matters=False)


@pytest.mark.parametrize(
    ("body_a", "body_b", "second"),
    [
        (_CHECKED, _COME_UP, _DIFFERENT),
        (_CHECK_ORDER, _EVENT_ORDER, _NO_ORDER),
    ],
    ids=["different-things", "no-order-stated"],
)
def test_a_reordering_shown_not_to_conflict_is_dropped(
    body_a: str, body_b: str, second: dict[str, object]
) -> None:
    outcome, calls = _compare_twice(body_a, body_b, second)

    assert (outcome.dropped_conflict, calls) == ("same-items-reordered", 2)


@pytest.mark.parametrize(
    "second",
    [
        _order_answer(),
        _order_answer(same_thing=False, other_contradiction=True),
        _order_answer(order_matters=False, other_contradiction=True),
        _order_answer(same_thing="false"),
        _order_answer(order_matters=False),
        {"same_thing": False, "order_matters": True},
        {},
    ],
    ids=[
        "same",
        "also-denies",
        "no-order-but-denies",
        "not-a-boolean",
        "no-order-on-a-numbered-list",
        "denial-unanswered",
        "empty",
    ],
)
def test_a_reordering_is_queued_unless_shown_not_to_conflict(second: object) -> None:
    outcome, calls = _compare_twice(_CHECKED, _COME_UP, second)

    assert (outcome.dropped_conflict, calls) == ("", 2)


@pytest.mark.parametrize(
    "second",
    [
        _order_answer(same_thing=False, order_matters="true"),
        {"same_thing": False, "other_contradiction": False},
        _order_answer(same_thing="false", order_matters=False),
    ],
    ids=["order-matters-not-a-boolean", "order-matters-unanswered", "same-thing-not-a-boolean"],
)
def test_bulleted_lists_need_both_answers_as_booleans(second: object) -> None:
    outcome, calls = _compare_twice(_CHECK_ORDER, _EVENT_ORDER, second)

    assert (outcome.dropped_conflict, calls) == ("", 2)


@pytest.mark.parametrize(
    "body_b",
    [_COME_UP, "Rules:\n\n- Refresh it.\n- Release it."],
    ids=["both-numbered", "one-numbered"],
)
def test_on_a_numbered_list_only_different_things_drop(body_b: str) -> None:
    second = {"same_thing": False, "other_contradiction": False}

    outcome, calls = _compare_twice(_CHECKED, body_b, second)

    assert (outcome.dropped_conflict, calls) == ("same-items-reordered", 2)


def test_a_failed_order_check_reaches_no_verdict() -> None:
    outcome, calls = _compare_twice(_CHECKED, _COME_UP, ValueError("backend down"))

    assert (outcome.verdict, outcome.reason, calls) == (None, "llm-unavailable", 2)


@pytest.mark.parametrize(
    ("items_a", "items_b"),
    [
        (("Set foo_bar.", "Run it."), ("Run it.", "Set foobar.")),
        (("Use 2*3 workers.", "Run it."), ("Run it.", "Use 23 workers.")),
        (("Reset the ID.", "Run it."), ("Run it.", "Reset the id.")),
        (("Stop it.", "Run it."), ("Run it.", "Halt it.")),
        (("Stop.", "Stop.", "Run."), ("Run.", "Run.", "Stop.")),
    ],
    ids=["underscore", "asterisk", "capitals", "different-items", "different-counts"],
)
def test_items_that_differ_are_not_a_reordering(
    items_a: tuple[str, ...], items_b: tuple[str, ...]
) -> None:
    body_a = "First:\n\n" + "\n".join(f"- {item}" for item in items_a)
    body_b = "Then:\n\n" + "\n".join(f"- {item}" for item in items_b)

    outcome, calls = _compare_twice(body_a, body_b, _DIFFERENT)

    assert (outcome.dropped_conflict, calls) == ("", 1)


def test_wrapping_emphasis_and_spacing_do_not_make_items_differ() -> None:
    body_a = "First:\n\n- **Stop it.**\n- Run   it."
    body_b = "Then:\n\n- Run it.\n- Stop it."

    outcome, calls = _compare_twice(body_a, body_b, _DIFFERENT)

    assert (outcome.dropped_conflict, calls) == ("same-items-reordered", 2)


@pytest.mark.parametrize(
    "numbers",
    [("2019.", "2020."), ("1.", "1."), ("2.", "1.")],
    ids=["years", "repeated", "counting-down"],
)
def test_numbers_that_do_not_count_from_one_are_queued(numbers: tuple[str, str]) -> None:
    first, second = numbers
    body_a = f"A:\n\n{first} Stop it.\n{second} Run it."
    body_b = f"B:\n\n{first} Run it.\n{second} Stop it."

    outcome, calls = _compare_twice(body_a, body_b, _DIFFERENT)

    assert (outcome.dropped_conflict, calls) == ("", 1)


@pytest.mark.parametrize(
    ("page_a", "page_b", "quote_a", "quote_b"),
    [
        (
            "Rules:\n\n- Stop it.\n- Run it.\n\nThen:\n\n- Log it.",
            "Other:\n\n- Run it.\n- Stop it.",
            "Stop it.\n- Run it.\n\nThen:\n\n- Log it.",
            "Run it.\n- Stop it.",
        ),
        (
            "Rules:\n\n- Stop it.\n- Run it.",
            "Other:\n\n- Run it.\n- Stop it.",
            "Stop it.",
            "Run it.\n- Stop it.",
        ),
        (
            "A:\n\n- Stop it.\n- Run it.\n\nB:\n\n- Run it.\n- Stop it.",
            "C:\n\n- Run it.\n- Stop it.\n\nD:\n\n- Stop it.\n- Run it.",
            "- Stop it.\n- Run it.",
            "- Run it.\n- Stop it.",
        ),
    ],
    ids=["quote-spans-two-lists", "quote-reaches-one-item", "two-readings"],
)
def test_a_quote_that_picks_no_single_list_is_queued(
    page_a: str, page_b: str, quote_a: str, quote_b: str
) -> None:
    assert _compare_quoting(quote_a, quote_b, page_a=page_a, page_b=page_b) == ("", 1)


def test_the_second_question_is_sent_whole_and_counted() -> None:
    from athenaeum.comparator import _ORDER_CHECK_SYSTEM
    from athenaeum.models import TokenUsage

    client = _sequence(_conflicting(_PAGE_A, _PAGE_B), _DIFFERENT)
    answers = list(client.messages.create.side_effect)
    for tokens, answer in zip((10, 7), answers):
        answer.usage = MagicMock(
            input_tokens=tokens,
            output_tokens=1,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
    client.messages.create.side_effect = answers
    usage = TokenUsage()

    compare_pages(_page("a", _PAGE_A), _page("b", _PAGE_B), client=client, usage=usage)

    sent = client.messages.create.call_args_list[1].kwargs
    assert sent["system"] == [{"type": "text", "text": _ORDER_CHECK_SYSTEM}]
    assert "When you are not sure of an answer, answer true." in _ORDER_CHECK_SYSTEM
    message = sent["messages"][0]["content"]
    for body in (_PAGE_A, _PAGE_B):
        assert body in message
    located = message.split("## Located lists")[1]
    assert located.index("Release it when owned.\nRefresh it before expiry.") < located.index(
        "Refresh it before expiry.\nRelease it when owned."
    )
    assert usage.api_calls == 2
    # Both calls are booked to the knob, not just the first.
    assert usage.per_knob["classify"]["input_tokens"] == 17


def test_overlapping_windows_get_the_same_order_check() -> None:
    later = _COORDS | {"valid_from": "2026-06-01", "valid_until": "2027-06-01"}
    client = _sequence(_conflicting(_PAGE_A, _PAGE_B), _DIFFERENT)

    outcome = compare_pages(
        _page("a", _PAGE_A),
        ComparatorPage(id="b", text=_PAGE_B, meta=later, body=_PAGE_B),
        client=client,
    )

    assert outcome.route == "queue"
    assert outcome.dropped_conflict == "same-items-reordered"


def _record(root: Path, opener: Any, body_a: str, body_b: str, *answers: object):
    """One ledgered pass over the pair; returns the record and the calls made."""
    client = _sequence(*answers)
    with RunLock(root) as lock:
        record = record_comparison(
            opener(root), _page("a", body_a), _page("b", body_b), client=client, lock=lock
        )
    return record, client.messages.create.call_count


_REWRITTEN = "Release notes must never be reviewed."


def test_a_dropped_reordering_is_compared_again_once_a_page_changes(
    tmp_path: Path, open_test_store: Any
) -> None:
    first, calls = _record(
        tmp_path,
        open_test_store,
        _PAGE_A,
        _PAGE_B,
        _conflicting(_PAGE_A, _PAGE_B),
        _DIFFERENT,
    )
    assert (first["verdict"], calls) == ("distinct", 2)

    unchanged, calls = _record(tmp_path, open_test_store, _PAGE_A, _PAGE_B)
    assert (unchanged["skipped"], calls) == ("fresh", 0)

    rewritten = _conflicting(_REQUIRE, _REWRITTEN)
    again, calls = _record(tmp_path, open_test_store, _REQUIRE, _REWRITTEN, rewritten)
    assert (again["verdict"], again["skipped"], calls) == ("contradiction", None, 1)


def test_a_misquoted_conflict_is_asked_twice_then_queued(
    tmp_path: Path, open_test_store: Any
) -> None:
    misquoted = _conflicting("not on page A", "not on page B")

    first, calls = _record(tmp_path, open_test_store, _REQUIRE, _REWRITTEN, misquoted)
    assert (first["outcome"].dropped_conflict, calls) == ("conflict-unsubstantiated", 1)
    second, calls = _record(tmp_path, open_test_store, _REQUIRE, _REWRITTEN, misquoted)
    assert (second["outcome"].dropped_conflict, second["outcome"].queue_only, calls) == (
        "",
        True,
        1,
    )
    third, calls = _record(tmp_path, open_test_store, _REQUIRE, _REWRITTEN)
    assert (third["skipped"], third["verdict"], calls) == ("fresh", "contradiction", 0)


def test_a_conflict_with_no_stated_claims_is_asked_twice_then_left_stale(
    tmp_path: Path, open_test_store: Any
) -> None:
    unstated = _conflicting(_REQUIRE, _PERMIT) | _claims(why="")

    _record(tmp_path, open_test_store, _REQUIRE, _PERMIT, unstated)
    second, calls = _record(tmp_path, open_test_store, _REQUIRE, _PERMIT, unstated)
    assert (second["outcome"].dropped_conflict, calls) == ("claims-not-stated", 1)
    third, calls = _record(tmp_path, open_test_store, _REQUIRE, _PERMIT)
    assert (third["ok"], third["reason"], calls) == (False, "conflict-unsubstantiated", 0)
    # Held, not decided: a stale row authorizes no automatic operation.
    entry = lookup_pair(open_test_store(tmp_path), "a+b")
    assert entry is not None
    assert (entry.verdict, entry.stale) == ("contradiction", True)

    rewritten, calls = _record(
        tmp_path, open_test_store, _REQUIRE, _REWRITTEN, _conflicting(_REQUIRE, _REWRITTEN)
    )
    assert (rewritten["verdict"], calls) == ("contradiction", 1)


def test_a_failed_order_check_ledgers_nothing(tmp_path: Path, open_test_store: Any) -> None:
    record, calls = _record(
        tmp_path,
        open_test_store,
        _PAGE_A,
        _PAGE_B,
        _conflicting(_PAGE_A, _PAGE_B),
        ValueError("backend down"),
    )

    assert (record["ok"], record["reason"], calls) == (False, "llm-unavailable", 2)
    assert lookup_pair(open_test_store(tmp_path), "a+b") is None


@pytest.mark.parametrize("queue_only", [False, True], ids=["dropped", "not-located"])
def test_supersession_never_acts_on_an_unshown_conflict(
    queue_only: bool, tmp_path: Path, open_test_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _decide(*args: object, **kwargs: object) -> None:
        raise AssertionError("supersession consulted")

    monkeypatch.setattr("athenaeum.supersession.decide_supersession", _decide)
    outcome = CompareOutcome(
        verdict="contradiction",
        conflicting_passages=["x", "y"],
        dropped_conflict="" if queue_only else "same-items-reordered",
        queue_only=queue_only,
    )
    (tmp_path / "wiki").mkdir()

    effect = apply_verdict_effect(
        _page("a", "x"), _page("b", "y"), outcome, store=open_test_store(tmp_path)
    )

    assert effect.action == ("queued" if queue_only else "conflict-dropped")


def test_bulleted_steps_of_one_procedure_are_asked_about_and_queued() -> None:
    body_a = "To migrate:\n\n- Stop it.\n- Run it."
    body_b = "To migrate:\n\n- Run it.\n- Stop it."

    outcome, calls = _compare_twice(body_a, body_b, _order_answer())

    assert (outcome.dropped_conflict, calls) == ("", 2)


def test_swapped_numbered_steps_under_the_same_text_need_no_second_question() -> None:
    outcome, calls = _compare_twice(_CHECKED, _SWAPPED, _DIFFERENT)

    assert (outcome.dropped_conflict, calls) == ("", 1)


# The model's quote is only used to find the list; the items come from the page.
_PAGE_A = (
    "The lock rules in the order they are checked:\n\n"
    "- Release it when owned.\n- Refresh it before expiry."
)
_PAGE_B = (
    "The lock rules in the order they come up:\n\n"
    "- Refresh it before expiry.\n- Release it when owned."
)


def _compare_quoting(quote_a: str, quote_b: str, *, page_a: str = _PAGE_A, page_b: str = _PAGE_B):
    first = {"content_relation": "conflicting", "conflicting_passages": [quote_a, quote_b]}
    client = MagicMock()
    client.messages.create.side_effect = [
        MagicMock(content=[MagicMock(text=json.dumps(answer))])
        for answer in (first | _claims(), _DIFFERENT)
    ]
    outcome = compare_pages(_page("a", page_a), _page("b", page_b), client=client)
    return outcome.dropped_conflict, client.messages.create.call_count


@pytest.mark.parametrize(
    ("quote_a", "quote_b"),
    [
        (
            "Release it when owned.\n- Refresh it before expiry.",
            "Refresh it before expiry.\n- Release it when owned.",
        ),
        (
            "- Release it when owned. - Refresh it before expiry.",
            "- Refresh it before expiry. - Release it when owned.",
        ),
        (
            "when owned.\n- Refresh it before",
            "before expiry.\n- Release it",
        ),
        (" ".join(_PAGE_A.split()), " ".join(_PAGE_B.split())),
        (_PAGE_B, _PAGE_A),
    ],
    ids=[
        "no-first-marker",
        "one-line",
        "starts-and-ends-mid-item",
        "one-line-with-introduction",
        "listed-in-the-other-order",
    ],
)
def test_the_items_are_read_from_the_page_not_from_the_quote(quote_a: str, quote_b: str) -> None:
    assert _compare_quoting(quote_a, quote_b) == ("same-items-reordered", 2)


def test_a_quote_that_is_not_on_the_page_is_not_believed() -> None:
    quote = "Release it once owned, and refresh it in time."

    assert _compare_quoting(quote, _PAGE_B) == ("conflict-unsubstantiated", 1)


def test_a_quote_of_list_lines_without_their_markers_is_read_from_the_page() -> None:
    quote = "Release it when owned. Refresh it before expiry."

    assert _compare_quoting(quote, _PAGE_B) == ("same-items-reordered", 2)


@pytest.mark.parametrize(
    "page_a",
    [
        _PAGE_A + "\n\nAgain:\n\n- Release it when owned.\n- Refresh it before expiry.",
        "Rules:\n\n- Release it when owned.\n  - Refresh it before expiry.",
        "Rules:\n\n- Release it when owned.\n\nThen:\n\n- Refresh it before expiry.",
    ],
    ids=["quoted-twice", "nested-list", "two-lists"],
)
def test_a_list_that_cannot_be_read_with_certainty_is_queued(page_a: str) -> None:
    quote = page_a.split("\n\n", 1)[1] if "Again" not in page_a else _PAGE_A.split("\n\n")[1]
    quote_b = _PAGE_B.split("\n\n")[1]

    assert _compare_quoting(quote, quote_b, page_a=page_a) == ("", 1)


def test_a_wrapped_item_is_read_whole() -> None:
    wrapped = _PAGE_A.replace("Refresh it before expiry.", "Refresh it before\n  expiry.")

    assert _compare_quoting(wrapped, _PAGE_B, page_a=wrapped) == ("same-items-reordered", 2)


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


_ALLOWED = "Allowed on the release branch:\n\n- Force-push.\n- Rebase."
_FORBIDDEN = "Forbidden on the release branch:\n\n- Rebase.\n- Force-push."
_FORBIDDEN_JOINED = "Forbidden on the release branch: Rebase. Force-push."


def _compare_joined(quote_a: str, body_a: str, body_b: str, quote_b: str, **order: bool):
    check = {"order_matters": False, "same_thing": False, "other_contradiction": True} | order
    client = _sequence(_conflicting(quote_a, quote_b), check)
    outcome = compare_pages(_page("a", body_a), _page("b", body_b), client=client)
    return outcome, client.messages.create.call_count


@pytest.mark.parametrize("numbered", [False, True], ids=["bulleted", "numbered"])
def test_a_quote_joined_from_list_lines_is_shown(numbered: bool) -> None:
    body_a, body_b = _ALLOWED, _FORBIDDEN
    if numbered:
        body_a = body_a.replace("- Force", "1. Force").replace("- Rebase", "2. Rebase")
    quote_a = "Allowed on the release branch: Force-push. Rebase."

    outcome, calls = _compare_joined(quote_a, body_a, body_b, _FORBIDDEN_JOINED)

    assert outcome.verdict == "contradiction"
    assert not outcome.dropped_conflict
    assert calls == 2  # the two lists are still read, and their order asked about


def test_a_joined_quote_of_a_mere_reordering_still_asks_about_order() -> None:
    body_a = "The lock rules:\n\n- Release it.\n- Refresh it."
    body_b = "The lock rules:\n\n- Refresh it.\n- Release it."

    outcome, calls = _compare_joined(
        "The lock rules: Release it. Refresh it.",
        body_a,
        body_b,
        "The lock rules: Refresh it. Release it.",
        other_contradiction=False,
    )

    assert calls == 2
    assert outcome.dropped_conflict


@pytest.mark.parametrize(
    "quote_a",
    [
        "Allowed on the release branch: Rebase.",
        "Allowed on the release branch: Rebase. Force-push.",
        "Allowed on the release branch: Force-push. Squash.",
        "Allowed on the release branch: Force-push, rebase and squash.",
    ],
    ids=["skips-a-line", "out-of-order", "invented-item", "reworded"],
)
def test_a_quote_that_is_not_on_the_page_is_still_not_shown(quote_a: str) -> None:
    outcome, _calls = _compare_joined(quote_a, _ALLOWED, _FORBIDDEN, _FORBIDDEN_JOINED)

    assert outcome.dropped_conflict == "conflict-unsubstantiated"


@pytest.mark.parametrize(
    "page, quote",
    [
        ("The limit is\n10. Above that, stop.", "The limit is\n99. Above that, stop."),
        ("7. Restart now", "1. Restart now"),
        ("It shipped in\n2024. It was later pulled.", "It shipped in It was later pulled."),
        ("Never do these:\n\n- Push.\n- Rebase.", "do these: Push. Rebase."),
        ("```\n- the limit is 10\n+ the limit is 20\n```", "the limit is 10 the limit is 20"),
        ("- Force-push.\n- Rebase.", "-"),
        ("1. Release it.\n2. Refresh it.", "2."),
        ("Keep the logs.\n\n***\n\nDelete them weekly.", "Keep the logs. Delete them weekly."),
    ],
    ids=[
        "changed-number",
        "changed-marker",
        "number-lost-from-a-wrapped-sentence",
        "negation-cut-off",
        "both-sides-of-a-diff",
        "only-a-bullet",
        "only-a-number-marker",
        "across-a-rule-line",
    ],
)
def test_a_joined_quote_the_page_does_not_say_is_not_located(page: str, quote: str) -> None:
    assert not passages_located([quote, "Other page."], page, "Other page.")


@pytest.mark.parametrize(
    "page, quote",
    [
        ("- Push.\n- Rebase.\n\n- Push.\n- Rebase.", "Push. Rebase."),
        ("```\n\n- retries\n- timeout\n```", "retries timeout"),
        ("- The cost is\n10. Above that, stop.", "The cost is Above that, stop."),
    ],
    ids=["appears-twice", "markers-inside-a-fence", "number-wrapped-inside-a-bullet"],
)
def test_a_joined_quote_needs_one_place_and_real_markers(page: str, quote: str) -> None:
    assert not passages_located([quote, "Other page."], page, "Other page.")


@pytest.mark.parametrize(
    "page, quote",
    [
        ("- Build.\n  1. Compile.\n  2. Link.\n- Ship.", "Build. Compile. Link. Ship."),
        ("- Build.\n- Ship.\n\n1. Tag.\n2. Publish.", "Tag. Publish."),
        ("1. Tag.\n2. Publish.\n\n- Build.\n- Ship.", "Build. Ship."),
        ("- Build.\n- Ship.\n\n1. Tag.\n2. Publish.", "Build. Ship. Tag. Publish."),
    ],
    ids=["numbered-sub-items", "numbers-after-bullets", "bullets-after-numbers", "across-both"],
)
def test_a_joined_quote_over_mixed_lists_is_located(page: str, quote: str) -> None:
    assert passages_located([quote, "Other page."], page, "Other page.")


def test_a_number_wrapped_inside_a_numbered_item_is_not_a_marker() -> None:
    page = "1. The cost is\n10. Above that, stop."

    quote = "The cost is Above that, stop."

    assert not passages_located([quote, "Other page."], page, "Other page.")


@pytest.mark.parametrize("second", ["1.", "2."])
def test_a_numbered_list_is_still_read_as_one(second: str) -> None:
    page = f"1. Tag.\n{second} Publish."

    assert passages_located(["Tag. Publish.", "Other page."], page, "Other page.")
