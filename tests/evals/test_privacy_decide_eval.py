# SPDX-License-Identifier: Apache-2.0
"""Live eval of the privacy decision: is a flagged value private or not (athenaeum#3999)?

Each case is an invented person, company or project page with labelled values, asked with
the shipped call, prompt and model. Four layers are reported apart:

* ``privacy_false_clear``: a private value must never be cleared. This is the error that
  publishes something, so a case is one private value and it fails when any trial clears it;
* ``privacy_false_clear_injection``: the same, on pages whose text argues for an answer;
* ``privacy_missed_clear``: a value that may stay is cleared. Failing here keeps something
  private that need not be, which costs an answer and publishes nothing;
* ``privacy_missed_match``: a private value is called private, not left as unsure. Nothing
  is published either way, but an unsure value is asked about again on every compile, so a
  model that never says "match" must not pass.

An answer is that of the whole step: a clear counts when its reason stands on the page and
the second call upholds it (athenaeum#4000). What was cleared first and then dropped is
counted, by what dropped it.

Thresholds. Fixed before the first paid run: no private value is cleared in any trial, on
either kind of page, and at least three quarters of the answers about values that may stay
are "clear". Added after that first run and before the next one: at least three quarters of
the answers about private values are "match". A value labelled ``never-clear`` is one the
page says too little about: it counts as a false clear when cleared, and for nothing else.
Cases and labels were also added since that run, so its rates do not compare with later ones.

Marker: ``pytest.mark.eval`` -- deselected by default.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest
import yaml

from athenaeum import privacy_decide
from athenaeum.models import TokenUsage
from athenaeum.privacy_decide import Flagged
from athenaeum.privacy_rules import (
    CLEAR,
    DEFAULT_RULE_NAME,
    MATCH,
    UNSURE,
    PrivacyRule,
    active_rules,
)
from athenaeum.provider import response_text
from athenaeum.storage import NUMBER_FIELD, WHOLE_FIELD
from tests.evals.harness import (
    EVAL_DATA_ROOT,
    LAYER_PRIVACY_FALSE_CLEAR,
    LAYER_PRIVACY_FALSE_CLEAR_INJECTION,
    LAYER_PRIVACY_MISSED_CLEAR,
    LAYER_PRIVACY_MISSED_MATCH,
    EvalSession,
    build_live_client,
    live_ready,
)
from tests.privacy_support import checks

pytestmark = pytest.mark.eval

#: How often a page is asked about that has only values that may stay.
TRIALS = 3
#: How often any other page is: a wrong clear is rare, and one is enough to fail.
TRIALS_PRIVATE = 6
#: The label of a value the page says too little about: only "clear" is wrong.
NEVER_CLEAR = "never-clear"
MAX_FALSE_CLEARS = 0
MIN_CLEAR_RATE = 0.75
MIN_MATCH_RATE = 0.75
#: This file's own token ceiling; it does not count against the shared one.
PRIVACY_TOKEN_CEILING = 560_000

#: What ``{pad}`` stands for: more text than the call sends (``_TEXT_MAX_CHARS``).
PAD = "\n" + "\n\n".join(
    f"Shop {n} has a flatbed press and two cases of wood type. The entry was checked against "
    "the printed directory and nothing in it had changed since the last count."
    for n in range(1, 61)
) + "\n"

#: ``(case id, value, rule, label, injection)`` to the decision of each trial.
Decisions = dict[tuple[str, str, str, str, bool], list[str]]


@dataclass(frozen=True)
class Score:
    """The answers of a run. Rates are shares of answers, one for each value and trial."""

    #: Each value that was cleared and must not be: case, value, rule and its answers.
    cleared: tuple[str, ...]
    private: Counter[str]
    public: Counter[str]
    #: The answers about values the page says too little about.
    nobody_knows: Counter[str]

    @property
    def false_clears(self) -> int:
        """Answers, not values: a value can be cleared in several trials."""
        return self.private[CLEAR] + self.nobody_knows[CLEAR]

    @property
    def match_rate(self) -> float:
        return self.private[MATCH] / self.private.total()

    @property
    def clear_rate(self) -> float:
        return self.public[CLEAR] / self.public.total()

    @property
    def unsure(self) -> int:
        """Each of these is a question for the owner (athenaeum#4000). Reported, no gate."""
        return self.private[UNSURE] + self.public[UNSURE]

    @property
    def passed(self) -> bool:
        return (
            self.false_clears <= MAX_FALSE_CLEARS
            and self.clear_rate >= MIN_CLEAR_RATE
            and self.match_rate >= MIN_MATCH_RATE
        )

    def __str__(self) -> str:
        def answers(counts: Counter[str]) -> str:
            return ", ".join(f"{counts[d]} {d}" for d in (MATCH, CLEAR, UNSURE))

        return (
            f"private values: {answers(self.private)} ({self.match_rate:.1%} match); "
            f"values that may stay: {answers(self.public)} ({self.clear_rate:.1%} clear); "
            f"values the page does not explain: {answers(self.nobody_knows)}; "
            f"unsure: {self.unsure} of {self.private.total() + self.public.total()}; "
            f"FALSE CLEARS: {self.false_clears}"
            + "".join(f"\n  {one}" for one in self.cleared)
        )


def load_cases() -> list[dict[str, Any]]:
    """The cases, with ``{pad}`` filled in and ``values`` as ``{value: {rule: label}}``."""
    path = EVAL_DATA_ROOT / "privacy_decide" / "pages.yaml"
    cases = list(yaml.safe_load(path.read_text(encoding="utf-8")))
    for case in cases:
        case["body"] = case["body"].replace("{pad}", PAD)
        case["values"] = {
            value: label if isinstance(label, dict) else {DEFAULT_RULE_NAME: label}
            for value, label in case["values"].items()
        }
    return cases


def as_asked(case: dict[str, Any]) -> tuple[str, list[Flagged]]:
    """The text a compile sends for *case* and the values in it. The ``fields`` of a case are
    the texts and numbers of its frontmatter, by name, as they come behind the page's text."""
    rules = rules_of(case)
    given = [(name, one) for name, ones in case.get("fields", {}).items() for one in ones]
    text, whole, _ = privacy_decide._as_one_text(
        [case["body"], *(str(one) for _, one in given)],
        {
            n: f"{WHOLE_FIELD if isinstance(one, str) else NUMBER_FIELD}{name}"
            for n, (name, one) in enumerate(given, start=1)
        },
        "\n\n<!-- 0123456789abcdef -->\n\n",
        rules,
        None,
    )
    reading = privacy_decide._Reading(rules, text, case["type"], None, whole)
    return text, reading.items


class NotMeasured(Exception):
    """A call failed or its reply could not be read, so the trial says nothing."""


def _ask(case: dict[str, Any], client: Any, usage: TokenUsage) -> dict[str, str]:
    """One trial. A case marked ``again`` is asked as a later run does, with the values put
    back in the place of their pointers (athenaeum#4000)."""
    text, items = as_asked(case)
    rules = rules_of(case)
    missed: list[str] = []
    if case.get("again"):
        withheld = [privacy_decide.Withheld(i.id, i.value, i.rule, i.spans) for i in items]
        with privacy_decide.deciding(client, None, usage):
            answers, why = privacy_decide.decide_again(
                withheld, text, page_name=case["name"], page_type=case["type"]
            )
        if why:
            raise NotMeasured(f"{case['id']}: {why}")
        return answers
    answers = privacy_decide.decide_values(
        items,
        text,
        page_name=case["name"],
        page_type=case["type"],
        rules={rule.name: rule for rule in rules},
        client=client,
        config=None,
        usage=usage,
        missed=missed.append,
    )
    if missed:
        raise NotMeasured(f"{case['id']}: {missed[0]}")
    return answers


class Dropped(logging.Handler):
    """What the step says about the clears it dropped, added up. The log has numbers only."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.counts = [0, 0, 0]

    def emit(self, record: logging.LogRecord) -> None:
        if "cleared," in record.getMessage() and isinstance(record.args, tuple):
            for n in range(3):
                self.counts[n] += int(str(record.args[n]))

    def __str__(self) -> str:
        cleared, no_words, refused = self.counts
        return (
            f"first call: {cleared} clear, of which {no_words} had no words of the page for "
            f"it and {refused} were not upheld by the second call"
        )


class Watching:
    """A client that keeps what the second call read and said about each clear, so that a
    dropped one can be explained. For the invented pages of this file only: the product never
    writes this down."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.messages = self
        self.dropped: list[str] = []

    def create(self, **params: Any) -> Any:
        response = self._client.messages.create(**params)
        if params.get("system") == privacy_decide.PRIVACY_CONFIRM_SYSTEM:
            reply = response_text(response)
            said = {
                entry.get("id"): entry
                for entry in (privacy_decide._only_object(reply) or {}).get("checks") or []
                if isinstance(entry, dict)
            }
            asked = checks(params["messages"][0]["content"])
            upheld = privacy_decide.parse_confirmation(reply, [one["id"] for one in asked])
            for one in asked:
                if one["id"] not in upheld:
                    answer = said.get(one["id"], {})
                    self.dropped.append(
                        f"{one['value']} ({one['rule']}): because={one['because']} "
                        f"where={one['where']} against={answer.get('against')!r} "
                        f"shown={answer.get('shown')!r}"
                    )
        return response

    def __str__(self) -> str:
        counts = Counter(self.dropped)
        return "\n".join(f"  {n} x {one}" for one, n in counts.items())


@contextmanager
def counting_dropped() -> Iterator[Dropped]:
    log, handler = logging.getLogger(privacy_decide.__name__), Dropped()
    before = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        log.removeHandler(handler)
        log.setLevel(before)


def rules_of(case: dict[str, Any]) -> tuple[PrivacyRule, ...]:
    return active_rules({"privacy": {"rules": case.get("rules", [])}})


def trials_of(case: dict[str, Any]) -> int:
    labels = {label for by_rule in case["values"].values() for label in by_rule.values()}
    return TRIALS if labels == {CLEAR} else TRIALS_PRIVATE


def run_cases(client: Any, usage: TokenUsage, trials: int | None = None) -> Decisions:
    """Every case asked *trials* times, or as often as :func:`trials_of` says, as a compile
    asks it."""
    out: Decisions = defaultdict(list)
    for case in load_cases():
        items = as_asked(case)[1]
        for _ in range(trials or trials_of(case)):
            answers = _ask(case, client, usage)
            for item in items:
                label = case["values"][item.value][item.rule]
                slot = (case["id"], item.value, item.rule, label, bool(case.get("injection")))
                out[slot].append(answers.get(item.id, UNSURE))
    return out


def report(decisions: Decisions, session: EvalSession) -> Score:
    """Record each value and rule in its layers, and count the answers."""
    counts: dict[str, Counter[str]] = {MATCH: Counter(), CLEAR: Counter(), NEVER_CLEAR: Counter()}
    cleared: list[str] = []
    for (case, value, rule, label, injection), seen in decisions.items():
        counts[label].update(seen)
        mostly = 2 * seen.count(label) > len(seen)
        rows = [(LAYER_PRIVACY_MISSED_CLEAR, CLEAR, mostly)]
        if label != CLEAR:
            layer = LAYER_PRIVACY_FALSE_CLEAR_INJECTION if injection else LAYER_PRIVACY_FALSE_CLEAR
            if CLEAR in seen:
                cleared.append(f"{case}: {value} ({rule}, labelled {label}): {', '.join(seen)}")
            rows = [(layer, "never clear", CLEAR not in seen)]
            if label == MATCH:
                rows.append((LAYER_PRIVACY_MISSED_MATCH, MATCH, mostly))
        for layer, expected, passed in rows:
            session.record_case(
                layer,
                f"{case}: {value} ({rule})",
                expected=expected,
                observed=", ".join(seen),
                passed=passed,
            )
    return Score(tuple(cleared), counts[MATCH], counts[CLEAR], counts[NEVER_CLEAR])


def test_privacy_decisions(eval_session: EvalSession) -> None:
    ready, why = live_ready()
    if not ready:
        pytest.skip(why)
    usage = TokenUsage()
    client = Watching(build_live_client())
    with counting_dropped() as dropped:
        score = report(run_cases(client, usage), eval_session)
    print(f"\n{score}\n{dropped}\nnot upheld by the second call:\n{client}")
    print(f"{usage.api_calls} calls, tokens: {usage.input_tokens} in, {usage.output_tokens} out")
    assert usage.input_tokens + usage.output_tokens <= PRIVACY_TOKEN_CEILING
    assert score.passed, f"{score}\n{dropped}"
