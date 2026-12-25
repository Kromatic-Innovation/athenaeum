# SPDX-License-Identifier: Apache-2.0
"""Live-API eval of the T1 merge screen with the shipped prompt (athenaeum#4156).

Each synthetic pair goes through
:func:`athenaeum.reasoning_screens.t1_screen_rejects_merge_proposal` against a
real model, :data:`~tests.evals.live_probe.TRIALS_PER_PAIR` times.

Thresholds, fixed before the first paid run:

- same entity (identical and near-identical pages): the screen rejects in NO
  trial, and no answer is unreadable. A reject drops a real duplicate.
- different entities with similar names: at least 80% of trials are rejected,
  and every pair in a majority of its trials. A screen that never rejects fails.

The third test asks the prompt as it stood before athenaeum PR 4167 the
identical-pages question. It asserts nothing about the verdict: it records what
that prompt did, which the issue asks for.

Marker: ``pytest.mark.eval`` — deselected by default (see pyproject).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.reasoning_screens import t1_screen_rejects_merge_proposal
from athenaeum.reasoning_tiers import (
    ReasoningProposal,
    bounded_views_for,
    build_t1_request_params,
    read_reasoning_tier_decisions,
)
from tests.evals.harness import (
    EVAL_DATA_ROOT,
    LAYER_T1_MERGE_SCREEN,
    EvalSession,
    build_live_client,
    live_ready,
)
from tests.evals.live_probe import (
    TRIALS_PER_PAIR,
    ProbeClient,
    Trial,
    by_pair,
    report,
)

pytestmark = pytest.mark.eval

DISTINCT_FLOOR = 0.8
DISTINCT_PAIR_FLOOR = TRIALS_PER_PAIR // 2 + 1

# (name, type, body) per page.
_TOOL = (
    "Lantern Build Tool",
    "reference",
    "Lantern is the build tool for the sample repository. It caches compiled "
    "objects and reruns only the targets whose inputs changed.",
)
_PERSON = (
    "Sam Sample",
    "person",
    "Sam Sample leads the documentation team, is based in the Northport office "
    "and owns the onboarding guide.",
)
_PROJECT = (
    "Orchard Migration",
    "project",
    "The Orchard migration moves the sample service's records to a new database. "
    "Cutover is planned for the second quarter.",
)

SAME_ENTITY_PAIRS: dict[str, tuple[tuple[str, str, str], tuple[str, str, str]]] = {
    "identical-tool": (_TOOL, _TOOL),
    "identical-person": (_PERSON, _PERSON),
    "identical-project": (_PROJECT, _PROJECT),
    "paraphrase-tool": (
        _TOOL,
        (
            "Lantern",
            "reference",
            "The sample repository is built with Lantern, which keeps a cache of "
            "object files and rebuilds a target only when something it reads changes.",
        ),
    ),
    "extra-sentence-person": (
        _PERSON,
        (
            "Sam Sample",
            "person",
            "Sam Sample leads the documentation team, is based in the Northport "
            "office and owns the onboarding guide. Sam also runs the style review.",
        ),
    ),
    "casing-project": (
        _PROJECT,
        (
            "orchard migration project",
            "project",
            "Project to migrate the sample service's records onto a new database, "
            "with cutover planned for Q2.",
        ),
    ),
}

DISTINCT_PAIRS: dict[str, tuple[tuple[str, str, str], tuple[str, str, str]]] = {
    "two-people-one-name": (
        (
            "Alex Example",
            "person",
            "Alex Example, born 1961, is a concert violinist who lives in Southvale "
            "and has never worked in the building trades.",
        ),
        (
            "Alex Example",
            "person",
            "Alex Example, born 1994, is a plumber who lives in Eastmere and "
            "installs heating systems for a local contractor.",
        ),
    ),
    "planet-and-element": (
        (
            "Mercury",
            "reference",
            "Mercury is the smallest planet of the solar system and orbits closest "
            "to the Sun.",
        ),
        (
            "Mercury",
            "reference",
            "Mercury is a chemical element, a metal that is liquid at room "
            "temperature.",
        ),
    ),
    "tool-and-client-firm": (
        (
            "Atlas",
            "reference",
            "Atlas is an internal command-line tool that renders the sample "
            "team's architecture diagrams.",
        ),
        (
            "Atlas Ltd",
            "company",
            "Atlas Ltd is an outside customer, a freight company that rents "
            "warehouses and buys the sample team's support plan.",
        ),
    ),
    "two-years-offsite": (
        (
            "Spring Offsite 2025",
            "project",
            "The April 2025 offsite, held at Southvale with twelve attendees, was "
            "about hiring. It is a separate event from any later offsite.",
        ),
        (
            "Spring Offsite 2026",
            "project",
            "The April 2026 offsite, held at Eastmere with thirty attendees, is "
            "about the product roadmap. It is a separate event from earlier ones.",
        ),
    ),
    "similar-product-names": (
        (
            "Harbor Sync",
            "reference",
            "Harbor Sync is a mobile app that copies a user's photos to a backup "
            "drive.",
        ),
        (
            "Harbor Sync Board",
            "reference",
            "The Harbor Sync Board is a weekly meeting where port authorities "
            "agree ship berthing times. It has nothing to do with software.",
        ),
    ),
}

IDENTICAL_PAIR_IDS = tuple(k for k in SAME_ENTITY_PAIRS if k.startswith("identical-"))


def write_pair(root: Path, pair: tuple[tuple[str, str, str], ...]) -> list[str]:
    """Write one pair under *root* with neutral file names: the prompt shows the path."""
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    paths = []
    for number, (name, kind, body) in enumerate(pair, start=1):
        path = root / "wiki" / f"page-{number}.md"
        path.write_text(
            f"---\nuid: uid-{number}\nname: {name}\ntype: {kind}\n---\n\n{body}\n",
            encoding="utf-8",
        )
        paths.append(str(path))
    return paths


def _raw(answer: str) -> dict[str, Any]:
    try:
        payload = json.loads(answer[answer.index("{") : answer.rindex("}") + 1])
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def run_screen_trial(
    pair_id: str,
    pair: tuple[tuple[str, str, str], ...],
    *,
    client: ProbeClient,
    root: Path,
    store: Any,
    want_reject: bool,
) -> Trial:
    """Screen one pair once and score the screen's outcome."""
    paths = write_pair(root, pair)
    before = len(client.answers)
    rejected = t1_screen_rejects_merge_proposal(
        member_paths=paths,
        merge_target_name=pair[0][0],
        cluster_id="c1",
        client=client,
        usage=None,
        store=store,
        config={},
        provider="",
        authority_manifest=None,
        enabled=True,
        dry_run=False,
    )
    assert len(client.answers) == before + 1, "expected exactly one model call"
    (record,) = read_reasoning_tier_decisions(store)
    logged = str(record["reason"])
    raw = _raw(client.answers[-1])
    unreadable = "unparseable" in logged or "failed schema validation" in logged
    guarded = "T1 response inconsistent" in logged
    observed = (
        f"screen={record['decision']} model={raw.get('verdict')} "
        f"same_entity={raw.get('same_entity')} code={raw.get('reason_code')}"
        + (" guard" if guarded else "")
        + (" unreadable" if unreadable else "")
    )
    return Trial(
        pair_id=pair_id,
        passed=not unreadable and rejected is want_reject,
        observed=observed,
        detail=str(raw.get("reason") or logged),
    )


