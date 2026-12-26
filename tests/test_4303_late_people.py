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

from athenaeum import batch, search, spend, tiers
from athenaeum.librarian import run
from athenaeum.models import ClassifiedEntity
from athenaeum.person_hints import cap_hint_claims
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _msg,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_PEOPLE = {"zq000001": "Quillon Vastrade", "zq000002": "Mirela Okonvar"}
_FACT = "Quillon Vastrade starts as treasurer in May."
_LATE_NOTE = "Call notes.\n\n{}\n\n{}\n"
_CUT = "CUT:"
_FILLER = "\n\n".join(f"Item {i}: nothing settled on this one yet. " * 3 for i in range(60))


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(search, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(search, "_EF_LOADED", True)


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    note: str,
    batch: bool,
    late: Any = None,
    also: tuple[str, ...] = (),
    exit_code: int = 0,
    run_args: dict[str, Any] | None = None,
    **client_args: Any,
) -> tuple[Path, list[str], list[str]]:
    root = _seed_root(tmp_path, "kb", [note, *also])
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
        if late is not None and "Call notes." not in content:
            return late(content)
        shown = content.split("<user_document>")[1].split("</user_document>")[0]
        found = re.search(r"Quillon Vastrade starts[^.]*\.", shown)
        return json.dumps(
            [{"candidate_uid": "zq000001", "observations": found[0]}] if found else []
        )

    client = _FakeClient(respond, **client_args)
    create = client.messages.create

    def created(**params: Any) -> Any:
        response = create(**params)
        answer = response.content[0].text
        if answer.startswith(_CUT):
            return _msg(answer[len(_CUT) :], stop_reason="max_tokens")
        return response

    client.messages.create = created
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    code = run(
        raw_store=store, wiki_store=store, store=store, batch_mode=batch, **(run_args or {})
    )
    assert code == exit_code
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


def _late_note(fact: str = _FACT, start: str = "Call notes.") -> str:
    return f"{start}\n\n{_FILLER}\n\n{fact}\n"


def _many_passages() -> str:
    about = "\n\n".join(f"Quillon Vastrade point {i}. " + "detail " * 100 for i in range(30))
    return _late_note(_FACT + "\n\n" + about)


def _document(content: str) -> str:
    return content.split("<user_document>")[1].split("</user_document>")[0]


def _claim(text: str = _FACT) -> str:
    return json.dumps([{"candidate_uid": "zq000001", "observations": text}])


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_the_second_call_writes_no_new_entity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    answer = json.dumps(
        [
            {"candidate_uid": "zq000001", "observations": _FACT},
            {
                "name": "Thornhollow Offsite",
                "entity_type": "concept",
                "tags": [],
                "access": "internal",
                "observations": "An offsite.",
            },
        ]
    )

    root, classified, merged = _run(
        tmp_path, monkeypatch, _late_note(), batch, late=lambda _c: answer
    )

    assert len(classified) == 2 and len(merged) == 1
    pages = "".join(p.read_text() for p in (root / "wiki").glob("*.md"))
    assert "Thornhollow Offsite" not in pages


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_the_early_and_the_late_claim_are_merged_as_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    early = "Quillon Vastrade starts on the board."
    note = _late_note(start="Call notes. " + early)

    _root, classified, merged = _run(
        tmp_path, monkeypatch, note, batch, late=lambda _c: _claim()
    )

    assert len(classified) == 2
    assert len(merged) == 1 and early in merged[0] and _FACT in merged[0]


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_passages_that_did_not_fit_are_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, classified, _merged = _run(tmp_path, monkeypatch, _many_passages(), batch)

    assert len(classified) == 2
    assert len(_document(classified[1])) > 6000
    asked = (root / "wiki" / "_pending_questions.md").read_text()
    assert "Quillon Vastrade point" in asked


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_an_unreadable_second_answer_keeps_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, classified, merged = _run(
        tmp_path, monkeypatch, _late_note(), batch, late=lambda _c: "not an answer",
        exit_code=1,
    )

    assert len(classified) >= 2 and not merged
    assert list((root / "raw").rglob("*.md"))
    ledger = json.loads((root / "wiki" / "_stuck_files.json").read_text())
    assert len(ledger["files"]) == 1


def test_a_cut_off_second_answer_is_retried_over_the_same_passages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def late(content: str) -> str:
        calls.append(_document(content))
        return _CUT + '[{"candidate_uid": "zq000001"' if len(calls) == 1 else _claim()

    _run(tmp_path, monkeypatch, _many_passages(), False, late=late)

    assert len(calls) == 2
    assert len(calls[0]) > 6000
    assert calls[1] == calls[0]


