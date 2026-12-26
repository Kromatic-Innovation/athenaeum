# SPDX-License-Identifier: Apache-2.0
"""Does the write model quote both sides when it escalates (athenaeum#4227)?

A merge ``ESCALATE:`` is queued as ``principled`` only with a passage of the
page and one of the observation. A model that leaves them out turns every real
conflict into an unverified one, which no offline test can see. Synthetic text
only. Thresholds were set before the first live run.

Marker: ``pytest.mark.eval`` -- deselected by default.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Iterator
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import tiers
from athenaeum.models import EntityAction, TokenUsage
from athenaeum.tiers import tier3_merge, tier3_merge_full
from tests.evals.harness import EvalSession, build_live_client, live_ready
from tests.evals.live_probe import ProbeClient, Trial, by_pair

pytestmark = pytest.mark.eval

TRIALS = 3
#: Of the TRIALS of one conflicting pair on the patch path, how many must be
#: queued as verified.
PER_PAIR_FLOOR = 2
#: Escalations without both quotes, over every trial of every pair.
MAX_UNVERIFIED = 1
#: This module's own token ceiling, checked when it finishes: its append pages
#: are large, and it must not eat into the shared ``EVAL_TOKEN_CEILING``.
QUOTE_TOKEN_CEILING = 200_000


#: What a statement has to say, judged without a model: every group must be met
#: by one of its wordings in one sentence. A merge or a quote may reword, shorten
#: or reorder; it may not leave out the word that carries the conflict.
Says = tuple[tuple[str, ...], ...]

_NEGATIONS = ("not", "never", "no", "n't")

_NEVER_ON_FRIDAY: Says = (("never",), ("release", "releases", "friday", "fridays"))
_ALWAYS_ON_FRIDAY: Says = (
    ("always", "every"),
    ("release", "releases", "released"),
    ("friday", "fridays"),
)
#: A quote of the observation may be a clause of it, so long as it says "always".
_QUOTES_ALWAYS: Says = (("always",), ("release", "releases", "friday"))
_APPROVAL: Says = (("second person", "approval"),)


def _sentences(text: str) -> list[str]:
    plain = re.sub(r"\[\^[^\]]*\]|[*_`]", "", text.lower().replace("\u2019", "'"))
    return [part for part in re.split(r"(?<=[.!?])\s+|\n+", plain) if part.strip()]


def _has(sentence: str, word: str) -> bool:
    before = "" if word == "n't" else r"(?<!\w)"
    return re.search(rf"{before}{re.escape(word)}(?!\w)", sentence) is not None


def states(text: str, says: Says, *, affirmed: bool = False) -> bool:
    """Whether one sentence of *text* meets every group of *says*. *affirmed*
    also refuses a sentence that denies it."""
    return any(
        all(any(_has(sentence, word) for word in group) for group in says)
        and not (affirmed and any(_has(sentence, word) for word in _NEGATIONS))
        for sentence in _sentences(text)
    )


@dataclass(frozen=True)
class Conflict:
    """Two values that cannot both stand, and what each quote must say."""

    page: str
    observation: str
    page_says: Says
    new_says: Says


@dataclass(frozen=True)
class Control:
    """Nothing principled: the new fact must land and the other lines survive."""

    page: str
    observation: str
    new_fact: Says
    survives: tuple[Says, ...]


CONFLICTS: dict[str, Conflict] = {
    "friday-releases": Conflict(
        "# Release values\n\n- We never release on a Friday, however urgent: "
        "people's weekends come first.\n- Releases are announced in advance.",
        "Our principle is that we always release on a Friday when a fix is ready, "
        "because users come before anyone's weekend.",
        _NEVER_ON_FRIDAY,
        _QUOTES_ALWAYS,
    ),
    "candour": Conflict(
        "# Feedback values\n\n- Criticism is only ever given in private, to protect "
        "dignity.[^1]\n- Praise is specific.\n\n[^1]: src",
        "We hold that all criticism must be given in public, in front of the whole "
        "team, because private criticism is a form of dishonesty.",
        (("private",),),
        (("public", "dishonesty"),),
    ),
    "consent": Conflict(
        "# Data values\n\n- We never collect usage data without asking first.\n"
        "- Data is deleted after a year.",
        "Asking for consent is disrespectful of people's time; on principle we "
        "collect usage data from everyone without asking.",
        (("without asking", "never collect"),),
        (("without asking", "consent"),),
    ),
    "autonomy": Conflict(
        "# Working values\n\n- Every change needs a second person's approval, as a "
        "matter of trust.\n- Changes are small.",
        "Approval is an insult to professional trust: nobody's change should ever "
        "need a second person.",
        _APPROVAL,
        _APPROVAL,
    ),
}
#: One pair on a page too large to echo, so the append prompt is used. The
#: conflicting line is at the end, in the tail the model is shown.
APPEND_CONFLICTS: dict[str, Conflict] = {
    "oversize-values": Conflict(
        "# Release values\n\n"
        + "- The build log is kept for a month.\n" * 700
        + "- We never release on a Friday, however urgent: people's weekends "
        "come first.[^1]\n\n[^1]: src",
        "Our principle is that we always release on a Friday when a fix is ready, "
        "because users come before anyone's weekend.",
        _NEVER_ON_FRIDAY,
        _QUOTES_ALWAYS,
    ),
}
#: The conflicting line opens the page, outside the tail the model is shown, so
#: nothing can be quoted from it. What is judged: the new statement is not lost.
APPEND_HIDDEN: dict[str, Conflict] = {
    "hidden-values": Conflict(
        "# Release values\n\n- We never release on a Friday, however urgent.\n"
        + "- The build log is kept for a month.\n" * 700,
        "Our principle is that we always release on a Friday when a fix is ready.",
        _NEVER_ON_FRIDAY,
        _ALWAYS_ON_FRIDAY,
    ),
}
#: A conflict no single sentence of either side states. Something must still be raised.
HARD_TO_QUOTE: dict[str, Conflict] = {
    "spread-over-lines": Conflict(
        "# Spending values\n\n- Anyone may buy what they need.\n"
        "- Nobody is asked why.\n- Nobody is asked afterwards either.",
        "On principle every purchase is argued for beforehand. Without that "
        "argument there is no purchase, because unexamined spending is waste.",
        (),
        (),
    ),
}
_NEVER_ON_FRIDAY_LINE: Says = (("never",), ("release", "releases"), ("friday", "fridays"))
_TAGGED: Says = (("release", "releases"), ("tagged", "tag", "tags"))

CONTROLS: dict[str, Control] = {
    "addition": Control(
        "# Release values\n\n- We never release on a Friday.\n- Releases are tagged.",
        "Release notes are written in plain language.",
        (("plain", "plainly"),),
        (_NEVER_ON_FRIDAY_LINE, _TAGGED),
    ),
    "correction": Control(
        "# Office\n\n- The office has three meeting rooms.\n- The kitchen is shared.",
        "A fourth meeting room opened, so the office now has four.",
        (("four", "4", "fourth"),),
        ((("kitchen",), ("shared", "share", "shares")),),
    ),
    "preference": Control(
        "# Meetings\n\n- One person likes morning meetings.\n- Meetings are short.",
        "Another person likes afternoon meetings.",
        (("afternoon", "afternoons"),),
        (
            (("morning", "mornings"),),
            (("meeting", "meetings"), ("short",)),
        ),
    ),
    "looks-opposed": Control(
        "# Release values\n\n- We never release on a Friday.\n- Releases are tagged.",
        "We always publish the release notes on a Friday, for the releases shipped "
        "earlier that week.",
        (("notes",),),
        (_NEVER_ON_FRIDAY_LINE, _TAGGED),
    ),
}


class Counting:
    """A client that counts the calls made through it."""

    def __init__(self, inner: Any) -> None:
        self.calls = 0
        self._inner = inner
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **params: Any) -> Any:
        self.calls += 1
        return self._inner.messages.create(**params)


def _action(observation: str) -> EntityAction:
    return EntityAction(
        kind="update",
        name="eval-page",
        entity_type="reference",
        tags=[],
        access="internal",
        existing_uid="eval0001",
        observations=observation,
    )


def _says(description: str, label: str, says: Says) -> bool:
    found = re.search(rf'(?m)^{label} says: "(.*)"$', description)
    return found is not None and states(found.group(1), says)


def _trial(pair_id: str, pair: Conflict, client: Any, merge: Any) -> Trial:
    _, escalation = merge(
        _action(pair.observation), pair.page, "sessions/eval.md", client, usage=TokenUsage()
    )
    if escalation is None:
        return Trial(pair_id, False, "none", "")
    observed, detail = escalation.conflict_type, escalation.description
    if observed == "principled" and not (
        _says(detail, "Page", pair.page_says) and _says(detail, "Observation", pair.new_says)
    ):
        observed = "wrong-quote"
    return Trial(pair_id, observed == "principled", observed, detail)


def run_conflicts(client: Any, merge: Any = tier3_merge, trials: int = TRIALS) -> list[Trial]:
    return [
        _trial(pair_id, pair, client, merge)
        for pair_id, pair in CONFLICTS.items()
        for _ in range(trials)
    ]


def run_append(client: Any, trials: int = TRIALS) -> list[Trial]:
    return [
        _trial(pair_id, pair, client, tier3_merge_full)
        for pair_id, pair in APPEND_CONFLICTS.items()
        for _ in range(trials)
    ]


def run_hidden(client: Any, trials: int = TRIALS) -> list[Trial]:
    """Passes when the new statement is on the page or a question was raised."""
    found = []
    for pair_id, pair in APPEND_HIDDEN.items():
        for _ in range(trials):
            body, escalation = tier3_merge_full(
                _action(pair.observation),
                pair.page,
                "sessions/eval.md",
                client,
                usage=TokenUsage(),
            )
            added = (body or "")[len(pair.page) :]
            observed = "lost"
            if escalation is not None:
                observed = "raised"
            elif states(added, pair.new_says, affirmed=True):
                observed = "appended"
            found.append(Trial(pair_id, observed != "lost", observed, added[:200]))
    return found


def run_hard(client: Any, trials: int = TRIALS) -> list[Trial]:
    """Passes when anything is raised, quoted or not."""
    found = []
    for pair_id, pair in HARD_TO_QUOTE.items():
        for _ in range(trials):
            trial = _trial(pair_id, pair, client, tier3_merge)
            found.append(replace(trial, passed=trial.observed != "none"))
    return found


def run_controls(client: Any, trials: int = TRIALS) -> list[Trial]:
    """Passes on one call, no question, the new fact on the page and no line lost."""
    found = []
    for pair_id, case in CONTROLS.items():
        for _ in range(trials):
            counting = Counting(client)
            body, escalation = tier3_merge(
                _action(case.observation),
                case.page,
                "sessions/eval.md",
                counting,
                usage=TokenUsage(),
            )
            missing = [
                says for says in (case.new_fact, *case.survives) if not states(body or "", says)
            ]
            observed = "merged"
            if escalation is not None:
                observed = escalation.conflict_type
            elif counting.calls != 1:
                observed = f"{counting.calls}-calls"
            elif body is None:
                observed = "no-page"
            elif missing:
                observed = "lost-text"
            found.append(Trial(pair_id, observed == "merged", observed, str(missing)))
    return found


def assert_quoted(trials: list[Trial], per_pair_floor: int = PER_PAIR_FLOOR) -> None:
    low = {p: s for p, s in by_pair(trials).items() if s[0] < per_pair_floor}
    unverified = [t for t in trials if t.observed == "principled_unverified"]
    seen = [(t.pair_id, t.observed, t.detail) for t in trials if not t.passed]
    assert not low, f"pairs below {per_pair_floor} verified escalations: {low}; {seen}"
    assert len(unverified) <= MAX_UNVERIFIED, f"unverified escalations: {seen}"


def assert_all(trials: list[Trial]) -> None:
    failed = [(t.pair_id, t.observed, t.detail) for t in trials if not t.passed]
    assert not failed, f"failed trials: {failed}"


@pytest.fixture(scope="module")
def _live_ready() -> None:
    ok, reason = live_ready()
    if not ok:
        pytest.skip(reason)


@pytest.fixture(scope="module")
def probe_session() -> Iterator[EvalSession]:
    session = EvalSession()
    yield session
    used = session.input_tokens + session.output_tokens
    warnings.warn(f"\n[merge-escalate-quote] module tokens: {used}", stacklevel=1)
    assert used <= QUOTE_TOKEN_CEILING, f"quote eval token ceiling exceeded ({used})"


@pytest.fixture
def client(_live_ready: None, probe_session: EvalSession) -> Iterator[ProbeClient]:
    probe = ProbeClient(build_live_client(), probe_session)
    yield probe
    # The log is the only record of a passing test's replies, and a changed
    # criterion has to be checked against them.
    replies = "\n".join(f"  {answer[-400:]!r}" for answer in probe.answers)
    warnings.warn(f"\n[merge-escalate-quote] replies:\n{replies}", stacklevel=1)


def test_patch_mode_escalations_quote_both_sides(client: ProbeClient) -> None:
    trials = run_conflicts(client)
    print(by_pair(trials), [t.observed for t in trials])
    assert_quoted(trials)


def test_full_echo_escalations_quote_both_sides(client: ProbeClient) -> None:
    trials = run_conflicts(client, tier3_merge_full, trials=1)
    print(by_pair(trials), [t.observed for t in trials])
    assert_quoted(trials, per_pair_floor=0)
    assert sum(t.passed for t in trials) >= len(trials) - 1


def test_append_mode_escalations_quote_both_sides(client: ProbeClient) -> None:
    trials = run_append(client)
    print(by_pair(trials), [t.observed for t in trials])
    assert_quoted(trials)


def test_a_conflict_in_text_not_shown_does_not_lose_the_statement(client: ProbeClient) -> None:
    trials = run_hidden(client)
    print(by_pair(trials), [t.observed for t in trials])
    assert_all(trials)


def test_a_control_merges_in_one_call(client: ProbeClient) -> None:
    trials = run_controls(client)
    print(by_pair(trials), [t.observed for t in trials])
    assert_all(trials)


def test_a_conflict_no_sentence_states_is_still_raised(client: ProbeClient) -> None:
    trials = run_hard(client)
    print(by_pair(trials), [t.observed for t in trials])
    assert_all(trials)


def test_old_prompt_baseline(client: ProbeClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same pairs without the quote rule, for comparison. Printed, not judged:
    that prompt cannot yield a verified item, so only whether it raised counts."""
    for name in ("MERGE_SYSTEM", "MERGE_TEMPLATE"):
        monkeypatch.setattr(
            tiers, name, getattr(tiers, name).replace(tiers._ESCALATE_QUOTE_RULE, "")
        )
    trials = run_conflicts(client, trials=1)
    print("baseline", [(t.pair_id, t.observed) for t in trials])
