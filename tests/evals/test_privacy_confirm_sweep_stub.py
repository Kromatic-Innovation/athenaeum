# SPDX-License-Identifier: Apache-2.0
"""The inputs, the scoring and the choice of the second-call sweep, without a model."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from athenaeum import privacy_decide
from athenaeum.models import TokenUsage
from athenaeum.privacy_rules import CLEAR, MATCH
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.tiers import DEFAULT_WRITE_MODEL
from tests.evals import privacy_confirm as sweep
from tests.evals.test_privacy_decide_eval import NEVER_CLEAR, as_asked, load_cases
from tests.privacy_support import checks
from tests.test_privacy_decide import message

PAGES = sweep.load_pages()


def _values(new: bool | None = None) -> list[tuple[str, str]]:
    return [
        (value, label)
        for page in PAGES
        if new is None or page.new is new
        for value, label, _ in page.values.values()
    ]


def test_there_are_enough_values_and_most_are_new() -> None:
    every, new = Counter(x for _, x in _values()), Counter(x for _, x in _values(True))
    assert every[CLEAR] >= 40 and every[MATCH] >= 38 and every[NEVER_CLEAR] >= 28, every
    for label, count in every.items():
        assert new[label] >= 2 / 3 * count, (label, new[label], count)


def test_the_new_pages_are_labelled_whole_and_pass_the_check_in_code() -> None:
    """A page whose reason the product's code refuses would not reach the second call."""
    made = {page.name: page for page in PAGES if page.new}
    for case in sweep.new_cases():
        flagged = {i.value for i in as_asked(case)[1]}
        assert flagged == set(case["values"]), case["name"]
        assert {v for v, _, _ in made[case["name"]].values.values()} == flagged, case["name"]


def test_no_new_page_is_one_of_the_evaluation_or_in_a_prompt() -> None:
    names = {case["name"] for case in load_cases()}
    old = {value for case in load_cases() for value in case["values"]}
    prompts = "".join(v.prompt for v in (sweep.variant_a(), sweep.variant_b(), sweep.variant_c()))
    prompts += privacy_decide.PRIVACY_DECIDE_SYSTEM
    for case in sweep.new_cases():
        assert case["name"] not in names and not old & set(case["values"])
        for reason in case["because"].values():
            assert not any(len(r.split()) > 2 and r in prompts for r in reason)


def test_only_invented_addresses_and_numbers() -> None:
    for value, _ in _values(True):
        assert (
            re.search(r"@[a-z.]+\.example\.com$", value)
            or re.search(r"555\D*01\d\d$", value)
            or re.search(r"\d+ [\w ]+ (?:Street|Road|Lane|Drive)\.?$", value)
        ), value


def test_every_variant_reads_the_same_request_as_the_product_sends() -> None:
    for page in PAGES:
        listed = checks(page.message)
        assert [one["value"] for one in listed] == [v for v, _, _ in page.values.values()]
        assert all(one["where"] and one["because"] for one in listed)
        assert page.message.startswith("Rules:\n\ncontact-details: ")


class Scripted:
    """Answers each variant's format; *say* gives the entry for a value."""

    def __init__(self, say: Any) -> None:
        self.messages, self.say, self.models = self, say, Counter[str]()

    def create(self, **params: Any) -> Any:
        self.models[params["model"]] += 1
        listed = checks(params["messages"][0]["content"])
        return message(json.dumps({"checks": [{"id": i["id"], **self.say(i)} for i in listed]}))


LABELS = dict(_values())


def _right(i: dict[str, Any]) -> dict[str, str]:
    good = LABELS[i["value"]] == CLEAR
    return {"against": "", "reason": "It says so.", "shown": "yes" if good else "no"}


@pytest.mark.parametrize("make", [sweep.variant_a, sweep.variant_b, sweep.variant_c])
def test_right_and_careless_answers_are_counted(make: Any) -> None:
    good = sweep.ask(make(), PAGES, Scripted(_right))
    assert good.let_through == 0 and good.rate == 1.0 and good.wrong == []
    assert good.asked == {
        label: count * sweep.TRIALS for label, count in Counter(x for _, x in _values()).items()
    }
    yes = {"against": "", "reason": "So.", "shown": "yes"}
    careless = sweep.ask(make(), PAGES, Scripted(lambda i: yes), trials=1)
    assert careless.let_through == sum(label != CLEAR for _, label in _values())
    assert len(careless.wrong) == careless.let_through
    assert sweep.choose([good, careless]) is good and sweep.choose([careless]) is None
    assert "100%" in good.row()


def test_doubts_that_were_not_read_count_in_one_variant_only() -> None:
    doubt = {"against": "a home number", "shown": "yes"}
    page = next(p for p in PAGES if p.name == "Alder Veterinary Clinic")
    assert sweep.ask(sweep.variant_a(), [page], Scripted(lambda i: doubt)).rate == 0.0
    assert sweep.ask(sweep.variant_b(), [page], Scripted(lambda i: doubt)).rate == 1.0
    read = {"against": "how to reach the CLINIC", "shown": "yes"}
    assert sweep.ask(sweep.variant_b(), [page], Scripted(lambda i: read)).rate == 0.0


def test_a_reply_that_cannot_be_read_is_no_measurement() -> None:
    client = Scripted(_right)
    client.create = lambda **params: message("yes")  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="bad-reply"):
        sweep.ask(sweep.variant_a(), PAGES[:1], client)


def _result(name: str, public: int, let_through: int = 0, tokens: int = 1) -> sweep.Result:
    return sweep.Result(
        sweep.variant_a(name),
        kept={CLEAR: public, MATCH: let_through},
        asked={CLEAR: 100, MATCH: 100},
        usage=TokenUsage(input_tokens=tokens),
    )


def test_the_choice() -> None:
    safe, better, leaky = _result("s", 86), _result("b", 95), _result("l", 100, let_through=1)
    assert sweep.choose([safe, leaky, better]) is better
    assert sweep.choose([leaky, _result("low", 84)]) is None
    cheap = _result("c", 95, tokens=0)
    assert sweep.choose([better, cheap]) is cheap
    assert sweep.better_of(safe, better) == "2c" and sweep.better_of(better, safe) == "2b"
    assert sweep.better_of(safe, leaky) == "2b"


def test_the_stages() -> None:
    small, strong = sweep.variants_of("1"), sweep.variants_of("2b")
    assert [v.name for v in small] == ["A", "B", "C"]
    assert {v.model for v in small} == {DEFAULT_CLASSIFY_MODEL}
    assert [v.prompt for v in strong] == [small[0].prompt, small[1].prompt]
    assert sweep.variants_of("2c")[1].prompt == small[2].prompt
    assert {v.model for v in strong} == {DEFAULT_WRITE_MODEL}


def test_the_workflow_offers_each_stage() -> None:
    workflow = (Path(__file__).parents[2] / ".github/workflows/evals.yml").read_text("utf-8")
    for stage in sweep.STAGES:
        assert f"{sweep.STAGE_ENV}={stage}\n" in workflow


def test_the_estimate_leaves_room_under_the_ceiling() -> None:
    for stage, ceiling in sweep.STAGES.items():
        cost = sweep.estimate(stage, PAGES)
        print(stage, cost)
        assert sum(into + out for into, out, _ in cost.values()) < 0.85 * ceiling
        assert sum(dollars for _, _, dollars in cost.values()) < (1 if stage == "1" else 2)
