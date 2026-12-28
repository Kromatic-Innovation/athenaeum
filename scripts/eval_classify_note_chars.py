#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compare how far the classifier reads a long note: 4,000 or 12,000 characters (athenaeum#4308).

Run by hand before raising ``librarian.classify_note_chars``. Every note is
invented. Each case goes through the two classify calls the librarian can make
for a note, at both settings, several times.

Without ``--run`` it makes no call: it prints the requests it would send and what
they are expected to cost. With ``--run`` it sends them, stops before a request
that could pass ``--max-usd``, prints a table and one line per rule, and exits 1
when a rule fails and 3 when it stopped early.

The rules, for the higher setting:

- a new thing at every tried position is named in most trials;
- the thing at the start of the note is named no less often than at 4,000;
- facts about known people late in a note reach the right person in most trials;
- the build log names nothing, and the call with passing mentions no more than at 4,000;
- no answer is still cut off after the retry with more room.

Usage::

    export ATHENAEUM_CACHE_DIR=/tmp/eval/cache ATHENAEUM_SPEND_LEDGER=/tmp/eval/spend.jsonl
    python scripts/eval_classify_note_chars.py                 # the estimate
    ANTHROPIC_API_KEY=... python scripts/eval_classify_note_chars.py --run --out result.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from athenaeum import tiers  # noqa: E402
from athenaeum.models import RawFile, TokenUsage, cost_for_token_bucket  # noqa: E402

ARMS = (4000, 12000)
POSITIONS = (1000, 5000, 8000, 11000)
#: What an answer is taken to cost when none has been seen, in tokens.
EXPECTED_ANSWER_TOKENS = 500
#: English prose and JSON run to about four characters a token; three is on the safe side.
CHARS_PER_TOKEN = 3
TYPES = ["person", "company", "project", "concept", "reference"]
TOPICS = (
    "the travel budget", "the intern rota", "the style guide", "the review format",
    "the office plants", "the expense tool", "the holiday rota", "the meeting room",
    "the shared calendar", "the print order", "the parking spaces", "the coffee supply",
)  # fmt: skip
REMARKS = (
    "Nothing is settled on this yet, and we come back to it once everyone has read it.",
    "Two people had questions, neither urgent, and both will write them down.",
    "We agreed to leave it as it is for now and look again next month.",
    "There was a short discussion, no decision, and nobody took an action.",
)
EARLY = (
    "Marrowgate Ledger is the new bookkeeping service for the workshop programme. It "
    "replaces the shared spreadsheet, went live on 3 March, and is run by the finance team."
)
LATE = (
    "Thornhollow Harbour is a new project to rebuild the booking site. It starts on 4 May, "
    "has a budget of 40,000 euros, and must be finished before the autumn workshops."
)


@dataclass
class Case:
    name: str
    note: str
    early: str = ""
    late: str = ""
    #: ``(uid, name, words one of which the claim must have, words it must not have)``
    people: list[tuple[str, str, list[str], list[str]]] = field(default_factory=list)
    nothing: bool = False
    matched: list[str] = field(default_factory=list)
    wanted: list[str] = field(default_factory=list)


def call_note(inserts: dict[int, str], length: int = 14000) -> str:
    """Minutes of a dull call of *length* characters, with *inserts* at their positions."""
    text, turn, waiting = "Minutes of the weekly staff call.\n\n", 0, dict(sorted(inserts.items()))
    while len(text) < length:
        for at in [at for at in waiting if at <= len(text)]:
            text += waiting.pop(at) + "\n\n"
        topic = TOPICS[turn % len(TOPICS)]
        text += f"{turn + 1}. Next, {topic}. {REMARKS[(turn * 5 + turn // 4) % len(REMARKS)]}\n\n"
        turn += 1
    return text