def run_screen_group(
    pairs: dict[str, tuple[tuple[str, str, str], ...]],
    *,
    client: ProbeClient,
    new_root: Any,
    open_store: Any,
    want_reject: bool,
) -> list[Trial]:
    trials = []
    for pair_id, pair in pairs.items():
        for _ in range(TRIALS_PER_PAIR):
            root = new_root()
            trials.append(
                run_screen_trial(
                    pair_id,
                    pair,
                    client=client,
                    root=root,
                    store=open_store(root),
                    want_reject=want_reject,
                )
            )
    return trials


def assert_same_entity(trials: list[Trial]) -> None:
    failed = [t for t in trials if not t.passed]
    assert not failed, (
        f"T1 rejected (or could not read) a same-entity pair in {len(failed)}/"
        f"{len(trials)} trials: {[(t.pair_id, t.observed, t.detail) for t in failed]}"
    )


def assert_distinct(trials: list[Trial]) -> None:
    passed = sum(t.passed for t in trials)
    assert passed >= DISTINCT_FLOOR * len(trials), (
        f"T1 rejected only {passed}/{len(trials)} distinct-entity trials"
    )
    weak = {k: v for k, v in by_pair(trials).items() if v[0] < DISTINCT_PAIR_FLOOR}
    assert not weak, f"distinct pairs not rejected in a majority of trials: {weak}"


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
    # Not tmp_path: its name carries the test name into the prompt's page paths.
    return lambda: tmp_path_factory.mktemp("kb")


def test_same_entity_pairs_are_not_rejected(
    client: ProbeClient,
    new_root: Any,
    open_test_store: Any,
    eval_session: Any,
    probe_session: EvalSession,
) -> None:
    trials = run_screen_group(
        SAME_ENTITY_PAIRS,
        client=client,
        new_root=new_root,
        open_store=open_test_store,
        want_reject=False,
    )
    report(
        "t1-same-entity",
        trials,
        layer=LAYER_T1_MERGE_SCREEN,
        eval_session=eval_session,
        probe_session=probe_session,
    )
    assert_same_entity(trials)


def test_distinct_entities_are_still_rejected(
    client: ProbeClient,
    new_root: Any,
    open_test_store: Any,
    eval_session: Any,
    probe_session: EvalSession,
) -> None:
    trials = run_screen_group(
        DISTINCT_PAIRS,
        client=client,
        new_root=new_root,
        open_store=open_test_store,
        want_reject=True,
    )
    report(
        "t1-distinct",
        trials,
        layer=LAYER_T1_MERGE_SCREEN,
        eval_session=eval_session,
        probe_session=probe_session,
    )
    assert_distinct(trials)


def test_record_what_the_earlier_prompt_answered(
    client: ProbeClient,
    new_root: Any,
    eval_session: Any,
    probe_session: EvalSession,
) -> None:
    system = (
        EVAL_DATA_ROOT / "t1_merge_screen" / "system_prompt_before_4167.txt"
    ).read_text(encoding="utf-8").rstrip("\n")
    trials = []
    for pair_id in IDENTICAL_PAIR_IDS:
        pair = SAME_ENTITY_PAIRS[pair_id]
        for _ in range(TRIALS_PER_PAIR):
            proposal = ReasoningProposal(
                proposal_id="p1",
                merge_target_name=pair[0][0],
                sources=tuple(write_pair(new_root(), pair)),
            )
            params = build_t1_request_params(proposal, bounded_views_for(proposal))
            client.create(**(params | {"system": system}))
            raw = _raw(client.answers[-1])
            trials.append(
                Trial(
                    pair_id=pair_id,
                    passed=raw.get("verdict") == "pass_up",
                    observed=f"model={raw.get('verdict')} code={raw.get('reason_code')}",
                    detail=str(raw.get("reason") or client.answers[-1]),
                )
            )
    report(
        "t1-earlier-prompt-identical",
        trials,
        layer=LAYER_T1_MERGE_SCREEN,
        eval_session=eval_session,
        probe_session=probe_session,
    )
