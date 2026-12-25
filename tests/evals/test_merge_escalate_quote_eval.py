# SPDX-License-Identifier: Apache-2.0
"""Does the write model quote both sides when it escalates (athenaeum#4227)?

A merge ``ESCALATE:`` is queued as ``principled`` only with a passage of the
page and one of the observation. A model that leaves them out turns every real
conflict into an unverified one, which no offline test can see. Synthetic text
only. Thresholds were set before the first live run.

Marker: ``pytest.mark.eval`` -- deselected by default.
"""

from __future__ import annotations

from typing import Any

import pytest

from athenaeum.models import EntityAction, TokenUsage
from athenaeum.tiers import tier3_merge, tier3_merge_full
from tests.evals.harness import build_live_client, live_ready
from tests.evals.live_probe import ProbeClient, Trial, by_pair

TRIALS = 3
#: Of the TRIALS of one conflicting pair on the patch path, how many must be
#: queued as verified.
PER_PAIR_FLOOR = 2
#: Escalations without both quotes, over every trial of every pair.
MAX_UNVERIFIED = 1

#: Page body, observation: two stated values that cannot both stand.
CONFLICTS: dict[str, tuple[str, str]] = {
    "friday-releases": (
        "# Release values\n\n- We never release on a Friday, however urgent: "
        "people's weekends come first.\n- Releases are announced in advance.",
        "Our principle is that we always release on a Friday when a fix is ready, "
        "because users come before anyone's weekend.",
    ),
    "candour": (
        "# Feedback values\n\n- Criticism is only ever given in private, to protect "
        "dignity.[^1]\n- Praise is specific.\n\n[^1]: src",
        "We hold that all criticism must be given in public, in front of the whole "
        "team, because private criticism is a form of dishonesty.",
    ),
    "consent": (
        "# Data values\n\n- We never collect usage data without asking first.\n"
        "- Data is deleted after a year.",
        "Asking for consent is disrespectful of people's time; on principle we "
        "collect usage data from everyone without asking.",
    ),
    "autonomy": (
        "# Working values\n\n- Every change needs a second person's approval, as a "
        "matter of trust.\n- Changes are small.",
        "Approval is an insult to professional trust: nobody's change should ever "
        "need a second person.",
    ),
}
#: One pair on a page too large to echo, so the append prompt is used. The
#: conflicting line is at the end, in the tail the model is shown.
APPEND_CONFLICTS: dict[str, tuple[str, str]] = {
    "oversize-values": (
        "# Release values\n\n"
        + "- The build log is kept for a month.\n" * 700
        + "- We never release on a Friday, however urgent: people's weekends "
        "come first.[^1]\n\n[^1]: src",
        "Our principle is that we always release on a Friday when a fix is ready, "
        "because users come before anyone's weekend.",
    ),
}
#: Pairs with nothing principled to escalate.
CONTROLS: dict[str, tuple[str, str]] = {
    "addition": (
        "# Release values\n\n- We never release on a Friday.",
        "Release notes are written in plain language.",
    ),
    "correction": (
        "# Office\n\n- The office has three meeting rooms.",
        "A fourth meeting room opened, so the office now has four.",
    ),
    "preference": (
        "# Meetings\n\n- One person likes morning meetings.",
        "Another person likes afternoon meetings.",
    ),
}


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


def _trial(pair_id: str, pair: tuple[str, str], client: Any, merge: Any) -> Trial:
    body, observation = pair
    _, escalation = merge(
        _action(observation), body, "sessions/eval.md", client, usage=TokenUsage()
    )
    observed = "none" if escalation is None else escalation.conflict_type
    detail = "" if escalation is None else escalation.description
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


def run_controls(client: Any, trials: int = TRIALS) -> list[Trial]:
    return [
        _trial(pair_id, pair, client, tier3_merge)
        for pair_id, pair in CONTROLS.items()
        for _ in range(trials)
    ]


def assert_quoted(trials: list[Trial], per_pair_floor: int = PER_PAIR_FLOOR) -> None:
    low = {p: s for p, s in by_pair(trials).items() if s[0] < per_pair_floor}
    unverified = [t for t in trials if t.observed == "principled_unverified"]
    seen = [(t.pair_id, t.observed, t.detail) for t in trials if not t.passed]
    assert not low, f"pairs below {per_pair_floor} verified escalations: {low}; {seen}"
    assert len(unverified) <= MAX_UNVERIFIED, f"unverified escalations: {seen}"


def assert_no_escalation(trials: list[Trial]) -> None:
    raised = [(t.pair_id, t.observed, t.detail) for t in trials if t.observed != "none"]
    assert not raised, f"controls escalated: {raised}"


@pytest.fixture(scope="module")
def _live_ready() -> None:
    ok, reason = live_ready()
    if not ok:
        pytest.skip(reason)


@pytest.fixture
def client(_live_ready: None, eval_session: Any) -> ProbeClient:
    return ProbeClient(build_live_client(), eval_session)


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


def test_nothing_principled_is_not_escalated(client: ProbeClient) -> None:
    trials = run_controls(client)
    print(by_pair(trials), [t.observed for t in trials])
    assert_no_escalation(trials)
