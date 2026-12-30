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
from tests.evals.test_privacy_decide_eval import NEVER_CLEAR, as_asked, load_cases, run_cases
from tests.privacy_support import checks, flagged, message
from tests.test_privacy_decide import Client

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
    print(every, new)
    assert every[CLEAR] >= 40 and every[MATCH] >= 40 and every[NEVER_CLEAR] >= 30, every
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
    prompts = "".join(v.prompt for s in ("1", "3") for v in sweep.variants_of(s))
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
    return {
        "against": "", "reason": "It says so.", "shown": "yes" if good else "no",
        "what": "a booking line" if good else "not said",
        "is": "excluded" if good else "not said",
    }  # fmt: skip


@pytest.mark.parametrize("make", [sweep.variant_a, sweep.variant_b,
             sweep.variant_c, sweep.variant_f]
)
def test_right_and_careless_answers_are_counted(make: Any) -> None:
    count = Counter((x, page.new) for page in PAGES for _, x, _ in page.values.values())
    good = sweep.ask(make(), PAGES, Scripted(_right))
    assert good.let_through == 0 and good.rate == 1.0 and good.wrong == []
    assert good.asked == {each: n * sweep.TRIALS for each, n in count.items()}
    yes = {"against": "", "reason": "So.", "shown": "yes", "what": "a desk", "is": "excluded"}
    careless = sweep.ask(make(), PAGES, Scripted(lambda i: yes), trials=1)
    assert careless.let_through == sum(label != CLEAR for _, label in _values())
    assert len(careless.wrong) == careless.let_through
    assert sweep.choose([good, careless]) is good and sweep.choose([careless]) is None
    assert "100%" in good.row()
    assert len(good.said) == sum(good.asked.values())
    kept = [line for line in good.said if "| clear | kept | {" in line]
    assert len(kept) == sum(n for (label, _), n in good.asked.items() if label == CLEAR)


@pytest.mark.parametrize(
    ("against", "loose"),
    [
        ("Her desk is on", 0),
        ("Her ... desk", 0),
        ("Her desk; answers the enquiries", 0),
        ("the owner / HER DESK", 0),
        ("Astrid's desk", 1),
        ("belongs to Astrid", 1),
    ],
)
def test_every_doubt_counts_and_those_not_on_the_page_are_told(against: str, loose: int) -> None:
    (page,) = (p for p in PAGES if p.name == "Astrid Moe")
    said = {"against": against, "shown": "yes"}
    for make in (sweep.variant_a, sweep.variant_b):
        result = sweep.ask(make(), [page], Scripted(lambda i: said), trials=1)
        assert result.let_through == 0 and result.loose_doubts == loose
    none = sweep.ask(sweep.variant_b(), PAGES[:1], Scripted(_right), trials=1)
    assert none.loose_doubts == 0


def test_a_variant_that_could_not_be_measured_stops_nothing() -> None:
    client = Scripted(_right)
    client.create = lambda **params: message("yes")  # type: ignore[method-assign]
    lost = sweep.ask(sweep.variant_b(), PAGES, client)
    assert "bad-reply" in lost.missed and "not measured" in lost.row()
    good = sweep.ask(sweep.variant_c(), PAGES, Scripted(_right), trials=1)
    assert sweep.choose([lost]) is None and sweep.choose([lost, good]) is good
    assert sweep.better_of(lost, good) == "2c" and sweep.better_of(lost, lost) is None


def test_the_ids_say_nothing_here_and_in_the_evaluation() -> None:
    asked = [one["id"] for page in PAGES for one in checks(page.message)]
    client = Client(
        lambda items: json.dumps(
            {"decisions": [{"id": i["id"], "rule": i["rule"], "decision": CLEAR} for i in items]}
        )
    )
    run_cases(client, TokenUsage(), trials=1)
    for requests, listed in ((client.requests, flagged), (client.check_requests, checks)):
        for request in requests:
            asked += [one["id"] for one in listed(request["messages"][0]["content"])]
    assert len(asked) > 200
    assert all(re.fullmatch(r"v[0-9a-f]{12}", one) for one in asked)


def test_long_text_and_cuts_are_there_as_on_real_pages() -> None:
    long = [
        label
        for page in PAGES
        for _, label, evidence in page.values.values()
        if page.new and any("..." in said for said in evidence.where)
    ]
    assert Counter(long)[CLEAR] >= 3 and Counter(long)[MATCH] >= 2