def _raise_outage(_content: str) -> str:
    raise anthropic_mod.APIConnectionError(request=None)  # type: ignore[arg-type]


_OTHER_FACT = "Quillon Vastrade starts a sabbatical in July."
_OTHER_NOTE = f"Call notes. {_OTHER_FACT}\n"


def _assert_only_the_failed_file_waits(root: Path, merged: list[str]) -> None:
    assert len(merged) == 1 and _OTHER_FACT in merged[0]
    (kept,) = (root / "raw").rglob("*.md")
    assert _FACT in kept.read_text()
    ledger = json.loads((root / "wiki" / "_stuck_files.json").read_text())
    ((_ref, entry),) = ledger["files"].items()
    assert entry["waits"] == 1 and entry["failures"] == 0
    assert "TransientAPIError" in entry["last_error"]


def test_a_failed_second_call_holds_only_its_own_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _classified, merged = _run(
        tmp_path, monkeypatch, _late_note(), True, late=_raise_outage, also=(_OTHER_NOTE,),
        exit_code=1,
    )

    _assert_only_the_failed_file_waits(root, merged)


def test_a_failed_truncation_retry_holds_only_its_own_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _classified, merged = _run(
        tmp_path,
        monkeypatch,
        _late_note(start="Staff sync."),
        True,
        late=_raise_outage,
        also=(_OTHER_NOTE,),
        exit_code=1,
        truncate_marker="Staff sync.",
    )

    _assert_only_the_failed_file_waits(root, merged)


def _assert_long_notes_wait_without_a_call(
    root: Path, classified: list[str], merged: list[str]
) -> None:
    assert [c for c in classified if "Call notes." not in c] == []
    assert len(merged) == 1 and _OTHER_FACT in merged[0]
    kept = [p.read_text() for p in (root / "raw").rglob("*.md")]
    assert len(kept) == 2 and all(_FACT in text for text in kept)


_TWO_LONG = (_late_note(start="Call notes. Second."), _OTHER_NOTE)


def test_a_spent_call_budget_defers_a_long_note_without_a_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, classified, merged = _run(
        tmp_path,
        monkeypatch,
        _late_note(),
        True,
        also=_TWO_LONG,
        run_args={"max_api_calls": 3},
    )

    _assert_long_notes_wait_without_a_call(root, classified, merged)


def test_a_reached_spend_ceiling_defers_a_long_note_without_a_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = spend.ceiling_tripped

    def tripped_once_classified(usage: Any, **kwargs: Any) -> str | None:
        # The classify batch's tokens reach it: after its submit, before any live call.
        return "test ceiling" if usage.input_tokens else real(usage, **kwargs)

    monkeypatch.setattr(spend, "ceiling_tripped", tripped_once_classified)
    cut = _late_note(start="Staff sync.")

    root, classified, _merged = _run(
        tmp_path, monkeypatch, _late_note(), True, also=(cut,), exit_code=3,
        truncate_marker="Staff sync."
    )

    assert len(classified) == 1 and "Call notes." in classified[0]
    assert len(list((root / "raw").rglob("*.md"))) == 2


def test_a_refused_request_keeps_the_providers_error_type() -> None:
    refused = Exception("prompt is too long")
    refused.body = {"error": {"type": "invalid_request_error"}}  # type: ignore[attr-defined]

    _raw, error_type, message, _group = batch._live_call_error(None, refused)  # type: ignore[arg-type]

    assert batch.is_about_the_request(error_type, message)

    refused.args = ("Your credit balance is too low",)
    _raw, error_type, message, _group = batch._live_call_error(None, refused)  # type: ignore[arg-type]

    assert not batch.is_about_the_request(error_type, message)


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
    rights = {
        "zq000001": (
            "Named treasurer from May 1st.",
            "New treasurer as of 2026-05-01.",
            "Treasurer from the first of May.",
            "Treasurer; starts 1/5.",
            "Treasurer, starting in May.",
            "Takes over treasurership from 1 May.",
        ),
        "zq000002": (
            "Is moving to the Lisbon office.",
            "Moves to Lisbon in June; may need housing.",
        ),
    }
    for uid, texts in rights.items():
        for text in texts:
            assert score_case(case, {**claims, uid: text})[0], text
    wrong = {
        "zq000001": (
            "Treasurer from May; also moving to Lisbon.",
            "Maybe treasurer.",
            "May become treasurer.",
        ),
        "zq000002": (
            "Moves to Lisbon in May.",
            "Moves to Lisbon on 1 May.",
            "Moves to Lisbon in June, from May 1st.",
            "Moves to Lisbon on 2026-05-01.",
        ),
    }
    for uid, texts in wrong.items():
        for text in texts:
            assert not score_case(case, {**claims, uid: text})[0], text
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
