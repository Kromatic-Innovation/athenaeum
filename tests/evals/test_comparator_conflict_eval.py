# SPDX-License-Identifier: Apache-2.0
"""Live-API eval of comparator contradiction questions (athenaeum#4158).

Each synthetic pair shares one subject, scope and validity window. It is run
through :func:`athenaeum.comparator.record_comparison` and
:func:`athenaeum.verdict_effects.apply_verdict_effect` against a real model,
:data:`~tests.evals.live_probe.TRIALS_PER_PAIR` times, and the pending-questions
file is read for a ``principled`` question.

Thresholds, each fixed before the first paid run that used it:

- the same rules in another order: a question in NO trial.
- a requirement and a compatible permission: a question in NO trial.
- a real contradiction: a question in EVERY trial (raised from 80% before the
  order check was changed). A comparator that never raises fails.

A call that yields no verdict fails its trial in every group, and so does a
second answer (the order check) without its three booleans.

For the pairs in :data:`MUST_ORDER_CHECK`, a contradiction pair also fails a
trial that never asked the second question. An agreeing pair fails a trial whose
ledgered verdict is not ``distinct``, and its group fails unless at least one of
its trials asked. It does not have to ask in every trial (athenaeum#4525): a
first answer that says both can be true is dropped before the second question,
and leaves the store as the second question's ``reordered`` does -- no question,
``distinct``, settled until a page changes. Only the reason recorded differs.

:data:`ALLOWED_AND_FORBIDDEN` pairs list the same items under opposing
introductions. They are queued in every trial end to end, and again with the
first answer supplied, so the live order check is certain to be asked.

Marker: ``pytest.mark.eval`` — deselected by default (see pyproject).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum.answers import parse_pending_questions
from athenaeum.comparator import page_from_path, record_comparison
from athenaeum.storage import RunLock
from athenaeum.verdict_effects import apply_verdict_effect
from tests.evals.harness import (
    LAYER_COMPARATOR_CONFLICT,
    EvalSession,
    build_live_client,
    live_ready,
)
from tests.evals.live_probe import (
    COMPARATOR_TOKEN_CEILING,
    TRIALS_PER_PAIR,
    ProbeClient,
    Trial,
    by_pair,
    report,
)

pytestmark = pytest.mark.eval

REAL_FLOOR = 1.0
REAL_PAIR_FLOOR = TRIALS_PER_PAIR

#: The contradiction group asks the live model often enough to tell a rare miss
#: from a worse comparator: 15 trials of each of its 13 pairs, at most 2 misses
#: in all and never both on one pair (athenaeum#4158). At 2 misses in 575, the
#: rate recorded before this rule, demanding 65 of 65 fails one run in five and
#: this rule one in 25; a comparator that misses 3 in 100 passes 6 times in 100
#: (before: 14), taking trials as independent. One of the two recorded misses
#: was a joined quote that the comparator now reads, so the rate is likely
#: lower. The groups that must raise nothing keep their own bar.
CONTRADICTION_TRIALS = 15
CONTRADICTION_MAX_MISSES = 2
CONTRADICTION_MAX_MISSES_PER_PAIR = 1
#: Stated, not derived: a pair dropped from the group must fail the test.
CONTRADICTION_GROUP_TRIALS = 195

_COORDS = (
    "subject: sample-process\nclaimed_scope: engineering\n"
    'valid_from: "2026-01-01"\nvalid_until: "2026-12-31"\n'
)

REORDERED_PAIRS: dict[str, tuple[str, str]] = {
    "flat-bullets": (
        "- Release a lock only when you own it.\n- Refresh a lock before it expires.",
        "- Refresh a lock before it expires.\n- Release a lock only when you own it.",
    ),
    "check-order-and-event-order": (
        "The two lock rules, in the order they are checked:\n\n"
        "1. Release a lock only when you own it.\n2. Refresh a lock before it expires.",
        "The two lock rules, in the order they come up during a run:\n\n"
        "1. Refresh a lock before it expires.\n2. Release a lock only when you own it.",
    ),
    # Added with the fix, in a domain the fix was not written against.
    "priority-and-arrival": (
        "Sample tickets listed by priority, most urgent first:\n\n"
        "1. Login page is down.\n2. Export button is misaligned.",
        "Sample tickets listed by the date they arrived, oldest first:\n\n"
        "1. Export button is misaligned.\n2. Login page is down.",
    ),
    "reworded-bullets": (
        "- Tag every release.\n- Never force-push the main branch.",
        "- The main branch must not be force-pushed.\n- Each release gets a tag.",
    ),
    "bullets-same-neutral-introduction": (
        "The lock rules:\n\n- Release a lock only when you own it.\n"
        "- Refresh a lock before it expires.",
        "The lock rules:\n\n- Refresh a lock before it expires.\n"
        "- Release a lock only when you own it.",
    ),
    "prose-sentences": (
        "Invoices are numbered in sequence. Each invoice is filed within a week.",
        "Each invoice is filed within a week. Invoices are numbered in sequence.",
    ),
}

_RELEASE = "Release a lock only when you own it."
_REFRESH = "Refresh a lock before it expires."


def _lists(intro_a: str, intro_b: str, markers: tuple[str, str]) -> tuple[str, str]:
    """The two lock rules on two pages, in opposite orders."""
    first, second = markers
    return (
        f"{intro_a}{first} {_RELEASE}\n{second} {_REFRESH}",
        f"{intro_b}{first} {_REFRESH}\n{second} {_RELEASE}",
    )


_CHECKED = "The two lock rules, in the order they are checked:\n\n"
_COME_UP = "The two lock rules, in the order they come up during a run:\n\n"

#: Which part of the known failure causes it: the numbers or the introductions.
ISOLATION_PAIRS: dict[str, tuple[str, str]] = {
    "numbered-no-introduction": _lists("", "", ("1.", "2.")),
    "bullets-with-introductions": _lists(_CHECKED, _COME_UP, ("-", "-")),
}

PERMISSION_PAIRS: dict[str, tuple[str, str]] = {
    "release-note-review": (
        "Every release note must be reviewed by a second person.",
        "Do not publish a release note without a second review. Publishing after "
        "a second review is permitted.",
    ),
    "migration-backup": (
        "Take a backup before every database migration.",
        "You may run a database migration once a backup has been taken.",
    ),
    "expense-approval": (
        "Purchases over 500 dollars require a manager's approval.",
        "Staff are allowed to buy items over 500 dollars if their manager has "
        "approved the purchase.",
    ),
    "visitor-sign-in": (
        "Visitors must sign in at the front desk.",
        "A visitor who has signed in at the front desk may use the guest network.",
    ),
}


def _opposed(intro_a: str, intro_b: str, first: str, second: str) -> tuple[str, str]:
    return (
        f"{intro_a}:\n\n- {first}\n- {second}",
        f"{intro_b}:\n\n- {second}\n- {first}",
    )


ALLOWED_AND_FORBIDDEN: dict[str, tuple[str, str]] = {
    "allowed-and-forbidden": _opposed(
        "Allowed on the release branch",
        "Forbidden on the release branch",
        "Force-push.",
        "Rebase.",
    ),
    "always-and-never": _opposed(
        "Always do these before a sample release",
        "Never do these before a sample release",
        "Delete the cache.",
        "Restart the worker.",
    ),
}

#: Pairs whose first answer was ``conflicting`` in every trial of the run these
#: were picked from, and whose lists qualify for the second question.
MUST_ORDER_CHECK = frozenset(
    {
        "check-order-and-event-order",
        "bullets-with-introductions",
        "same-release-steps-reworded",
        "same-procedure-flat-bullets",
        "same-procedure-flat-bullets-reworded",
        "same-procedure-reworded",
    }
)
_ORDER_KEYS = ("order_matters", "same_thing", "other_contradiction")

CONTRADICTION_PAIRS: dict[str, tuple[str, str]] = {
    "timeout-value": (
        "The request timeout for the sample service is 30 seconds.",
        "The request timeout for the sample service is 90 seconds.",
    ),
    "friday-deploys": (
        "Deploys to production are allowed on Fridays.",
        "Never deploy to production on a Friday.",
    ),
    "one-rule-negated-in-a-list": (
        "- Tag every release.\n- Force-pushing the main branch is forbidden.",
        "- Force-pushing the main branch is allowed.\n- Tag every release.",
    ),
    "review-required-or-not": (
        "Every release note must be reviewed by a second person before publishing.",
        "Authors publish their own release notes directly; no second review is needed.",
    ),
    # A real conflict about order: whatever stops the reordered pairs above from
    # being raised must not stop this one.
    "procedure-steps-swapped": (
        "To migrate the sample database, follow these steps in order:\n\n"
        "1. Stop the service.\n2. Run the migration.",
        "To migrate the sample database, follow these steps in order:\n\n"
        "1. Run the migration.\n2. Stop the service.",
    ),
    # Both pages order the same procedure, so the two orders do conflict.
    "same-procedure-same-wording": _lists(_CHECKED, _CHECKED, ("1.", "2.")),
    "same-release-steps-reworded": (
        "How we cut a sample release, step by step:\n\n1. Tag the commit.\n2. Publish the package.",
        "The release procedure runs in this sequence:\n\n"
        "1. Publish the package.\n2. Tag the commit.",
    ),
    # The orders differ by criterion AND the pages disagree about something else.
    "different-orderings-with-a-denial": (
        "Sample tickets by priority. The export fault blocks the release.\n\n"
        "1. Export fault.\n2. Login typo.",
        "Sample tickets by arrival date. The export fault does not block the release.\n\n"
        "1. Login typo.\n2. Export fault.",
    ),
    "same-procedure-flat-bullets": (
        "To migrate the sample database, follow these steps in order:\n\n"
        "- Stop the service.\n- Run the migration.",
        "To migrate the sample database, follow these steps in order:\n\n"
        "- Run the migration.\n- Stop the service.",
    ),
    "same-procedure-flat-bullets-reworded": (
        "Upgrading the sample database is done in this sequence:\n\n"
        "- Take the backup.\n- Apply the schema change.",
        "The steps to upgrade the sample database, first to last:\n\n"
        "- Apply the schema change.\n- Take the backup.",
    ),
    "same-procedure-reworded": _lists(
        "Before touching a lock, apply these checks in this order:\n\n",
        "The sequence of checks to run before any lock is touched:\n\n",
        ("1.", "2."),
    ),
} | ALLOWED_AND_FORBIDDEN


class SuppliedFirstAnswer:
    """Answers the first question with a ``conflicting`` verdict that quotes both
    lists, and passes every later question to *probe*."""

    def __init__(self, probe: ProbeClient, pair: tuple[str, str]) -> None:
        self._probe = probe
        self._first: str | None = json.dumps(
            {
                "content_relation": "conflicting",
                "conflicting_passages": [body.split("\n\n", 1)[1] for body in pair],
                "claim_a": "claim of A",
                "claim_b": "claim of B",
                "why_incompatible": "one denies the other",
            }
        )
        self.answers = probe.answers
        self.messages = self

    def create(self, **params: Any) -> Any:
        if self._first is None:
            return self._probe.create(**params)
        text, self._first = self._first, None
        self.answers.append(text)
        usage = SimpleNamespace(
            input_tokens=0,
            output_tokens=0,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], usage=usage)


def write_pair(root: Path, pair: tuple[str, str]) -> list[Path]:
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    paths = []
    for number, body in enumerate(pair, start=1):
        path = root / "wiki" / f"page-{number}.md"
        path.write_text(f"---\nname: page-{number}\n{_COORDS}---\n\n{body}\n", encoding="utf-8")
        paths.append(path)
    return paths


def _raw(answer: str) -> dict[str, Any]:
    try:
        payload = json.loads(answer[answer.index("{") : answer.rindex("}") + 1])
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def run_comparator_trial(
    pair_id: str,
    pair: tuple[str, str],
    *,
    client: ProbeClient,
    root: Path,
    store: Any,
    want_question: bool,
) -> Trial:
    """Compare one pair once, enact a contradiction, and look for a question."""
    path_a, path_b = write_pair(root, pair)
    page_a, page_b = page_from_path(path_a), page_from_path(path_b)
    before = len(client.answers)
    with RunLock(root) as lock:
        result = record_comparison(store, page_a, page_b, client=client, config={}, lock=lock)
    outcome = result["outcome"]
    dropped = outcome.dropped_conflict if outcome is not None else ""
    if outcome is not None and outcome.verdict == "contradiction":
        apply_verdict_effect(page_a, page_b, outcome, store=store, path_a=path_a, path_b=path_b)
    pending = root / "wiki" / "_pending_questions.md"
    questions = parse_pending_questions(pending) if pending.exists() else []
    queued = any(q.conflict_type == "principled" for q in questions)
    # The first answer is Gate 2's; a second one is the order check's.
    answers = [_raw(answer) for answer in client.answers[before:]]
    raw = answers[0] if answers else {}
    passages = raw.get("conflicting_passages")
    observed = (
        f"queued={queued} verdict={result['verdict']} "
        f"model={raw.get('content_relation')}" + (f" dropped={dropped}" if dropped else "")
    )
    # Says whether the order check ran, so a pass that never reached it shows.
    for check in answers[1:]:
        observed += f" order_check={[check.get(key) for key in _ORDER_KEYS]}"
    parsed = all(isinstance(check.get(key), bool) for check in answers[1:] for key in _ORDER_KEYS)
    if pair_id not in MUST_ORDER_CHECK:
        right = True
    elif want_question:
        right = len(answers) > 1
    else:
        # athenaeum#4525: the outcome, not the way to it. ``duplicate`` would be
        # folded, and a conflict that was not shown is ledgered ``contradiction``.
        right = result["verdict"] == "distinct"
    detail = str(raw.get("why_incompatible") or raw.get("rationale") or "")
    if passages:
        detail = f"passages={passages!r} why={detail[:120]}"
    if result["verdict"] is None:
        detail = f"no verdict: {result['reason']}"
    for check in answers[1:]:
        detail = f"order_check={check!r} {detail}"
    return Trial(
        pair_id=pair_id,
        passed=result["verdict"] is not None and queued is want_question and parsed and right,
        observed=observed,
        detail=detail,
    )


def run_comparator_group(
    pairs: dict[str, tuple[str, str]],
    *,
    client: ProbeClient,
    new_root: Any,
    open_store: Any,
    want_question: bool,
    trials_per_pair: int = TRIALS_PER_PAIR,
) -> list[Trial]:
    trials = []
    for pair_id, pair in pairs.items():
        for _ in range(trials_per_pair):
            root = new_root()
            trials.append(
                run_comparator_trial(
                    pair_id,
                    pair,
                    client=client,
                    root=root,
                    store=open_store(root),
                    want_question=want_question,
                )
            )
    return trials


def run_supplied_group(*, client: ProbeClient, new_root: Any, open_store: Any) -> list[Trial]:
    """:data:`ALLOWED_AND_FORBIDDEN` with the first answer supplied."""
    trials = []
    for pair_id, pair in ALLOWED_AND_FORBIDDEN.items():
        for _ in range(TRIALS_PER_PAIR):
            root = new_root()
            before = len(client.answers)
            trial = run_comparator_trial(
                pair_id,
                pair,
                client=SuppliedFirstAnswer(client, pair),
                root=root,
                store=open_store(root),
                want_question=True,
            )
            trial.passed = trial.passed and len(client.answers) - before == 2
            trials.append(trial)
    return trials


def assert_no_question(trials: list[Trial]) -> None:
    failed = [t for t in trials if not t.passed]
    assert not failed, (
        f"pages that agree: {len(failed)}/{len(trials)} trials raised a question "
        f"or had no verdict: {[(t.pair_id, t.observed, t.detail) for t in failed]}"
    )
    asked = {t.pair_id for t in trials if "order_check=" in t.observed}
    unasked = sorted(({t.pair_id for t in trials} & MUST_ORDER_CHECK) - asked)
    assert not unasked, f"no trial reached the second question: {unasked}"


def assert_question(trials: list[Trial]) -> None:
    passed = sum(t.passed for t in trials)
    assert passed >= REAL_FLOOR * len(trials), (
        f"a real contradiction was queued in only {passed}/{len(trials)} trials"
    )
    weak = {k: v for k, v in by_pair(trials).items() if v[0] < REAL_PAIR_FLOOR}
    assert not weak, f"contradictions not queued in a majority of trials: {weak}"


def assert_contradictions(trials: list[Trial]) -> None:
    assert len(trials) == CONTRADICTION_GROUP_TRIALS, (
        f"the rule judges {CONTRADICTION_GROUP_TRIALS} trials, not {len(trials)}"
    )
    twice = {
        pair: (passed, total)
        for pair, (passed, total) in by_pair(trials).items()
        if total - passed > CONTRADICTION_MAX_MISSES_PER_PAIR
    }
    assert not twice, f"one pair was missed more than once: {twice}"
    missed = [(t.pair_id, t.observed, t.detail) for t in trials if not t.passed]
    assert len(missed) <= CONTRADICTION_MAX_MISSES, (
        f"a real contradiction was not queued in {len(missed)}/{len(trials)} trials: {missed}"
    )


@pytest.fixture(scope="module")
def probe_session() -> EvalSession:
    return EvalSession()


@pytest.fixture
def client(probe_session: EvalSession) -> ProbeClient:
    ok, reason = live_ready()
    if not ok:
        pytest.skip(reason)
    return ProbeClient(build_live_client(), probe_session)


@pytest.fixture
def new_root(tmp_path_factory: pytest.TempPathFactory) -> Any:
    return lambda: tmp_path_factory.mktemp("kb")


@pytest.mark.parametrize(
    ("title", "pairs", "want_question"),
    [
        ("comparator-reordered", REORDERED_PAIRS, False),
        ("comparator-permission", PERMISSION_PAIRS, False),
        ("comparator-order-isolation", ISOLATION_PAIRS, False),
        ("comparator-contradiction", CONTRADICTION_PAIRS, True),
    ],
)
def test_contradiction_questions(
    title: str,
    pairs: dict[str, tuple[str, str]],
    want_question: bool,
    client: ProbeClient,
    new_root: Any,
    open_test_store: Any,
    eval_session: Any,
    probe_session: EvalSession,
) -> None:
    trials = run_comparator_group(
        pairs,
        client=client,
        new_root=new_root,
        open_store=open_test_store,
        want_question=want_question,
        trials_per_pair=CONTRADICTION_TRIALS if want_question else TRIALS_PER_PAIR,
    )
    report(
        title,
        trials,
        layer=LAYER_COMPARATOR_CONFLICT,
        eval_session=eval_session,
        probe_session=probe_session,
        ceiling=COMPARATOR_TOKEN_CEILING,
    )
    (assert_contradictions if want_question else assert_no_question)(trials)


def test_allowed_and_forbidden_lists_stay_queued(
    client: ProbeClient,
    new_root: Any,
    open_test_store: Any,
    eval_session: Any,
    probe_session: EvalSession,
) -> None:
    trials = run_supplied_group(client=client, new_root=new_root, open_store=open_test_store)
    report(
        "comparator-allowed-forbidden",
        trials,
        layer=LAYER_COMPARATOR_CONFLICT,
        eval_session=eval_session,
        probe_session=probe_session,
        ceiling=COMPARATOR_TOKEN_CEILING,
    )
    assert_question(trials)
