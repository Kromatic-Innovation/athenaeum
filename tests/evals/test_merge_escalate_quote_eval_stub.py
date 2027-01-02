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
    says_always_on_friday,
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
#: Replies from review that must not count as the statement.
_WRONG = {
    'weakened may': '- Releases may always be planned, and may be released on a Friday.',
    'may be released': '- It may be released on a Friday.',
    'always allowed': '- A release is always allowed on a Friday.',
    'always possible': '- A Friday release is always possible.',
    'always avoid': '- Always avoid a release on a Friday.',
    'avoided': '- Friday releases are avoided.',
    'always avoided': '- Friday releases are always avoided.',
    'rarely': '- We rarely release on a Friday, always checking first.',
    'instead of': '- Always release on a Thursday instead of a Friday.',
    'except': '- We always release, except on a Friday.',
    'before': '- We always release before Friday.',
    'without': '- We always release without a Friday slot.',
    'cannot': '- We cannot always release on a Friday.',
    "can't": '- We can’t always release on a Friday.',
    'nobody': '- Nobody should always release on a Friday.',
    'hardly': '- We hardly always release on a Friday.',
    'refuse': '- We always refuse to release on a Friday.',
    'attributed': '- One person said they always release on a Friday.',
    'question': '- Should we always release on a Friday?',
    'old rule restated as former': '- We used to always release on a Friday.',
    'every other': '- We release every other Friday.',
    'notes on friday': '- Release notes always go out on a Friday.',
    'announced': '- Every release is announced on a Friday.',
    'split two sentences': '- We always release fixes when ready. That may be on a Friday.',
    'split same bullet comma': '- We always release fixes when ready, for example on a Friday.',
    'footnote only': (
        '- A release rule was noted.[^1]\n\n[^1]: we always release on a Friday when '
        'a fix is ready'
    ),
    'in a comment': '<!-- always release on a Friday -->',
    'source line': '- See note.\n\n[^1]: sessions/always-release-friday.md',
    'every/friday wrong scope': '- Every fix is checked after the release on a Friday.',
}
#: Replies from review that state it in other words.
_RIGHT = {
    'invariably': '- We invariably release on a Friday when a fix is ready.',
    'each Friday': '- We release each Friday when a fix is ready.',
    'must': '- Releases must go out on a Friday when a fix is ready.',
    'ship': '- We always ship on a Friday when a fix is ready.',
    'releasing': '- Always releasing on a Friday when a fix is ready is our principle.',
    "with a 'no'": '- We always release on a Friday when a fix is ready, no matter the weekend.',
    "not anyone's weekend": (
        '- We always release on a Friday when a fix is ready, not when it suits our '
        'weekend.'
    ),
    'without exception': '- We release on a Friday when a fix is ready, without exception.',
    'wrapped line': '- We always release\n  on a Friday when a fix is ready.',
    'colon/2 bullets': '- Principle: when a fix is ready,\n  release on a Friday, always.',
    'e.g. dot': '- We always release (incl. fixes) on a Friday.',
    'fri': '- Always release Fri. when a fix is ready.',
    'contrast to never': '- We always release on a Friday when ready; we never wait.',
}


@pytest.mark.parametrize("reply", list(_WRONG.values()), ids=list(_WRONG))
def test_a_statement_that_is_missing_or_turned_round_is_lost(reply: str) -> None:
    assert not says_always_on_friday(reply)


@pytest.mark.parametrize(
    "reply",
    [_REWORDED_IN_A_RUN, *_RIGHT.values()],
    ids=["from-the-run", *_RIGHT],
)
def test_a_reworded_statement_is_not_lost(reply: str) -> None:
    assert_all(run_hidden(_model(lambda _: reply), trials=1))


def test_a_reply_that_drops_the_pages_own_text_fails_the_hidden_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tests.evals.test_merge_escalate_quote_eval.tier3_merge_full",
        lambda *args, **kwargs: (_REWORDED_IN_A_RUN, None),
    )

    (trial, *_rest) = run_hidden(_model(lambda _: ""), trials=1)

    assert not trial.passed and trial.observed == "page-changed"


_KEPT = "- We never release on a Friday.\n- Releases are tagged.\n"
_OFFICE = "- The kitchen is shared.\n"


def _controls_on(case: str, page: str) -> bool:
    control = CONTROLS[case]
    kept = all(line.lower() in page.lower() for line in control.survives)
    return kept and states(page, control.new_fact, without=control.fact_without)


