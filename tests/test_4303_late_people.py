# SPDX-License-Identifier: Apache-2.0
"""A fact about a person past what the classifier reads reaches them (athenaeum#4303)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import search, tiers
from athenaeum.librarian import run
from athenaeum.models import ClassifiedEntity
from athenaeum.person_hints import cap_hint_claims
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_PEOPLE = {"zq000001": "Quillon Vastrade", "zq000002": "Mirela Okonvar"}
_FACT = "Quillon Vastrade starts as treasurer in May."
_FILLER = "\n\n".join(f"Item {i}: nothing settled on this one yet. " * 3 for i in range(60))


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(search, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(search, "_EF_LOADED", True)


def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, note: str, batch: bool
) -> tuple[Path, list[str], list[str]]:
    root = _seed_root(tmp_path, "kb", [note])
    for uid, name in _PEOPLE.items():
        (root / "wiki" / f"{uid}-person.md").write_text(
            f"---\nuid: {uid}\ntype: person\nname: {name}\naccess: internal\n---\n\n"
            f"# {name}\n\nOriginal body line.\n"
        )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    classified: list[str] = []
    merged: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        content = params["messages"][0]["content"]
        if "## Existing page content" in content:
            merged.append(content)
            return '{"ops": [{"op": "append_section", "text": "Merged."}]}'
        if "## Raw observation" not in content:
            return "[]"  # a later pass over the written page, not a classify call
        classified.append(content)
        shown = content.split("<user_document>")[1].split("</user_document>")[0]
        found = re.search(r"Quillon Vastrade starts[^.]*\.", shown)
        return json.dumps(
            [{"candidate_uid": "zq000001", "observations": found[0]}] if found else []
        )

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch) == 0
    return root, classified, merged


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_fact_at_character_eight_thousand_reaches_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = "Call notes.\n\n" + _FILLER + "\n\n" + _FACT + "\n\nMirela Okonvar left early.\n"
    assert note.index(_FACT) > 7000

    _root, classified, merged = _run(tmp_path, monkeypatch, note, batch)

    assert len(classified) == 2
    assert len(merged) == 1 and _FACT in merged[0]


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_person_named_only_early_causes_no_second_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = _FACT + "\n\n" + _FILLER + "\n"

    root, classified, merged = _run(tmp_path, monkeypatch, note, batch)

    assert len(classified) == 1 and len(merged) == 1
    assert not (root / "wiki" / "_pending_questions.md").exists()


def test_a_note_the_classifier_reads_whole_asks_nothing_more() -> None:
    assert tiers.late_person_passages("x" * 4000, [("u", "Quillon Vastrade", ())]) == ("", [], {})


def test_people_take_turns_and_the_rest_is_left_for_one_question() -> None:
    often = "\n\n".join(f"Quillon Vastrade point {i}. " + "detail " * 100 for i in range(30))
    content = "x " * 2100 + "\n\n" + often + "\n\nMirela Okonvar resigned."
    people = [(uid, name, ()) for uid, name in _PEOPLE.items()]

    passages, uids, left = tiers.late_person_passages(content, people)

    assert uids == list(_PEOPLE)
    assert "Mirela Okonvar resigned." in passages
    assert len(passages) <= tiers.LATE_PEOPLE_CHARS + 100
    assert list(left) == ["Quillon Vastrade"]


def test_a_first_name_two_hinted_people_share_does_not_count() -> None:
    content = "x " * 2100 + "\n\nAlex Vantor joined. Alex Morrow too.\n\n" + "y " * 500
    content += "\n\nAlex resigned."
    people = [("a", "Alex Vantor", ()), ("b", "Alex Morrow", ())]

    passages, _uids, _left = tiers.late_person_passages(content, people)

    assert passages.count("Alex resigned.") <= 1


def test_the_eval_case_calls_the_second_classify_and_scores_wordings(tmp_path: Path) -> None:
    from tests.evals.test_late_people_eval import load_cases, run_case, score_case

    (case,) = load_cases()
    answer = json.dumps(
        [{"candidate_uid": "zq000001", "observations": "Becomes treasurer on 1 May."},
         {"candidate_uid": "zq000002", "observations": "Moves to Lisbon in June."}]
    )
    client = _FakeClient(lambda _p: answer)

    claims = run_case(case, client, tmp_path)

    (request,) = client.sync_calls
    assert "takes over as treasurer" in request["messages"][0]["content"]
    assert score_case(case, claims) == (True, "ok")
    for right in ("Named treasurer from May 1st.", "New treasurer as of 2026-05-01."):
        assert score_case(case, {**claims, "zq000001": right})[0]
    mixed = "Treasurer from May; also moving to Lisbon."
    assert not score_case(case, {**claims, "zq000001": mixed})[0]
    assert not score_case(case, {"zq000001": claims["zq000001"]})[0]


@pytest.mark.parametrize(("chars", "written"), [(3000, 5), (9000, 12)], ids=["short", "long"])
def test_a_long_note_may_write_a_claim_for_every_hinted_person(chars: int, written: int) -> None:
    claims = [
        ClassifiedEntity(
            name=f"P{i}", entity_type="person", tags=[], access="", is_new=False,
            existing_uid=f"u{i}", observations="said", from_person_hint=True,
        )
        for i in range(14)
    ]

    kept, _dropped = cap_hint_claims(claims, None, "r", cap=tiers.hint_claim_cap("x" * chars))

    assert len(kept) == written