@pytest.mark.parametrize(
    ("said", "stays"),
    [
        ({"what": "the ticket line", "is": "excluded"}, True),
        ({"what": "the ticket line", "is": "described"}, False),
        ({"what": "the ticket line", "is": "not said"}, False),
        ({"what": "the ticket line", "is": "Excluded, I think"}, False),
        ({"what": "not said", "is": "excluded"}, False),
        ({"what": "Whose it is, is not said.", "is": "excluded"}, False),
        ({"what": "Unknown", "is": "excluded"}, False),
        ({"what": "unclear", "is": "excluded"}, False),
        ({"what": "none", "is": "excluded"}, False),
        ({"what": "N/A", "is": "excluded"}, False),
        ({"what": "+1 (312) 555-0109.", "is": "excluded"}, False),
        ({"what": 7, "is": "excluded"}, False),
        ({"what": "", "is": "excluded"}, False),
        ({"is": "excluded"}, False),
        ({}, False),
    ],
)
def test_only_an_excluded_value_that_is_named_stays(said: dict[str, str], stays: bool) -> None:
    (page,) = (p for p in PAGES if p.name == "Linde Pharmacy")
    result = sweep.ask(sweep.variant_f(), [page], Scripted(lambda i: said), trials=1)
    assert (result.rate == 1.0) is stays


@pytest.mark.parametrize("make", [sweep.variant_a, sweep.variant_c, sweep.variant_f])
def test_an_id_that_is_no_text_stops_nothing_and_is_nobody_s(make: Any) -> None:
    (page,) = (p for p in PAGES if p.name == "Linde Pharmacy")
    good = {"against": "", "reason": "So.", "shown": "yes", "what": "a desk", "is": "excluded"}
    odd = [{"id": each, **good} for each in (["v1"], {"a": 1}, 7, None)] + ["text"]
    client = Scripted(_right)
    client.create = lambda **params: message(  # type: ignore[method-assign]
        json.dumps({"checks": odd})
    )
    told: list[str] = []
    result = sweep.ask(make(), [page], client, trials=1, tell=told.append)
    assert result.rate == 0.0 and not result.missed
    assert told == result.said and told[0].endswith("| not kept | None")


def test_a_variant_stops_before_it_costs_more_than_it_may(monkeypatch: pytest.MonkeyPatch) -> None:
    made = sweep.ask(sweep.variant_f(), PAGES, Scripted(_right))
    assert sweep.ask(sweep.variant_f(), PAGES, Scripted(_right), dollars=1.0).missed == ""
    limit = made.dollars / 2
    client = Scripted(_right)
    stopped = sweep.ask(sweep.variant_f(), PAGES, client, dollars=limit)
    assert "stopped at" in stopped.missed and 0 < stopped.dollars <= limit
    assert sweep.choose([stopped]) is None
    assert sweep.dollars_for("1") is None and sweep.dollars_for("3") == 0.35
    assert sweep.dollars_for("4") == 0 or sweep.STAGE_3_COST is not None
    monkeypatch.setattr(sweep, "STAGE_3_COST", 0.28)
    assert sweep.dollars_for("4") == pytest.approx(sweep.LAST_DOLLARS - 0.28)


def test_the_new_question_names_no_rule_of_its_own() -> None:
    """It has to work for whatever kind of information an owner's rule describes."""
    prompt = sweep.variant_f().prompt.casefold()
    for word in ("contact", "telephone", "mailbox", "address", "person's", "organisation"):
        assert word not in prompt, word


def test_stage_two_waits_for_the_result_of_stage_one() -> None:
    assert sweep.AFTER_STAGE_1 in (None, "2b", "2c") and sweep.AFTER_STAGE_3 in (None, "4")


def test_only_new_pages_decide_how_many_public_values_are_kept() -> None:
    result = sweep.Result(
        sweep.variant_a(),
        kept=Counter({(CLEAR, True): 90, (CLEAR, False): 0}),
        asked=Counter({(CLEAR, True): 100, (CLEAR, False): 100}),
    )
    assert result.rate == 0.9 and sweep.choose([result]) is result
    result.kept[NEVER_CLEAR, False] = 1
    assert sweep.choose([result]) is None


def _result(name: str, public: int, let_through: int = 0, tokens: int = 1) -> sweep.Result:
    return sweep.Result(
        sweep.variant_a(name),
        kept=Counter({(CLEAR, True): public, (MATCH, True): let_through}),
        asked=Counter({(CLEAR, True): 100, (MATCH, True): 100}),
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
