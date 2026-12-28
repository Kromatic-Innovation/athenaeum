# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811 - the fixtures are those of test_triage_agreement
"""Holds are shown, can be lifted, and follow the value into a fold (athenaeum#4361)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli
from athenaeum.calibration import read_calibration_ledger, record_audit_review
from athenaeum.decision_answers import write_decision_answer
from athenaeum.dedupe import DuplicatePair, merge_duplicate_persons
from athenaeum.triage_settings import resolve_triage_confirm_first
from athenaeum.triage_settled import (
    SETTLED_FILENAME,
    Settled,
    append_settled,
    confirmed_count,
    held_by,
)
from tests.conftest import init_git_repo
from tests.test_triage_agreement import client, isolated, live, root  # noqa: F401
from tests.test_triage_auto_settle import NONE, ON, configure, pages, ready, run, settled
from tests.test_triage_evidence import KEYS, item_of, merge, path_of, write
from tests.test_triage_researcher import FakeClient
from tests.test_triage_settled_hold import AGENT, ANSWER, TOOL, sample

_ = pages


@pytest.fixture(autouse=True)
def invented(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("triage", "triage_measure"):
        monkeypatch.setattr(f"athenaeum.{module}.live_comparison", lambda *a, **k: [])


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    typed: list[str] = []
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: typed.pop(0))
    return typed


def report(root: Path, capsys: pytest.CaptureFixture[str]) -> tuple[str, list[dict[str, Any]]]:
    capsys.readouterr()
    assert cli.main(["triage", "report", "--path", str(root)]) == 0
    text = capsys.readouterr().out
    assert cli.main(["triage", "report", "--path", str(root), "--json"]) == 0
    return text, json.loads(capsys.readouterr().out)["held"]


def confirm(root: Path, answer_id: str) -> int:
    return cli.main(["triage", "confirm-settled", answer_id, "--path", str(root)])


def test_the_report_names_held_pages_with_the_answer_and_since_when(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    text, held = report(root, capsys)
    assert held == [] and "held from" not in text
    page = write(root, "alpha")
    append_settled(live, ANSWER)
    text, [entry] = report(root, capsys)
    assert (entry["id"], entry["pages"], entry["review"]) == (
        "settled-1",
        [page.name],
        "not reviewed",
    )
    assert entry["since"][:10] in text and f"answer settled-1, since {entry['since'][:10]}" in text
    record_audit_review(live, audit_id=sample(live), human_verdict="confirm")
    assert report(root, capsys)[1] == []


def test_a_person_confirms_an_answer_that_was_not_sampled(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    terminal: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    decision_id = settled(root, live, client)
    capsys.readouterr()
    terminal += ["no", "yes"]
    assert confirm(root, decision_id) == 1 and held_by(pages) == decision_id
    assert confirm(root, decision_id) == 0 and held_by(pages) == ""
    said = capsys.readouterr().out
    assert "one" in said and pages[0].name in said
    assert confirm(root, decision_id) == 1  # nothing left to confirm


def test_confirming_needs_a_terminal_and_never_lifts_an_overturn(
    root: Path, live: Any, terminal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    page = write(root, "alpha")
    append_settled(live, ANSWER)
    with monkeypatch.context() as patch:
        patch.setattr("sys.stdin.isatty", lambda: False, raising=False)
        assert confirm(root, "settled-1") == 2
    assert confirm(root, "another") == 1
    audit_id = sample(live)
    terminal.append("yes")
    assert confirm(root, "settled-1") == 0 and held_by([page]) == ""
    # An overturn that comes later outweighs it, and cannot be confirmed away.
    record_audit_review(live, audit_id=audit_id, human_verdict="overturn")
    assert held_by([page]) == "settled-1"
    assert confirm(root, "settled-1") == 1


def test_a_person_can_confirm_what_a_nameless_tool_confirmed(
    root: Path, live: Any, terminal: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    page = write(root, "alpha")
    append_settled(live, ANSWER)
    write_decision_answer(
        live, decision_id=sample(live), decision_type="audit", verdict="confirm", channel=TOOL
    )
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    assert report(root, capsys)[1][0]["review"] == "names-nobody"
    terminal.append("yes")
    assert confirm(root, "settled-1") == 0 and held_by([page]) == ""


def _fold(root: Path, live: Any, answerer: dict[str, str] | None) -> None:
    init_git_repo(root / "wiki")
    kept = write(root, "canonical")
    draft = kept.read_text("utf-8").replace("---\n", "---\nsubject: one\n", 1)
    merge(
        root,
        live,
        merge_target_name=kept.stem,
        write_kind="fold-into-existing",
        draft_merged_body=draft,
    )
    write_decision_answer(
        live,
        decision_id=item_of(live, "merge")["id"],
        decision_type="merge",
        verdict="approve-drop-values",
        answerer=answerer,
    )
    cli.main(["ingest-answers", "--path", str(root)])


def test_a_hold_follows_the_value_into_the_page_a_person_keeps(
    root: Path, live: Any, terminal: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    write(root, "alpha", "subject: one\n")
    write(root, "beta")
    append_settled(live, ANSWER)
    _fold(root, live, None)
    kept = path_of(root, "canonical")
    assert "folded_into" in path_of(root, "alpha").read_text("utf-8")
    assert "subject: one" in kept.read_text("utf-8")
    assert held_by([kept]) == "settled-1"
    assert kept.name in report(root, capsys)[1][0]["pages"]
    terminal.append("yes")
    assert confirm(root, "settled-1") == 0 and held_by([kept]) == ""


def test_a_hold_follows_two_pages_of_one_person_that_are_merged(root: Path, live: Any) -> None:
    kept, gone = [
        root / "wiki" / f"{uid}-robin.md" for uid in ("c0ffee01", "c0ffee02")
    ]
    for path in (kept, gone):
        path.write_text(
            f"---\nuid: {path.name[:8]}\ntype: person\nname: Robin Example\n---\nInvented.\n",
            "utf-8",
        )
    append_settled(
        live, Settled("s", "coordinate", "apart", "high", "r", {"c0ffee02": "h"})
    )
    pair = DuplicatePair(
        canonical_uid="c0ffee01",
        absorbed_uid="c0ffee02",
        match_signal="exact_name",
        canonical_path=str(kept),
        absorbed_path=str(gone),
    )
    report = merge_duplicate_persons([pair], apply=True, store=live)
    assert report.errors == [] and held_by([kept]) == "s"


def test_a_fold_of_other_pages_is_held_by_nothing(root: Path, live: Any) -> None:
    for name in ("alpha", "beta"):
        write(root, name)
    append_settled(
        live, Settled("s", "coordinate", "apart", "high", "r", {KEYS["develop"]: "h"})
    )
    _fold(root, live, AGENT)
    assert held_by([path_of(root, "canonical")]) == ""
    rows = (root / "wiki" / SETTLED_FILENAME).read_text("utf-8").splitlines()
    assert len(rows) == 1


def test_every_settled_answer_is_sampled_until_enough_are_confirmed(
    root: Path, live: Any, client: FakeClient
) -> None:
    ready(root, live, client)
    configure(root, ON + NONE)
    assert run(live).competence_settled == 1
    [first] = read_calibration_ledger(live)
    version = first["researcher_version"]
    assert first["sample_rate"] == 1.0 and confirmed_count(live, "coordinate", version) == 0
    record_audit_review(live, audit_id=first["id"], human_verdict="confirm")
    assert confirmed_count(live, "coordinate", version) == 1
    assert confirmed_count(live, "coordinate", "another") == 0


def test_with_enough_confirmed_the_usual_rate_applies(
    root: Path, live: Any, client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(root, live, client)
    configure(root, ON + NONE)
    monkeypatch.setattr("athenaeum.triage.confirmed_count", lambda *a: 20)
    assert run(live).competence_settled == 1
    assert read_calibration_ledger(live) == []


def test_the_number_to_confirm_can_be_raised_and_not_lowered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def first(value: Any) -> int:
        return resolve_triage_confirm_first({"triage": {"confirm_first": value}})

    assert (first(None), first(3), first(50)) == (20, 20, 50)
    assert "triage.confirm_first is 3" in caplog.text
    for wrong in ("20", True, 1.5):
        with pytest.raises(ValueError, match=r"triage\.confirm_first"):
            first(wrong)
