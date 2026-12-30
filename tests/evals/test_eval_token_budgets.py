# SPDX-License-Identifier: Apache-2.0
"""Each live eval's expected token use stays under its ceiling, with room.

A ceiling is only checked while a paid run is under way, so one that a change
of trial counts has outgrown is found by paying for the run that fails on it.
Offline: trial counts are read from the modules, tokens per trial from the run
named beside them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.privacy_rules import CLEAR
from tests.evals import test_comparator_conflict_eval as comparator
from tests.evals import test_merge_escalate_quote_eval as quote
from tests.evals import test_privacy_decide_eval as privacy
from tests.evals import test_t1_merge_screen_eval as screen
from tests.evals import test_triage_page_reader_eval as triage
from tests.evals.harness import EVAL_TOKEN_CEILING
from tests.evals.live_probe import (
    COMPARATOR_TOKEN_CEILING,
    PROBE_TOKEN_CEILING,
    TRIALS_PER_PAIR,
)
from tests.evals.test_live_eval_markers import eval_files

#: The share of a ceiling that expected use may reach.
ROOM = 0.85

# Tokens per trial, input and output, from evals.yml run 51881029525.
_QUIET_TOKENS = 62_868 / 60
_CONTRADICTION_TOKENS = 82_436 / 65
_SUPPLIED_TOKENS = 5_234 / 10
_SCREEN_TOKENS = 46_553 / 55
#: The module used 139,903 in run 51894083846, about 3,400 a call, taken high.
_QUOTE_TOKENS = 3_500
#: Every file on the shared session together, in run 51881029525, plus 12,000 for
#: the two long-note cases added since (estimated from their request sizes, taken high).
_SHARED_TOKENS = 197_596 + 12_000

#: One read by the triage page reader, input and output together. No run prints it, so
#: this is a bound: five reads stayed under the earlier ceiling of 40,000 in the four
#: paid runs looked at for athenaeum#4525.
_TRIAGE_TOKENS = 8_000
#: One question per page, input and output together. Run 52817984742 used 94,007 for 90
#: questions, at about 3.6 characters a token; the requests are now 4,100 characters on
#: average, and a clear comes with its reason.
_PRIVACY_TOKENS = 1_300
#: The second look at what a page's first call cleared: requests of about 4,000 characters.
_PRIVACY_SECOND_TOKENS = 1_200

#: Files that count against ``EVAL_TOKEN_CEILING``.
SHARED_FILES = {
    "test_attachment_eval.py",
    "test_audit_retirement_eval.py",
    "test_classify_eval.py",
    "test_decomposition_eval.py",
    "test_detector_eval.py",
    "test_late_people_eval.py",
    "test_merge_eval.py",
    "test_person_hint_eval.py",
    "test_recall_eval.py",
    "test_resolver_eval.py",
    "test_underdetermined_eval.py",
    "test_write_tier_compare.py",
}
OWN_CEILING_FILES = {
    "test_comparator_conflict_eval.py",
    "test_merge_escalate_quote_eval.py",
    "test_privacy_decide_eval.py",
    "test_t1_merge_screen_eval.py",
    "test_triage_page_reader_eval.py",
}


def _comparator() -> float:
    quiet = (
        len(comparator.REORDERED_PAIRS)
        + len(comparator.PERMISSION_PAIRS)
        + len(comparator.ISOLATION_PAIRS)
    ) * TRIALS_PER_PAIR
    contradiction = len(comparator.CONTRADICTION_PAIRS) * comparator.CONTRADICTION_TRIALS
    supplied = len(comparator.ALLOWED_AND_FORBIDDEN) * TRIALS_PER_PAIR
    return (
        quiet * _QUIET_TOKENS
        + contradiction * _CONTRADICTION_TOKENS
        + supplied * _SUPPLIED_TOKENS
    )


def _quote() -> int:
    conflicts = len(quote.CONFLICTS)
    repeated = (
        conflicts
        + len(quote.APPEND_CONFLICTS)
        + len(quote.APPEND_HIDDEN)
        + len(quote.CONTROLS)
        + len(quote.HARD_TO_QUOTE)
    )
    # Plus one pass each of the full-echo prompt and the old-prompt baseline.
    return (repeated * quote.TRIALS + 2 * conflicts) * _QUOTE_TOKENS


def _privacy() -> float:
    # A third more second looks than pages with a value to clear: a first call may go wrong.
    return sum(
        privacy.trials_of(case)
        * (_PRIVACY_TOKENS + (4 / 3 * _PRIVACY_SECOND_TOKENS if _has_clear(case) else 0))
        for case in privacy.load_cases()
    )


def _has_clear(case: dict[str, Any]) -> bool:
    return any(CLEAR in labels.values() for labels in case["values"].values())


def test_each_module_stays_under_its_ceiling_with_room() -> None:
    screened = (len(screen.SAME_ENTITY_PAIRS) + len(screen.DISTINCT_PAIRS)) * TRIALS_PER_PAIR
    budgets = {
        "comparator": (_comparator(), COMPARATOR_TOKEN_CEILING),
        "merge screen": (screened * _SCREEN_TOKENS, PROBE_TOKEN_CEILING),
        "escalation quotes": (_quote(), quote.QUOTE_TOKEN_CEILING),
        "shared session": (_SHARED_TOKENS, EVAL_TOKEN_CEILING),
        "privacy decisions": (
            _privacy(),
            privacy.PRIVACY_TOKEN_CEILING,
        ),
        "triage page reader": (
            sum(triage.reads(case[0])[0] for case in triage.CASES) * _TRIAGE_TOKENS,
            triage.TRIAGE_TOKEN_CEILING,
        ),
    }

    over = {
        name: (round(expected), ceiling)
        for name, (expected, ceiling) in budgets.items()
        if expected > ROOM * ceiling
    }

    assert over == {}


def test_every_live_eval_file_has_a_budget() -> None:
    assert eval_files(Path(__file__).parent) == SHARED_FILES | OWN_CEILING_FILES