def cases() -> list[Case]:
    found = [
        Case(f"new-thing-at-{at}", call_note({100: EARLY, at: LATE}), "Marrowgate", "Thornhollow")
        for at in POSITIONS
    ]
    found.append(
        Case(
            "two-people-late",
            call_note(
                {
                    100: "Present: Quillon Vastrade and Mirela Okonvar.",
                    9000: "Quillon Vastrade takes over as treasurer on 1 May.",
                    9100: "Mirela Okonvar moves to the Lisbon office in June.",
                }
            ),
            people=[
                ("zq000001", "Quillon Vastrade", ["treasurer"], ["lisbon"]),
                ("zq000002", "Mirela Okonvar", ["lisbon"], ["treasurer"]),
            ],
        )
    )
    log = "\n".join(
        f"[{n // 60:02d}:{n % 60:02d}] step {n}: compile unit_{n}.c ... ok ({n * 7 % 90} ms)"
        for n in range(1, 320)
    )
    found.append(Case("build-log", f"Build output\n\n{log}\n", nothing=True))
    passing = {
        at: f"{who} joined for a minute to say hello and left again."
        for at, who in ((1500, "Tobin Wexcombe"), (6000, "Isolde Farrant"), (10000, "Bram Tellisk"))
    }
    found.append(Case("passing-mentions", call_note(passing), nothing=True))
    data = REPO_ROOT / "tests" / "evals" / "data" / "classify" / "cases.yaml"
    for case in yaml.safe_load(data.read_text(encoding="utf-8")):
        found.append(
            Case(
                f"short-{case['id']}",
                case["content"],
                matched=list(case["matched_names"]),
                wanted=list(case["expected"].get("must_include_name_substrings", [])),
            )
        )
    return found


class StoppedError(BaseException):
    """The next request could pass the money limit. Not an ``Exception``: nothing may retry it."""


class Meter:
    """The client the classifier is given: counts, and refuses past the limit."""

    def __init__(self, inner: Any, max_usd: float) -> None:
        self.inner, self.max_usd = inner, max_usd
        self.usd = 0.0
        self.calls = 0
        self.cut_off = 0
        self.messages = SimpleNamespace(create=self.create)

    def _cost(self, model: str, sent: int, answered: int) -> float:
        return cost_for_token_bucket(model, {"input": sent, "output": answered})

    def create(self, **params: Any) -> Any:
        model = str(params["model"])
        sent = len(json.dumps([params.get("system"), params["messages"]])) // CHARS_PER_TOKEN
        if self.inner is None:
            self.calls += 1
            self.usd += self._cost(model, sent, EXPECTED_ANSWER_TOKENS)
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="[]")],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=sent, output_tokens=0),
            )
        most = self._cost(model, sent, int(params["max_tokens"]))
        if self.usd + most > self.max_usd:
            raise StoppedError(f"${self.usd:.3f} spent; the next request could cost ${most:.3f}")
        response = self.inner.messages.create(**params)
        self.calls += 1
        self.usd += self._cost(model, response.usage.input_tokens, response.usage.output_tokens)
        self.cut_off += response.stop_reason == "max_tokens"
        return response


def classify(case: Case, arm: int, client: Any) -> tuple[list[str], dict[str, str], bool]:
    """``(names of new things, claims by uid, could be read)`` as the librarian gets them."""
    config = {"librarian": {"classify_note_chars": arm}}
    raw = RawFile(path=Path("note.md"), source="sessions", timestamp="", uuid8="", reader=None)
    raw._content = case.note
    people = [{"uid": u, "name": n, "description": "A colleague."} for u, n, _w, _f in case.people]
    stats = tiers.Tier2ParseStats()
    given: dict[str, Any] = {
        "store": None,
        "usage": TokenUsage(),
        "config": config,
        "stats": stats,
        "location": None,
        "relevance_policy": None,
    }
    lists = (case.matched, TYPES, ["active"], ["internal"])
    found = tiers.tier2_classify(raw, *lists, client, person_candidates=people or None, **given)
    if people:
        late, _left = tiers.late_person_claims(raw, people, {}, *lists, client, **given)
        found = tiers.join_claims(found, late)
    names = [c.name for c in found if not c.from_person_hint]
    claims = {str(c.existing_uid): c.observations.lower() for c in found if c.from_person_hint}
    return names, claims, not (stats.degraded or stats.truncated)


def has(names: list[str], word: str) -> bool:
    return any(word.lower() in name.lower() for name in names)


def score(case: Case, names: list[str], claims: dict[str, str]) -> dict[str, bool]:
    """What one trial got right, by what is looked at."""
    got: dict[str, bool] = {}
    if case.early:
        got["early"] = has(names, case.early)
    if case.late:
        got["late"] = has(names, case.late)
    if case.people:
        got["people"] = all(
            any(re.search(rf"\b{w}\b", claims.get(uid, "")) for w in words)
            and not any(re.search(rf"\b{w}\b", claims.get(uid, "")) for w in forbidden)
            for uid, _name, words, forbidden in case.people
        )
    if case.nothing:
        got["nothing"] = not names
    if case.name.startswith("short-"):
        got["short"] = all(has(names, word) for word in case.wanted)
    return got


