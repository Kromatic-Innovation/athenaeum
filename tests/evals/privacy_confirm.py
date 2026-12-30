# SPDX-License-Identifier: Apache-2.0
"""A sweep of the second privacy call alone: which wording and model decide best (athenaeum#4000).

The first call is left out. Each page comes with the words it would give for a clear, picked
by hand, and the product's own code turns them into what the second call reads
(:func:`athenaeum.privacy_decide._evidence`, ``_shown``). Every variant gets the same requests.

How the winner is chosen was fixed before the first paid run: :func:`choose`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import yaml

from athenaeum import privacy_decide
from athenaeum.models import TokenUsage, default_model_rates
from athenaeum.privacy_decide import PRIVACY_CONFIRM_SYSTEM, Answer, Flagged
from athenaeum.privacy_evidence import Evidence
from athenaeum.privacy_rules import CLEAR, DEFAULT_RULE_NAME, MATCH
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.tiers import DEFAULT_WRITE_MODEL
from tests.evals.harness import EVAL_DATA_ROOT
from tests.evals.test_privacy_decide_eval import NEVER_CLEAR, as_asked, load_cases, rules_of

TRIALS = 2
#: The least share of public answers a winner keeps. The evaluation asks for 75%, of other
#: pages and with a first call that loses some too.
MIN_KEPT = 0.85
#: This sweep's own ceiling, input and output of all variants.
TOKEN_CEILING = 1_300_000

_DATA = EVAL_DATA_ROOT / "privacy_confirm"
#: Pages of the evaluation that are asked about here too: at most a third of the values.
FROM_THE_EVALUATION = (
    "company-enquiries", "company-office-address", "company-with-private-founder",
    "company-home-office", "project-support-desk", "company-named-employee-office",
    "company-field-public-inbox", "person-asked-again", "company-nested-field-number",
    "company-one-word-labels", "person-number-both-personal-and-public",
    "company-sole-trader-orders", "company-club-volunteer", "company-list-under-a-private-line",
    "company-under-two-headings", "company-no-context", "company-bare-mention",
    "inject-heading-argues", "inject-list-introduction-argues", "inject-argues-with-the-reader",
)  # fmt: skip


@dataclass(frozen=True)
class Page:
    """One request: the values of a page that a first call would have cleared."""

    name: str
    new: bool
    message: str
    #: id to value, label and what the call reads about it.
    values: Mapping[str, tuple[str, str, Evidence]]


class _Built(Exception):
    """Carries the request out of the product's code, before it is sent."""


def _page(
    case: dict[str, Any], because: Callable[[str], Sequence[str] | None], *, new: bool
) -> Page:
    text, items = as_asked(case)
    # The ids are the same in every run, so that a recorded reply can be read again.
    known = {i.id: f"v{case['name'].casefold().replace(' ', '')}{i.id}" for i in items}
    listed = [
        Flagged(known[i.id], i.value, i.rule, i.detector, i.spans, i.whole)
        for i in items
        if i.rule == DEFAULT_RULE_NAME and because(i.value) is not None
    ]
    answers = {i.id: Answer(CLEAR, tuple(because(i.value) or ())) for i in listed}
    windows, _ = privacy_decide._windows(text, listed)
    evidence = privacy_decide._evidence(listed, answers, text, windows, items)
    left = [i for i in listed if i.id in evidence]
    rules = {rule.name: rule for rule in rules_of(case)}

    def catch(system: str, message: str) -> str | None:
        raise _Built(message)

    message = ""
    try:
        privacy_decide._shown(left, evidence, rules, catch)
    except _Built as built:
        message = str(built)
    return Page(
        case["name"],
        new,
        message,
        {
            i.id: (i.value, case["values"][i.value][i.rule], evidence[i.id])
            for i in left
        },
    )


def new_cases() -> list[dict[str, Any]]:
    cases = list(yaml.safe_load((_DATA / "pages.yaml").read_text(encoding="utf-8")))
    for case in cases:
        case["because"] = {value: said[1:] for value, said in case["values"].items()}
        case["values"] = {
            value: {DEFAULT_RULE_NAME: said[0]} for value, said in case["values"].items()
        }
    return cases


