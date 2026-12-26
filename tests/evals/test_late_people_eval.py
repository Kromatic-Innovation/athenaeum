# SPDX-License-Identifier: Apache-2.0
"""Live eval: claims about people past what the classifier first reads (athenaeum#4303)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import tiers
from athenaeum.intake import RawFile
from athenaeum.models import TokenUsage
from tests.evals.harness import (
    EVAL_DATA_ROOT,
    LAYER_CLASSIFY,
    LAYER_LATE_PEOPLE,
    RecordingClient,
    build_live_client,
    live_ready,
)

pytestmark = pytest.mark.eval


def load_cases() -> list[dict[str, Any]]:
    path = EVAL_DATA_ROOT / "classify" / "late_people.yaml"
    return list(yaml.safe_load(path.read_text(encoding="utf-8")))


def run_case(case: dict[str, Any], client: Any, root: Path) -> dict[str, str]:
    """``uid -> claim`` from the second classify call, as the librarian makes it."""
    raw = RawFile(
        path=root / "note.md", source="sessions", timestamp="", uuid8="", reader=None
    )
    raw._content = case["note"]
    candidates = [
        {"uid": p["uid"], "name": p["name"], "description": "A colleague."}
        for p in case["people"]
    ]
    claims, _left = tiers.late_person_claims(
        raw,
        candidates,
        {},
        [],
        ["person", "company", "concept", "reference"],
        ["active"],
        ["internal"],
        client,
        store=None,
        location=None,
        usage=TokenUsage(),
        config=None,
        stats=tiers.Tier2ParseStats(),
        relevance_policy=None,
    )
    return {str(c.existing_uid): c.observations for c in claims}


def _says(claim: str, words: str) -> bool:
    """Whether *claim* has *words* whole: ``may`` is not in ``maybe``."""
    return re.search(rf"\b{re.escape(words)}\b", claim) is not None


def score_case(case: dict[str, Any], claims: dict[str, str]) -> tuple[bool, str]:
    reasons: list[str] = []
    for person in case["people"]:
        claim = claims.get(person["uid"], "").lower()
        for any_of in person["expects_any"]:
            if not any(_says(claim, word) for word in any_of):
                reasons.append(f"{person['uid']}: none of {any_of}")
        reasons += [
            f"{person['uid']}: has {word!r}" for word in person["forbids"]
            if _says(claim, word)
        ]
    return not reasons, "; ".join(reasons) or "ok"


@pytest.fixture(scope="module")
def _live_ready() -> None:
    ok, reason = live_ready()
    if not ok:
        pytest.skip(reason)


@pytest.mark.parametrize("case", load_cases(), ids=lambda c: c["id"])
def test_late_people_case(
    case: dict[str, Any],
    eval_record: bool,
    eval_session: Any,
    _live_ready: None,
    tmp_path: Path,
) -> None:
    client = RecordingClient(build_live_client(), record=eval_record, layer=LAYER_CLASSIFY)
    client.start_case(case["id"])
    create = client.messages.create

    def observed(**params: Any) -> Any:
        response = create(**params)
        eval_session.observe_response(str(params.get("model", "")), response)
        return response

    client.messages.create = observed  # type: ignore[method-assign]
    claims = run_case(case, client, tmp_path)
    client.end_case()

    passed, detail = score_case(case, claims)
    eval_session.record_case(
        LAYER_LATE_PEOPLE,
        case["id"],
        expected=str([p["expects_any"] for p in case["people"]]),
        observed=str(claims),
        passed=passed,
        detail=detail,
    )
    assert passed, f"{detail}; claims={claims}"
