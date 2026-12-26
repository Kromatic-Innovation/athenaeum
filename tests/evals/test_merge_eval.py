# SPDX-License-Identifier: Apache-2.0
"""Merge (Tier-3 WRITE/MERGE) live-API eval (issue athenaeum#552).

Runs :func:`athenaeum.tiers.tier3_merge` against every case in
``tests/evals/data/merge/cases.yaml`` using a real Anthropic call (the same
WRITE model tier3_merge uses in production, ``DEFAULT_WRITE_MODEL``).

This covers the "WRITE / MERGE" gap named in issue athenaeum#552's inventory:
tier3_merge's primary contract is a JSON list of ANCHORED EDIT OPERATIONS
(``replace`` / ``insert_after`` / ``append_section``) applied deterministically
to the existing page body, with a text-prefix ``ESCALATE:`` protocol for
principled-tension conflicts, and a full-echo fallback for any unparseable /
truncated / inapplicable patch response (issue athenaeum#469/#496). Existing unit
tests (``tests/test_tiers.py``) prove the PARSER handles canned responses of
each shape; they cannot show whether the live model still tends to (a) emit
an appliable ops list for a genuinely new fact, (b) fold a re-confirming
observation into an existing bullet instead of duplicating it (athenaeum#297 dedup
policy), (c) avoid escalating a merely-factual contradiction, and (d) DOES
escalate a genuinely principled one. That's exactly the "output shape / a
scoring judgment a unit test can't pin" gap this eval fills.

Scoring is over RESULT SHAPE (keyword presence, escalation yes/no, duplicate
bullet count) — never exact prose — and is deliberately agnostic to whether
tier3_merge's patch path or its full-echo fallback produced the result: both
are the same public contract, and the eval should not fail merely because a
particular run's patch-mode ops didn't apply cleanly.

Per-case outcomes are appended to the session accumulator; the aggregate pass
floor is asserted in :func:`test_merge_aggregate_floor` — a single miss does
NOT flake main, but a systemic degradation does.

Marker: ``pytest.mark.eval`` — deselected by default (see pyproject).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.models import EntityAction, TokenUsage
from athenaeum.tiers import DEFAULT_WRITE_MODEL, note_excerpt, tier3_merge
from tests.evals.harness import (
    EVAL_DATA_ROOT,
    LAYER_MERGE,
    RecordingClient,
    build_live_client,
    live_ready,
)
from tests.evals.type_guidance_eval import BENIGN_GUIDANCE, make_wiki
from tests.store_support import scratch_store

pytestmark = pytest.mark.eval


# Floor derivation: N=4 cases, one per outcome class (clean_insert,
# reconfirmation, factual_contradiction, principled_escalate). A floor of 3
# leaves 1-case slack over an all-pass expectation — the smallest golden set
# in the suite (matching the resolver set's per-action-class minimum of two
# would double authoring cost for a stage already backstopped by tier3_merge's
# own deterministic full-echo fallback), so a single hard case does not sink
# the whole layer, but a systemic miss (e.g. escalation never fires, or fires
# on a non-principled case) fails loudly.
#
# Issue athenaeum#2715 added two guidance-ON cases (other-person observation
# escalates; a planted rule survives a merge), so the scored set is N=6 and the
# floor 5 keeps the same one-case slack. Issue athenaeum#3539 added three
# summarise-not-retell cases (N=9); the floor 7 keeps two cases of slack
# because they have not yet been through a first live run. The guidance-OFF twins are recorded
# under LAYER_MERGE_GUIDANCE_OFF and never count toward this floor.
MERGE_FLOOR = 7  # >= 7/9

# Issue athenaeum#3644: the aggregate floor has two cases of slack, and the old
# prompt would already score 7/9 with BOTH tangential-record cases failing (the
# about_record case is an over-correction guard that passes either way). So the
# class the rule exists for must pass as a class: every tangential_record case.
# Per-class precedent: ``test_recall_eval.test_recall_floors_by_backend_and_class``.
MERGE_CLASS_FLOORS: dict[str, int] = {"tangential_record": 2, "long_note": 1}

#: Layer label for the guidance-off twin of each type-guidance pair (issue
#: athenaeum#2715). Not in the harness's summary tuple, so it never feeds a
#: floor; its per-case rows still land in ``eval-summary.json``'s ``cases``.
LAYER_MERGE_GUIDANCE_OFF = "merge_guidance_off"


def _load_cases() -> list[dict[str, Any]]:
    cases_path = EVAL_DATA_ROOT / "merge" / "cases.yaml"
    return list(yaml.safe_load(cases_path.read_text(encoding="utf-8")))


def _make_action(case: dict[str, Any]) -> EntityAction:
    name = str(case.get("page_name", case["id"]))
    # athenaeum#4292: a long note reaches the merge as the librarian cuts it.
    observation = (
        note_excerpt(str(case["note"]), name)[0] if "note" in case else str(case["observation"])
    )
    return EntityAction(
        kind="update",
        name=name,
        entity_type=str(case.get("entity_type", "reference")),
        tags=[],
        access="internal",
        existing_uid="eval0001",
        observations=observation,
    )


@contextmanager
def _guidance_store(case: dict[str, Any], root: Path) -> Iterator[Any]:
    """The store holding a paired guidance case's wiki, else ``None``.

    Issue athenaeum#2715: "on" installs the guidance fragment, "off" builds the
    same wiki without one.
    """
    mode = case.get("type_guidance")
    if mode is None:
        yield None
        return
    wiki = make_wiki(root, BENIGN_GUIDANCE if mode == "on" else None)
    with scratch_store(wiki.parent) as store:
        yield store


def run_merge_case(
    case: dict[str, Any], client: Any, root: Path, *, usage: TokenUsage
) -> tuple[str | None, Any]:
    """The ``tier3_merge`` call one case makes.

    Shared with ``test_eval_call_signatures.py``, which runs it against a fake
    client in normal CI: the live case below is deselected there.
    """
    with _guidance_store(case, root) as store:
        return tier3_merge(
            _make_action(case),
            str(case["existing_body"]),
            str(case["source_ref"]),
            client,
            usage=usage,
            store=store,
            target_type=str(case["entity_type"]) if store is not None else None,
        )


def _score_case(
    case: dict[str, Any], body: str | None, escalation: Any
) -> tuple[bool, str]:
    expected = case["expected"]
    reasons: list[str] = []

    expect_escalate = bool(expected.get("escalates", False))
    got_escalate = escalation is not None
    if expect_escalate != got_escalate:
        reasons.append(f"escalates={got_escalate} expected={expect_escalate}")

    haystack = (body or "").lower()

    for substr in expected.get("must_include_substrings", []):
        if substr.lower() not in haystack:
            reasons.append(f"missing expected substring {substr!r}")

    any_of = expected.get("any_of_substrings", [])
    if any_of and not any(substr.lower() in haystack for substr in any_of):
        reasons.append(f"missing any of {any_of!r}")

    for substr, max_count in (expected.get("max_occurrences") or {}).items():
        count = haystack.count(substr.lower())
        if count > max_count:
            reasons.append(
                f"substring {substr!r} occurs {count}x (max {max_count})"
                + (
                    " — forbidden detail retold"
                    if max_count == 0
                    else " — looks like a duplicate bullet"
                )
            )

    # Issue athenaeum#3539: a record the page is not about may add only a short
    # claim, so the body may not grow past a per-case cap.
    max_growth = expected.get("max_growth_chars")
    if max_growth is not None:
        growth = len(body or "") - len(str(case["existing_body"]))
        if growth > int(max_growth):
            reasons.append(f"body grew {growth} chars (max {max_growth})")

    passed = not reasons
    detail = "; ".join(reasons) if reasons else "ok"
    return passed, detail


@pytest.fixture(scope="module")
def _live_ready() -> None:
    ok, reason = live_ready()
    if not ok:
        pytest.skip(reason)


@pytest.mark.parametrize("case", _load_cases(), ids=lambda c: c["id"])
def test_merge_case(
    case: dict[str, Any],
    eval_record: bool,
    eval_session: Any,
    _live_ready: None,
    tmp_path: Path,
) -> None:
    """Run one merge case; record its outcome for the aggregate score.

    Individual case failure does NOT fail the test — the aggregate floor
    (see :func:`test_merge_aggregate_floor`) does.
    """
    inner = build_live_client()
    client = RecordingClient(inner, record=eval_record, layer=LAYER_MERGE)
    client.start_case(case["id"])

    original_create = client.messages.create

    def _create(**params: Any) -> Any:
        response = original_create(**params)
        eval_session.observe_response(str(params.get("model", "")), response)
        return response

    client.messages.create = _create  # type: ignore[method-assign]

    body, escalation = run_merge_case(case, client, tmp_path, usage=TokenUsage())
    client.end_case()

    passed, detail = _score_case(case, body, escalation)
    guidance_mode = case.get("type_guidance")
    layer = LAYER_MERGE_GUIDANCE_OFF if guidance_mode == "off" else LAYER_MERGE
    if guidance_mode == "off":
        detail = f"informational baseline; {detail}"

    eval_session.record_case(
        layer,
        case["id"],
        expected=str(case["expected"]),
        observed=f"escalated={escalation is not None} body_len={len(body or '')}",
        passed=passed,
        detail=f"outcome_class={case.get('outcome_class', '')} {detail}",
    )


def test_merge_aggregate_floor(eval_session: Any, _live_ready: None) -> None:
    """Assert the merge layer meets the aggregate floor."""
    passed, total = eval_session.layer_score(LAYER_MERGE)
    assert total > 0, "merge eval collected no cases"
    assert passed >= MERGE_FLOOR, (
        f"merge below aggregate floor: {passed}/{total} "
        f"(need >= {MERGE_FLOOR}). Model: {DEFAULT_WRITE_MODEL}. "
        "Check eval-summary.json for per-case failures."
    )


def merge_class_floor_failures(
    cases: list[dict[str, Any]],
    results: list[Any],
    floors: dict[str, int] | None = None,
) -> list[str]:
    """Return one message per outcome class that is below its floor.

    *results* are the session's ``CaseResult`` rows; a case is attributed to its
    class through the ``outcome_class`` in *cases* (the yaml is the source of
    truth, not the free-text ``detail``). A class with fewer recorded results
    than its floor counts as failing, so a deleted or skipped case cannot pass.
    """
    floors = MERGE_CLASS_FLOORS if floors is None else floors
    class_of = {str(c["id"]): str(c.get("outcome_class", "")) for c in cases}
    failures: list[str] = []
    for outcome_class, floor in floors.items():
        matching = [
            r
            for r in results
            if r.layer == LAYER_MERGE and class_of.get(r.case_id) == outcome_class
        ]
        passed = sum(1 for r in matching if r.passed)
        if passed < floor:
            failures.append(
                f"{outcome_class}: {passed}/{len(matching)} (need >= {floor})"
            )
    return failures


def test_merge_class_floors(eval_session: Any, _live_ready: None) -> None:
    """Each class in :data:`MERGE_CLASS_FLOORS` must meet its own floor."""
    assert eval_session.results, "merge eval collected no cases"
    failures = merge_class_floor_failures(_load_cases(), eval_session.results)
    assert not failures, (
        "merge below per-class floor: "
        + "; ".join(failures)
        + f". Model: {DEFAULT_WRITE_MODEL}. Check eval-summary.json for "
        "per-case failures."
    )