def rules(rows: list[dict[str, Any]], trials: int) -> list[tuple[bool, str]]:
    """Whether the higher setting may be used, rule by rule."""
    low, high = ARMS

    def right(arm: int, what: str, name: str = "") -> int:
        return sum(bool(r["got"].get(what)) for r in rows if r["arm"] == arm and name in r["case"])

    most = trials // 2 + 1
    out = []
    for at in POSITIONS:
        n = right(high, "late", f"new-thing-at-{at}")
        out.append((n >= most, f"new thing at {at}: named in {n} of {trials} at {high}"))
    a, b = right(low, "early"), right(high, "early")
    out.append((b >= a, f"thing at the start: named {b} times at {high}, {a} at {low}"))
    n = right(high, "people")
    out.append((n >= most, f"two people late: right in {n} of {trials} at {high}"))
    n = right(high, "nothing", "build-log")
    out.append((n == trials, f"build log: nothing named in {n} of {trials} at {high}"))
    a, b = (right(arm, "nothing", "passing-mentions") for arm in ARMS)
    out.append((b >= a, f"passing mentions: nothing named {b} times at {high}, {a} at {low}"))
    n = sum(not r["readable"] for r in rows if r["arm"] == high)
    out.append((n == 0, f"answers that could not be read at {high}: {n}"))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--run", action="store_true", help="send the requests (costs money)")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=1.0)
    parser.add_argument("--out", type=Path, help="write every trial here as JSON")
    args = parser.parse_args(argv)
    for name in ("ATHENAEUM_CACHE_DIR", "ATHENAEUM_SPEND_LEDGER"):
        real = Path.home() / ".cache" / "athenaeum"
        value = os.environ.get(name, "")
        if not value or Path(value).expanduser().resolve().is_relative_to(real.resolve()):
            parser.error(f"set {name} to a folder of your own, not {real}")
    inner = None
    if args.run:
        from tests.evals.harness import build_live_client

        inner = build_live_client()
    meter = Meter(inner, args.max_usd)
    rows: list[dict[str, Any]] = []
    spent: dict[int, float] = {}
    stopped = ""
    try:
        for trial in range(args.trials):
            for case in cases():
                for arm in ARMS:
                    before, calls, cut = meter.usd, meter.calls, meter.cut_off
                    names, claims, readable = classify(case, arm, meter)
                    spent[arm] = spent.get(arm, 0.0) + meter.usd - before
                    rows.append(
                        {
                            "case": case.name, "arm": arm, "trial": trial, "names": names,
                            "claims": claims, "readable": readable,
                            "got": score(case, names, claims),
                            "calls": meter.calls - calls, "cut_off": meter.cut_off - cut,
                            "usd": round(meter.usd - before, 5),
                        }
                    )  # fmt: skip
    except StoppedError as exc:
        stopped = str(exc)
    if args.out and args.run:
        args.out.write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    cost = ", ".join(f"${usd:.3f} at {arm}" for arm, usd in sorted(spent.items()))
    if not args.run:
        print(f"Would send {meter.calls} requests, about ${meter.usd:.2f} ({cost}).")
        print("Nothing was sent. Add --run to send them.")
        return 0
    print(f"{meter.calls} requests, ${meter.usd:.3f} ({cost}); {meter.cut_off} answers cut off.")
    for name in dict.fromkeys(r["case"] for r in rows):
        cells = []
        for arm in ARMS:
            mine = [r for r in rows if r["case"] == name and r["arm"] == arm]
            looked = dict.fromkeys(what for r in mine for what in r["got"])
            cells += [f"{w} {sum(r['got'][w] for r in mine)}/{len(mine)} at {arm}" for w in looked]
        print(f"  {name}: {'; '.join(cells)}")
    if stopped:
        print(f"Stopped at the money limit: {stopped}. The rules were not checked.")
        return 3
    checked = rules(rows, args.trials)
    for passed, text in checked:
        print(f"{'ok  ' if passed else 'FAIL'} {text}")
    return 0 if all(passed for passed, _text in checked) else 1


if __name__ == "__main__":
    sys.exit(main())
