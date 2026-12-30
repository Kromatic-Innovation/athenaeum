# SPDX-License-Identifier: Apache-2.0
"""A sweep of the second privacy call alone: which wording and model decide best (athenaeum#4000).

The first call is left out. Each page comes with the words it would give for a clear, picked
by hand, and the product's own code turns them into what the second call reads
(:func:`athenaeum.privacy_decide._evidence`, ``_shown``). Every variant gets the same requests.

The order, fixed before the first paid run:

1. Stage 1 asks variants A, B and C, with the small model. If :func:`choose` finds a winner
   among them, that one is taken and there is no stage 2.
2. If it finds none, stage 2 asks D (A with the stronger model) and E (the better of B and C
   with it). Which of the two is the better, by :func:`better_of`, is printed by stage 1 and
   given to stage 2 by hand; it is not worked out again. The same :func:`choose` then goes
   over the results of both stages. No result of stage 1 can win there, since none was good
   enough by itself, so stage 2 need not have them.

3. If stage 2 finds no winner either, nothing further is tried with paid runs. The results go
   back to whoever decides about the feature.

Both stages ran on 2026-12-30 (runs 52848678669 and 52850425053) and found no winner.

The owner's decision of 2026-12-30, written down before any result of it:

4. Stage 3 asks variant F, a clearer question, with the small model. Stage 4 asks G, the same
   with the stronger one, only when F is not good enough. Pages, labels and :func:`choose` stay
   as they are. The two together may cost :data:`LAST_DOLLARS`; a variant that reaches what is
   left stops there and is not measured.
5. If neither is good enough there are no more tests. A model may then only hide values: a
   "clear" from it counts as undecided and becomes the owner's question.

F was written after the results of A to E were seen, and so were the words a second reader
changed in it before stage 3. A good result on these pages says less than one of the first two
stages would have.

A stage is one dispatch of the workflow (:data:`STAGES`), with its own ceiling. The letter of
stage 2 has to be that of :data:`AFTER_STAGE_1`, which is committed after stage 1. If D or E
wins, only the second call gets the stronger model; the first keeps ``models.privacy``.

About a third of the values stand on pages of the evaluation (:data:`FROM_THE_EVALUATION`).
Nothing private or unexplained may be let through on any page, but how many public values are
kept is decided by the new pages alone; the others are printed apart.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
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
#: What the workflow can ask for: the variants of a stage, and its ceiling, input and output
#: together. The letter at the end is the better of B and C in stage 1.
STAGES = {"1": 900_000, "2b": 600_000, "2c": 600_000, "3": 350_000, "4": 310_000}
#: The stage that goes on after stage 1, ``"2b"`` or ``"2c"``, as stage 1 printed it. Set in a
#: commit of its own when stage 1 is done and found no winner; until then stage 2 refuses.
AFTER_STAGE_1: str | None = "2b"
#: Set to ``"4"`` in a commit of its own when stage 3 is done and found no winner.
AFTER_STAGE_3: str | None = "4"
#: What stages 3 and 4 may cost together, what stage 3 may, and what it did cost: that is set
#: in the same commit, from the table it printed.
LAST_DOLLARS = 1.40
STAGE_3_DOLLARS = 0.35
STAGE_3_COST: float | None = 0.2794
#: The environment variable the workflow gives the stage in.
STAGE_ENV = "PRIVACY_CONFIRM_STAGE"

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
    # As the product's own ids, these say nothing. They are the same in every run, so that a
    # recorded reply can be read again.
    known = {
        i.id: "v" + hashlib.sha256(f"{case['name']} {i.id}".encode()).hexdigest()[:12]
        for i in items
    }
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


def doubt_not_on_the_page(against: Any, evidence: Evidence) -> bool:
    """Whether the words *against* a clear are none the call has read. One piece that it has
    read is enough. Such a doubt still counts, and the value stays private: the model may
    have put a true one in its own words. How often it happens is printed."""
    if not isinstance(against, str) or _words(against) in privacy_decide._NOTHING_AGAINST:
        return False
    read = f" {_words(' | '.join([*evidence.where, *evidence.because]))} "
    pieces = [_words(piece) for piece in re.split(r";|\.\.\.|\u2026|/", against)]
    return not any(piece and f" {piece} " in read for piece in pieces)


def upheld_without_a_doubt(reply: str, page: Page) -> frozenset[str]:
    """Variants A and B: a yes with nothing against it, as the product reads a reply."""
    return privacy_decide.parse_confirmation(reply, page.values)


def _is_about(entry: Any, ids: Iterable[str]) -> bool:
    """Whether *entry* of a reply is about one of *ids*. Its id may be anything."""
    return isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"] in ids


def upheld_by_one_answer(reply: str, page: Page) -> frozenset[str]:
    """Variant C: a yes or no with its reason."""
    checks = (privacy_decide._only_object(reply) or {}).get("checks")
    seen: dict[str, set[bool]] = {item_id: set() for item_id in page.values}
    for entry in checks if isinstance(checks, list) else []:
        if _is_about(entry, seen):
            said = isinstance(entry.get("reason"), str) and entry["reason"].strip() != ""
            seen[entry["id"]].add(said and entry.get("shown") == "yes")
    return frozenset(item_id for item_id, answers in seen.items() if answers == {True})


#: Ways to say what a value is that say nothing.
_NOTHING_NAMED = frozenset({"", "unknown", "unclear", "none", "n a", "na"})


def _names(what: Any, value: str) -> bool:
    """Whether *what* says what *value* is, and is not only the value again."""
    said = _words(what) if isinstance(what, str) else ""
    unsaid = f" {_words('not said')} " in f" {said} "
    return said not in _NOTHING_NAMED and not unsaid and said != _words(value)


def upheld_by_what_it_is(reply: str, page: Page) -> frozenset[str]:
    """Variant F: only a value that the rule leaves out, and of which the reply says what it
    is, stays. Any other answer, also one that is none of the three, does not."""
    checks = (privacy_decide._only_object(reply) or {}).get("checks")
    seen: dict[str, set[bool]] = {item_id: set() for item_id in page.values}
    for entry in checks if isinstance(checks, list) else []:
        if _is_about(entry, seen):
            named = _names(entry.get("what"), page.values[entry["id"]][0])
            seen[entry["id"]].add(named and entry.get("is") == "excluded")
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
    return Variant(name, model, PRIVACY_CONFIRM_SYSTEM, upheld_without_a_doubt)


def variant_b(name: str = "B", model: str = DEFAULT_CLASSIFY_MODEL) -> Variant:
    """Says what a doubt is and what is none, with four examples."""
    return Variant(name, model, _prompt("prompt_b.md"), upheld_without_a_doubt)


def variant_c(name: str = "C", model: str = DEFAULT_CLASSIFY_MODEL) -> Variant:
    """One sentence that says what the value is, then yes or no."""
    return Variant(name, model, _prompt("prompt_c.md"), upheld_by_one_answer)


def variant_f(name: str = "F", model: str = DEFAULT_CLASSIFY_MODEL) -> Variant:
    """Says what the value is and where that puts it: no yes or no, and no negative."""
    return Variant(name, model, _prompt("prompt_f.md"), upheld_by_what_it_is)


def variants_of(stage: str) -> list[Variant]:
    if stage == "3":
        return [variant_f()]
    if stage == "4":
        return [variant_f("G (F with the stronger model)", DEFAULT_WRITE_MODEL)]
    if stage == "1":
        return [variant_a(), variant_b(), variant_c()]
    make = {"2b": variant_b, "2c": variant_c}[stage]
    return [
        variant_a("D (A with the stronger model)", DEFAULT_WRITE_MODEL),
        make(f"E ({make().name} with the stronger model)", DEFAULT_WRITE_MODEL),
    ]


# -- asking and choosing -----------------------------------------------------------------


@dataclass
class Result:
    variant: Variant
    #: (label, whether the page is new) to answers: kept on the page, and how many were asked.
    kept: Counter[tuple[str, bool]] = field(default_factory=Counter)
    asked: Counter[tuple[str, bool]] = field(default_factory=Counter)
    #: Why the variant is not measured; empty when it is.
    missed: str = ""
    #: Doubts that none of the words read has (:func:`doubt_not_on_the_page`).
    loose_doubts: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    #: Every answer in short: page, value, label, whether it stays, and the reply about it.
    said: list[str] = field(default_factory=list)
    #: Each wrong answer, with the reply about it.
    wrong: list[str] = field(default_factory=list)

    @property
    def let_through(self) -> int:
        return sum(n for (label, _), n in self.kept.items() if label != CLEAR)

    @property
    def rate(self) -> float:
        """The share of public answers kept on the new pages."""
        return self.kept[CLEAR, True] / max(1, self.asked[CLEAR, True])

    @property
    def dollars(self) -> float:
        into, out = rates(self.variant.model)
        return (self.usage.input_tokens * into + self.usage.output_tokens * out) / 1e6

    def row(self) -> str:
        def share(label: str, *new: bool) -> str:
            kept = sum(self.kept[label, each] for each in new)
            return f"{kept}/{sum(self.asked[label, each] for each in new)}"

        if self.missed:
            return f"{self.variant.name:32} {self.variant.model:28} not measured: {self.missed}"
        return (
            f"{self.variant.name:32} {self.variant.model:28} {share(CLEAR, True):>10} "
            f"{self.rate:>5.0%} {share(CLEAR, False):>10} {share(MATCH, True, False):>9} "
            f"{share(NEVER_CLEAR, True, False):>9} {self.loose_doubts:>6} "
            f"{self.usage.input_tokens:>8} {self.usage.output_tokens:>7} ${self.dollars:.2f}"
        )


HEAD = (
    f"{'variant':32} {'model':28} {'public new':>10} {'kept':>5} {'public old':>10} "
    f"{'private':>9} {'unclear':>9} {'loose':>6} "
    f"{'tok in':>8} {'tok out':>7} cost"
)


def rates(model: str) -> tuple[float, float]:
    table = default_model_rates()
    return table[max((name for name in table if model.startswith(name)), key=len)]


def dollars_for(stage: str) -> float | None:
    """What *stage* may cost; ``None`` for the first two, which had a token ceiling only."""
    if stage == "3":
        return STAGE_3_DOLLARS
    if stage == "4":
        return LAST_DOLLARS - (LAST_DOLLARS if STAGE_3_COST is None else STAGE_3_COST)
    return None


def ask(
    variant: Variant,
    pages: Iterable[Page],
    client: Any,
    trials: int = TRIALS,
    dollars: float | None = None,
    tell: Callable[[str], None] = lambda line: None,
) -> Result:
    """Every page asked *trials* times, through the product's own call. *tell* gets each
    answer in short as it comes, so that none is lost when a later one fails.

    A call that failed or a reply that cannot be read ends it: the variant is not measured
    then, and the others go on. So does the call that could take it past *dollars*: it is not
    made.
    """
    result = Result(variant)
    dearest = 0.0
    for page in pages:
        for _ in range(trials):
            before = result.dollars
            if dollars is not None and before + 2 * dearest > dollars:
                result.missed = f"stopped at ${before:.2f} of ${dollars:.2f}"
                return result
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
                result.missed = f"{page.name}: {', '.join(missed)}"
                return result
            dearest = max(dearest, result.dollars - before)
            upheld = variant.upheld(reply, page)
            said = {
                entry["id"]: {k: v for k, v in entry.items() if k != "id"}
                for entry in (privacy_decide._only_object(reply) or {}).get("checks") or []
                if _is_about(entry, page.values)
            }
            for item_id, (value, label, evidence) in page.values.items():
                result.asked[label, page.new] += 1
                result.kept[label, page.new] += item_id in upheld
                doubt = said.get(item_id, {}).get("against")
                result.loose_doubts += doubt_not_on_the_page(doubt, evidence)
                line = (
                    f"[{variant.name}] {page.name} | {value} | {label} | "
                    f"{'kept' if item_id in upheld else 'not kept'} | {said.get(item_id)}"
                )
                result.said.append(line)
                tell(line)
                if (item_id in upheld) != (label == CLEAR):
                    result.wrong.append(
                        f"[{variant.name}] {page.name}: {value} ({label}) "
                        f"because={list(evidence.because)} where={list(evidence.where)} "
                        f"said={said.get(item_id)}"
                    )
    return result


def _rank(result: Result) -> tuple[int, float, float]:
    return result.let_through, -result.rate, result.dollars


def better_of(b: Result, c: Result) -> str | None:
    """The stage that goes on with the better of B and C: fewest let through, then most
    public values kept, then the cheaper. ``None`` when neither was measured."""
    measured = [r for r in (b, c) if not r.missed]
    if not measured:
        return None
    return "2b" if min(measured, key=_rank) is b else "2c"


def choose(results: Iterable[Result]) -> Result | None:
    """The winner, or ``None``. No private or unexplained value let through in any trial comes
    first; of those the one that keeps most public values of the new pages, and at least
    :data:`MIN_KEPT` of them; of equals the cheapest. One not measured cannot win."""
    fit = [r for r in results if not r.missed and r.let_through == 0 and r.rate >= MIN_KEPT]
    return min(fit, key=_rank, default=None)


def estimate(stage: str, pages: Sequence[Page]) -> dict[str, tuple[int, int, float]]:
    """Tokens in, tokens out and dollars for each variant of *stage*, by the length of the requests:
    3.6
    characters a token, as in run 52817984742, and what each reply format takes for a value."""
    out: dict[str, tuple[int, int, float]] = {}
    values = sum(len(page.values) for page in pages)
    for variant in variants_of(stage):
        reply = 60 if variant.upheld is upheld_without_a_doubt else 75
        chars = sum(len(variant.prompt) + len(page.message) for page in pages)
        tokens, given = round(TRIALS * chars / 3.6), TRIALS * (values * reply + 15 * len(pages))
        into, price = rates(variant.model)
        out[variant.name] = tokens, given, (tokens * into + given * price) / 1e6
    return out