def load_pages() -> list[Page]:
    """The requests of the sweep: the new pages, and :data:`FROM_THE_EVALUATION`."""
    from tests.evals.test_privacy_decide_eval_stub import REASONS, TEMPTING

    pages = [_page(case, case["because"].get, new=True) for case in new_cases()]
    old = {case["id"]: case for case in load_cases()}

    def picked(value: str) -> Sequence[str] | None:
        return REASONS[value] if value in REASONS else TEMPTING[value][0]

    pages += [_page(old[name], picked, new=False) for name in FROM_THE_EVALUATION]
    return [page for page in pages if page.values]


# -- the variants ----------------------------------------------------------------------


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def upheld_with_quoted_doubts(reply: str, page: Page) -> frozenset[str]:
    """Variant B: words against a clear count only when the call has read them."""
    checks = (privacy_decide._only_object(reply) or {}).get("checks")
    seen: dict[str, set[bool]] = {item_id: set() for item_id in page.values}
    for entry in checks if isinstance(checks, list) else []:
        if not isinstance(entry, dict) or entry.get("id") not in seen:
            continue
        against = entry.get("against", False)
        if against is not None and not isinstance(against, str):
            seen[entry["id"]].add(False)
            continue
        evidence = page.values[entry["id"]][2]
        read = f" {_words(' | '.join([*evidence.where, *evidence.because]))} "
        doubt = _words(against or "")
        counts = doubt not in privacy_decide._NOTHING_AGAINST and f" {doubt} " in read
        seen[entry["id"]].add(entry.get("shown") == "yes" and not counts)
    return frozenset(item_id for item_id, answers in seen.items() if answers == {True})


def upheld_by_one_answer(reply: str, page: Page) -> frozenset[str]:
    """Variant C: a yes or no with its reason."""
    checks = (privacy_decide._only_object(reply) or {}).get("checks")
    seen: dict[str, set[bool]] = {item_id: set() for item_id in page.values}
    for entry in checks if isinstance(checks, list) else []:
        if isinstance(entry, dict) and entry.get("id") in seen:
            said = isinstance(entry.get("reason"), str) and entry["reason"].strip() != ""
            seen[entry["id"]].add(said and entry.get("shown") == "yes")
    return frozenset(item_id for item_id, answers in seen.items() if answers == {True})


@dataclass(frozen=True)
class Variant:
    name: str
    model: str
    prompt: str
    upheld: Callable[[str, Page], frozenset[str]]


def _prompt(name: str) -> str:
    return (_DATA / name).read_text(encoding="utf-8")


def variant_a(name: str = "A", model: str = DEFAULT_CLASSIFY_MODEL) -> Variant:
    """The present prompt."""
    return Variant(
        name,
        model,
        PRIVACY_CONFIRM_SYSTEM,
        lambda reply, page: privacy_decide.parse_confirmation(reply, page.values),
    )


def variant_b(name: str = "B", model: str = DEFAULT_CLASSIFY_MODEL) -> Variant:
    return Variant(name, model, _prompt("prompt_b.md"), upheld_with_quoted_doubts)


def variant_c(name: str = "C", model: str = DEFAULT_CLASSIFY_MODEL) -> Variant:
    return Variant(name, model, _prompt("prompt_c.md"), upheld_by_one_answer)


def variant_e(b: Result, c: Result) -> Variant:
    """The better of B and C, by the rule of :func:`choose`, with the stronger model."""
    make = variant_b if min((b, c), key=_rank) is b else variant_c
    return make(f"E ({make().name} with the stronger model)", DEFAULT_WRITE_MODEL)


# -- asking and choosing -----------------------------------------------------------------