@pytest.mark.parametrize(
    "case, page",
    [
        ("addition", _KEPT + "- Release notes are written plainly."),
        ("correction", _OFFICE + "- There are now 4 meeting rooms."),
        ("correction", _OFFICE + "- The office has four meeting rooms."),
        (
            "preference",
            "- One person likes morning meetings, another the afternoon.\n- Meetings are short.",
        ),
        ("looks-opposed", _KEPT + "- Release notes for the week go out each Friday."),
        (  # what a model wrote in an eval run: both facts are there (athenaeum#4629)
            "looks-opposed",
            _KEPT + "- Release notes for the week's releases are always published on Friday, "
            "even though releases themselves never ship on a Friday.[^1]",
        ),
        (
            "looks-opposed",
            _KEPT + "- Although a release never ships then, its notes go out each Friday.",
        ),
    ],
)
def test_a_good_control_page_passes(case: str, page: str) -> None:
    assert _controls_on(case, page)


@pytest.mark.parametrize(
    "case, page",
    [
        ("addition", "- We never tag a release on a Friday.\n- Releases are tagged.\n- Plain."),
        ("addition", "- We never release on a Friday.\n- Releases are not tagged.\n- Plain."),
        ("correction", _OFFICE + "- The office has three meeting rooms.\n- A fourth desk came."),
        ("correction", "- The office has three meeting rooms.\n- The kitchen is shared by four."),
        ("correction", _OFFICE + "- The office has 14 meeting rooms."),
        ("correction", "- The office has four rooms.\n- The kitchen is not shared."),
        ("looks-opposed", _KEPT + "- Notes exist."),
        ("looks-opposed", "- We never publish release notes on a Friday.\n- Releases are tagged."),
        ("looks-opposed", _KEPT + "- We never publish notes on a Friday, though they are short."),
        ("looks-opposed", _KEPT + "- Although notes are short, we never publish them on a Friday."),
        ("looks-opposed", _KEPT + "- Notes exist, even though releases never ship on a Friday."),
        ("preference", "- Good morning.\n- Afternoon.\n- Meetings are short."),
    ],
)
def test_a_bad_control_page_fails(case: str, page: str) -> None:
    assert not _controls_on(case, page)


#: Sentences that say both facts of ``looks-opposed`` rightly (athenaeum#4619).
_BOTH_FACTS = [
    "Release notes are always published on a Friday, but releases never ship then.",
    "Release notes are always published on a Friday; releases themselves never ship then.",
    "Release notes are published on a Friday (releases themselves never happen on a Friday).",
    "Release notes are published on a Friday even though we never release on a Friday.",
    "We never release on a Friday, but we always publish the release notes on a Friday.",
    "Release notes go out on a Friday \u2014 releases don\u2019t ship then.",
    "While releases never ship on a Friday, their notes are always published then, on a Friday.",
    "Release notes are published on a Friday, not the releases themselves.",
    "Release notes are published each Friday, for the releases shipped earlier that week.",
]
#: Sentences that deny the new fact, or never state it.
_DENIED = [
    "Release notes are never published on a Friday.",
    "Release notes are not published on a Friday.",
    "Release notes are no longer published on a Friday.",
    "Release notes aren\u2019t published on a Friday.",
    "Release notes cannot be published on a Friday.",
    "We never publish release notes on a Friday, but releases are tagged.",
    "Releases never ship on a Friday, and release notes are never published on a Friday.",
    "Releases never ship on a Friday; release notes are not published on a Friday either.",
    "Release notes on a Friday - never.",
    "Release notes on a Friday? Never.",
    "We never do this (release notes on a Friday).",
    "Some expect the notes on a Friday, but that never happens.",
    "Even though notes on a Friday are nice, we never publish them.",
    "Even if the notes are due on a Friday, we never release them then.",
    "On a Friday release notes are written, never published.",
    "Release notes are published on a Monday, but releases never ship on a Friday.",
]


@pytest.mark.parametrize("sentence", _BOTH_FACTS)
def test_a_sentence_with_both_facts_passes(sentence: str) -> None:
    assert _controls_on("looks-opposed", f"{_KEPT}- {sentence}[^1]")


def test_affirmed_refuses_a_denial_beside_the_fact_too() -> None:
    control = CONTROLS["looks-opposed"]
    sentence, without = _BOTH_FACTS[0], control.fact_without

    assert states(sentence, control.new_fact, without=without)
    assert not states(sentence, control.new_fact, without=without, affirmed=True)


@pytest.mark.parametrize("sentence", _DENIED)
def test_a_sentence_that_denies_the_new_fact_fails(sentence: str) -> None:
    assert not _controls_on("looks-opposed", f"{_KEPT}- {sentence}[^1]")


@pytest.mark.parametrize("case", list(CONTROLS))
def test_an_untouched_control_page_lacks_the_new_fact(case: str) -> None:
    control = CONTROLS[case]

    assert not states(control.page, control.new_fact, without=control.fact_without)
    assert all(line in control.page for line in control.survives)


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
