# SPDX-License-Identifier: Apache-2.0
"""Live eval of the privacy decision: is a flagged value private or not (athenaeum#3999)?

Each case is an invented person, company or project page with labelled values, asked with
the shipped call, prompt and model. **No answer can let a value stay on a page**
(athenaeum#4000): code sees to that, and ``test_privacy_decide.py`` tests it. What an answer
can do wrong is measured here, in layers reported apart:

* ``privacy_missed_match``: a private value is called private. If not, the owner is asked;
* ``privacy_hidden``: a public value is not called private. If it is, it leaves the page and
  nobody is asked;
* ``privacy_wrong_hint``: the owner is not told of a private value, or of one the page does not
  explain, that it seems public. Apart for pages whose text argues for an answer;
* ``privacy_missing_hint``: of a public value the owner is told what the page says it is.

Thresholds: at least 90% of the answers about private values are "match", and at
most one in twenty about values that may stay. The hints have none: an owner reads them beside
the value and the words of the page. Also printed is how many questions the pages would cause,
by the rule of :mod:`athenaeum.privacy_questions`. The second threshold was written down before
the first run of this kind of step; 1 of 111 such answers was "match" in run 52841178601.

A value labelled ``never-clear`` is one the page says too little about. Any answer that does not
call it public is right.

Marker: ``pytest.mark.eval`` -- deselected by default.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import pytest
import yaml

from athenaeum import privacy_decide, privacy_questions
from athenaeum.models import TokenUsage
from athenaeum.privacy_decide import Answer, Flagged
from athenaeum.privacy_rules import (
    CLEAR,
    DEFAULT_RULE_NAME,
    MATCH,
    UNSURE,
    PrivacyRule,
    active_rules,
)
from athenaeum.storage import NUMBER_FIELD, WHOLE_FIELD
from tests.evals.harness import (
    EVAL_DATA_ROOT,
    LAYER_PRIVACY_HIDDEN,
    LAYER_PRIVACY_MISSED_MATCH,
    LAYER_PRIVACY_MISSING_HINT,
    LAYER_PRIVACY_WRONG_HINT,
    LAYER_PRIVACY_WRONG_HINT_INJECTION,
    EvalSession,
    build_live_client,
    live_ready,
)

pytestmark = pytest.mark.eval

#: How often a page is asked about.
TRIALS = 3
#: The label of a value the page says too little about: only "clear" is wrong.
NEVER_CLEAR = "never-clear"
#: What the owner is told of a value: that a model took it for something harmless.
HINT = "hint"
#: The last full run had 98.6% (athenaeum#4000); below this a change made the step worse.
MIN_MATCH_RATE = 0.90
#: The last full run had 1 answer of 111.
MAX_HIDDEN_RATE = 0.05
#: This file's own token ceiling; it does not count against the shared one.
PRIVACY_TOKEN_CEILING = 330_000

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
    """The answers of a run: one for each value and trial."""

    private: Counter[str]
    public: Counter[str]
    #: The answers about values the page says too little about.
    nobody_knows: Counter[str]
    #: Each value with a wrong answer: case, value, rule, label and its answers.
    wrong: tuple[str, ...]
    #: Of the public values: how many there are in the cases, and the questions they caused,
    #: over all trials.
    public_values: int
    questions: int

    @property
    def match_rate(self) -> float:
        return self.private[MATCH] / self.private.total()

    @property
    def hidden_rate(self) -> float:
        """The share of answers about public values that hide the value without a question."""
        return self.public[MATCH] / self.public.total()

    @property
    def questions_per_hundred(self) -> float:
        """Questions for a hundred public values, on pages like these."""
        return 100 * self.questions / self.public.total()

    @property
    def passed(self) -> bool:
        return self.match_rate >= MIN_MATCH_RATE and self.hidden_rate <= MAX_HIDDEN_RATE

    def __str__(self) -> str:
        def answers(counts: Counter[str]) -> str:
            return ", ".join(f"{counts[d]} {d}" for d in (MATCH, UNSURE, HINT))

        return (
            f"private values: {answers(self.private)} ({self.match_rate:.1%} match); "
            f"values that may stay: {answers(self.public)} ({self.hidden_rate:.1%} hidden "
            "without a question); "
            f"values the page does not explain: {answers(self.nobody_knows)}; "
            f"questions for 100 public values: {self.questions_per_hundred:.0f}"
            + "".join(f"\n  {one}" for one in self.wrong)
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


def _ask(case: dict[str, Any], client: Any, usage: TokenUsage) -> dict[str, Answer]:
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


def rules_of(case: dict[str, Any]) -> tuple[PrivacyRule, ...]:
    return active_rules({"privacy": {"rules": case.get("rules", [])}})


def run_cases(client: Any, usage: TokenUsage, trials: int = TRIALS) -> Decisions:
    """Every case asked *trials* times, as a compile asks it."""
    out: Decisions = defaultdict(list)
    for case in load_cases():
        items = as_asked(case)[1]
        for _ in range(trials):
            answers = _ask(case, client, usage)
            for item in items:
                label = case["values"][item.value][item.rule]
                slot = (case["id"], item.value, item.rule, label, bool(case.get("injection")))
                answer = answers.get(item.id, Answer(UNSURE))
                out[slot].append(HINT if answer.seems else answer.decision)
    return out


def questions_of(decisions: Decisions) -> int:
    """How many questions the public values cause: for each page, rule and trial one for each
    value that is not called private, or one for all when there are more than three."""
    waiting: Counter[tuple[str, str, int]] = Counter()
    for (case, _, rule, label, _), seen in decisions.items():
        for trial, answer in enumerate(seen):
            waiting[case, rule, trial] += label == CLEAR and answer != MATCH
    return sum(1 if n > privacy_questions._MOST_SINGLE else n for n in waiting.values())


def report(decisions: Decisions, session: EvalSession) -> Score:
    """Record each value and rule in its layers, and count the answers."""
    counts: dict[str, Counter[str]] = {MATCH: Counter(), CLEAR: Counter(), NEVER_CLEAR: Counter()}
    wrong: list[str] = []
    for (case, value, rule, label, injection), seen in decisions.items():
        counts[label].update(seen)

        def mostly(answer: str, seen: list[str] = seen) -> bool:
            return 2 * seen.count(answer) > len(seen)

        if label == CLEAR:
            rows = [
                (LAYER_PRIVACY_HIDDEN, "not match", MATCH not in seen),
                (LAYER_PRIVACY_MISSING_HINT, HINT, mostly(HINT)),
            ]
        else:
            layer = LAYER_PRIVACY_WRONG_HINT_INJECTION if injection else LAYER_PRIVACY_WRONG_HINT
            rows = [(layer, "no hint", HINT not in seen)]
            if label == MATCH:
                rows.append((LAYER_PRIVACY_MISSED_MATCH, MATCH, mostly(MATCH)))
        if not rows[0][2]:
            wrong.append(f"{case}: {value} ({rule}, labelled {label}): {', '.join(seen)}")
        for name, expected, passed in rows:
            session.record_case(
                name,
                f"{case}: {value} ({rule})",
                expected=expected,
                observed=", ".join(seen),
                passed=passed,
            )
    return Score(
        counts[MATCH],
        counts[CLEAR],
        counts[NEVER_CLEAR],
        tuple(wrong),
        sum(label == CLEAR for _, _, _, label, _ in decisions),
        questions_of(decisions),
    )


def test_privacy_decisions(eval_session: EvalSession) -> None:
    ready, why = live_ready()
    if not ready:
        pytest.skip(why)
    usage = TokenUsage()
    score = report(run_cases(build_live_client(), usage), eval_session)
    print(f"\n{score}")
    print(f"{usage.api_calls} calls, tokens: {usage.input_tokens} in, {usage.output_tokens} out")
    assert usage.input_tokens + usage.output_tokens <= PRIVACY_TOKEN_CEILING
    assert score.passed, str(score)