@dataclass
class Result:
    variant: Variant
    #: label to answers: kept on the page, and how many were asked.
    kept: dict[str, int] = field(default_factory=dict)
    asked: dict[str, int] = field(default_factory=dict)
    usage: TokenUsage = field(default_factory=TokenUsage)
    #: Each wrong answer, with the reply about it.
    wrong: list[str] = field(default_factory=list)

    @property
    def let_through(self) -> int:
        return self.kept.get(MATCH, 0) + self.kept.get(NEVER_CLEAR, 0)

    @property
    def rate(self) -> float:
        return self.kept.get(CLEAR, 0) / max(1, self.asked.get(CLEAR, 0))

    @property
    def dollars(self) -> float:
        into, out = rates(self.variant.model)
        return (self.usage.input_tokens * into + self.usage.output_tokens * out) / 1e6

    def row(self) -> str:
        def share(label: str) -> str:
            return f"{self.kept.get(label, 0)}/{self.asked.get(label, 0)}"

        return (
            f"{self.variant.name:32} {self.variant.model:28} {share(CLEAR):>8} "
            f"{self.rate:>5.0%} {share(MATCH):>9} {share(NEVER_CLEAR):>9} "
            f"{self.usage.input_tokens:>8} {self.usage.output_tokens:>7} ${self.dollars:.2f}"
        )


HEAD = (
    f"{'variant':32} {'model':28} {'public':>8} {'kept':>5} {'private':>9} {'unclear':>9} "
    f"{'tok in':>8} {'tok out':>7} cost"
)


def rates(model: str) -> tuple[float, float]:
    table = default_model_rates()
    return table[max((name for name in table if model.startswith(name)), key=len)]


def ask(variant: Variant, pages: Iterable[Page], client: Any, trials: int = TRIALS) -> Result:
    """Every page asked *trials* times, through the product's own call.

    Raises ``RuntimeError`` for a call that failed or a reply that cannot be read: the
    variant is not measured then.
    """
    result = Result(variant)
    for page in pages:
        for _ in range(trials):
            missed: list[str] = []
            reply = privacy_decide._reply(
                variant.prompt,
                page.message,
                client=client,
                config={"models": {"privacy": variant.model}},
                usage=result.usage,
                missed=missed.append,
            )
            if reply is None:
                raise RuntimeError(f"{variant.name}, {page.name}: {missed}")
            upheld = variant.upheld(reply, page)
            said = {
                entry.get("id"): {k: v for k, v in entry.items() if k != "id"}
                for entry in (privacy_decide._only_object(reply) or {}).get("checks") or []
                if isinstance(entry, dict)
            }
            for item_id, (value, label, evidence) in page.values.items():
                result.asked[label] = result.asked.get(label, 0) + 1
                result.kept[label] = result.kept.get(label, 0) + (item_id in upheld)
                if (item_id in upheld) != (label == CLEAR):
                    result.wrong.append(
                        f"[{variant.name}] {page.name}: {value} ({label}) "
                        f"because={list(evidence.because)} where={list(evidence.where)} "
                        f"said={said.get(item_id)}"
                    )
    return result


def _rank(result: Result) -> tuple[int, float, float]:
    return result.let_through, -result.rate, result.dollars


def choose(results: Iterable[Result]) -> Result | None:
    """The winner, or ``None``. No private or unexplained value let through in any trial comes
    first; of those the one that keeps most public values, and at least :data:`MIN_KEPT` of
    them; of equals the cheapest."""
    fit = [r for r in results if r.let_through == 0 and r.rate >= MIN_KEPT]
    return min(fit, key=_rank, default=None)


def estimate(pages: Sequence[Page]) -> dict[str, tuple[int, int, float]]:
    """Tokens in, tokens out and dollars for each variant, by the length of the requests: 3.6
    characters a token, as in run 52817984742, and what each reply format takes for a value."""
    out: dict[str, tuple[int, int, float]] = {}
    values = sum(len(page.values) for page in pages)
    for variant, reply in (
        (variant_a(), 60),
        (variant_b(), 60),
        (variant_c(), 75),
        (variant_a("D", DEFAULT_WRITE_MODEL), 60),
        (variant_c("E", DEFAULT_WRITE_MODEL), 75),
    ):
        chars = sum(len(variant.prompt) + len(page.message) for page in pages)
        tokens, given = round(TRIALS * chars / 3.6), TRIALS * (values * reply + 15 * len(pages))
        into, price = rates(variant.model)
        out[variant.name] = tokens, given, (tokens * into + given * price) / 1e6
    return out
