# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811 - the fixtures are those of test_triage_agreement
"""Holds are shown, can be lifted, and follow the value into a fold (athenaeum#4361)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli, triage_settled
from athenaeum.calibration import read_calibration_ledger, record_audit_review
from athenaeum.coordinate_undo import release_settled
from athenaeum.decision_answers import write_decision_answer
from athenaeum.dedupe import DuplicatePair, merge_duplicate_persons
from athenaeum.erasure import ErasureKeyError
from athenaeum.models import parse_frontmatter, render_frontmatter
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
from tests.test_triage_auto_settle import (
    NONE,
    ON,
    challenge,
    configure,
    ingest,
    pages,
    ready,
    run,
    settled,
    texts,
)
from tests.test_triage_evidence import KEYS, item_of, merge, path_of, write
from tests.test_triage_evidence import fold as fold_question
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


def clean(page: Path, subject: str = "") -> None:
    """Take the settled values off *page* as a person would, and put *subject* there."""
    meta, body = parse_frontmatter(page.read_text("utf-8"))
    meta.pop("subject", None)
    if subject:
        meta["subject"] = subject
    meta["aliases"] = [a for a in meta.get("aliases") or [] if a not in ("one", "two")]
    page.write_text(render_frontmatter(meta) + body, "utf-8")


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


def _fold(
    root: Path,
    live: Any,
    answerer: dict[str, str] | None,
    draft: str = "",
    into: str = "",
) -> None:
    init_git_repo(root / "wiki")
    kept = write(root, "canonical")
    merge(
        root,
        live,
        merge_target_name=into or kept.stem,
        write_kind="create-merged" if into else "fold-into-existing",
        draft_merged_body=draft
        or kept.read_text("utf-8").replace("---\n", "---\nsubject: one\n", 1),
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


@pytest.mark.parametrize("uid", ["uid: 99999999\n", ""])
def test_a_hold_follows_whatever_uid_the_draft_gives_the_kept_page(
    root: Path, live: Any, client: FakeClient, pages: list[Path], uid: str
) -> None:
    decision_id = settled(root, live, client)
    _fold(root, live, None, f"---\n{uid}type: concept\nname: canonical\nsubject: one\n---\nx\n")
    kept = path_of(root, "canonical")
    assert "folded_into" in texts(pages)[0] and "subject: one" in kept.read_text("utf-8")
    assert held_by([kept]) == decision_id
    if uid:
        assert held_by([kept.rename(kept.with_name("moved.md"))]) == decision_id


def test_pages_without_a_uid_are_told_apart_by_name(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    decision_id = settled(root, live, client)
    _fold(root, live, None, "---\ntype: concept\nname: canonical\nsubject: one\n---\nx\n")
    kept, other = path_of(root, "canonical"), root / "wiki" / "other.md"
    other.write_text("---\nname: other\n---\nx\n", "utf-8")
    assert held_by([kept, other]) == held_by([other, kept]) == decision_id
    assert held_by([other]) == ""


def test_a_hold_follows_into_a_page_that_a_merge_creates(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    decision_id = settled(root, live, client)
    draft = "---\nuid: 99999999\ntype: concept\nname: both\nsubject: one\n---\nBoth.\n"
    _fold(root, live, None, draft, into="alpha and beta")
    created = root / "wiki" / "alpha-and-beta.md"
    assert "subject: one" in created.read_text("utf-8") and held_by([created]) == decision_id


@pytest.mark.parametrize("into", ["", "alpha and beta"])
def test_a_fold_whose_hold_cannot_be_recorded_is_not_made(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    into: str,
) -> None:
    settled(root, live, client)
    append = triage_settled._append

    def full(store: Any, row: Any) -> None:
        if "followed" in row:
            raise OSError(28, "No space left on device")
        append(store, row)

    monkeypatch.setattr(triage_settled, "_append", full)
    before = texts(pages)
    _fold(root, live, None, into=into)
    assert texts(pages) == before and "subject" not in path_of(root, "canonical").read_text("utf-8")
    assert not (root / "wiki" / "alpha-and-beta.md").exists()
    assert item_of(live, "merge")  # and the proposal waits


def test_an_overturn_after_the_fold_holds_the_kept_page_again(root: Path, live: Any) -> None:
    write(root, "alpha", "subject: one\n")
    write(root, "beta")
    append_settled(live, ANSWER)
    audit_id = sample(live)
    record_audit_review(live, audit_id=audit_id, human_verdict="confirm")
    _fold(root, live, AGENT)
    kept = path_of(root, "canonical")
    assert "subject: one" in kept.read_text("utf-8") and held_by([kept]) == ""
    record_audit_review_again(root)
    assert held_by([kept]) == "settled-1"


def record_audit_review_again(root: Path) -> None:
    """The same audit, now overturned: another person's review, or one put right."""
    ledger = root / "wiki" / "_calibration.jsonl"
    line = json.loads(ledger.read_text("utf-8").splitlines()[-1])
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**line, "human_verdict": "overturn", "overturned": True}) + "\n")


@pytest.mark.parametrize("value", ["", "mine"])
def test_the_hold_ends_once_the_value_is_off_the_kept_page(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    decision_id = settled(root, live, client)
    [audit] = [r for r in read_calibration_ledger(live) if r["kind"] == "audit"]
    _fold(root, live, None)
    record_audit_review(live, audit_id=audit["id"], human_verdict="overturn")
    kept = path_of(root, "canonical")
    capsys.readouterr()
    assert challenge(root, decision_id) == 1 and held_by([kept]) == decision_id
    said = capsys.readouterr().out
    assert f"still there: {kept.stem}: subject" in said and "run it again" in said
    clean(kept, value)
    assert challenge(root, decision_id) == 0 and held_by([kept, *pages]) == ""


def test_without_the_key_any_value_on_the_kept_page_keeps_the_hold(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    decision_id = settled(root, live, client)
    _fold(root, live, None)
    kept = path_of(root, "canonical")
    clean(kept, "mine")

    def gone(*args: Any) -> Any:
        raise ErasureKeyError("no key")

    done = {"ok": True, "values": {"status": "taken-back", "kept": []}}
    with monkeypatch.context() as patch:
        patch.setattr("athenaeum.coordinate_undo.key_source_from_config", gone)
        held = release_settled(live, decision_id, done)
        assert held == (True, [f"{kept.stem}: subject"])
    assert release_settled(live, decision_id, done) == (False, [])


def test_the_sources_of_a_page_that_a_merge_creates_stay_held(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """They are not folded: with a value somebody changed on one, the challenge is not done."""
    decision_id = settled(root, live, client)
    _fold(root, live, None, "---\nuid: 99999999\nname: both\n---\nBoth.\n", into="alpha and beta")
    pages[0].write_text(texts(pages)[0].replace("subject: one", "subject: mine"), "utf-8")
    assert challenge(root, decision_id) == 1
    assert "subject: mine" in texts(pages)[0] and held_by(pages) == decision_id


def test_a_fold_that_was_refused_after_its_record_frees_nothing(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    decision_id = settled(root, live, client)
    kept = write(root, "canonical")
    assert triage_settled.follow_fold(live, pages, kept) == ""
    pages[0].write_text(texts(pages)[0].replace("subject: one", "subject: mine"), "utf-8")
    assert challenge(root, decision_id) == 1 and held_by(pages) == decision_id


def test_a_kept_page_that_is_not_found_keeps_the_hold(
    root: Path, live: Any, client: FakeClient, pages: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    decision_id = settled(root, live, client)
    _fold(root, live, None)
    kept = path_of(root, "canonical")
    away = root / "canonical.away"
    kept.rename(away)
    capsys.readouterr()
    assert challenge(root, decision_id) == 1
    assert f"{kept.stem}: the page was not found" in capsys.readouterr().out
    away.rename(kept)
    clean(kept)
    assert challenge(root, decision_id) == 0 and held_by([kept]) == ""


def test_a_finished_challenge_can_be_run_again(
    root: Path, live: Any, client: FakeClient, pages: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    decision_id = settled(root, live, client)
    _fold(root, live, None)
    kept = path_of(root, "canonical")
    clean(kept)
    assert challenge(root, decision_id) == 0
    capsys.readouterr()
    assert challenge(root, decision_id) == 0
    assert "taken back before, and nothing of it is left" in capsys.readouterr().out


def test_a_value_that_a_fold_kept_as_an_alias_is_named(
    root: Path, live: Any, client: FakeClient, pages: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    decision_id = settled(root, live, client)
    draft = "---\nuid: d4d4d4d4\nname: canonical\naliases: [one, other]\n---\nx\n"
    _fold(root, live, None, draft)
    kept = path_of(root, "canonical")
    capsys.readouterr()
    assert challenge(root, decision_id) == 1
    assert f"still there: {kept.stem}: aliases" in capsys.readouterr().out
    clean(kept)
    assert challenge(root, decision_id) == 0 and held_by([kept]) == ""


@pytest.mark.parametrize("by", ["merge", "question"])
def test_ingest_answers_names_a_damaged_ledger_and_does_not_end_as_a_success(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str], by: str
) -> None:
    for name in ("alpha", "beta"):
        write(root, name)
    init_git_repo(root / "wiki")
    if by == "merge":
        write(root, "canonical")
        kept = path_of(root, "canonical")
        draft = kept.read_text("utf-8")
        into = {"merge_target_name": kept.stem, "write_kind": "fold-into-existing"}
        merge(root, live, draft_merged_body=draft, **into)
    else:
        fold_question(root, live)
    kind = "merge" if by == "merge" else "question"
    item = item_of(live, kind)
    append_settled(live, ANSWER)
    ledger = root / "wiki" / SETTLED_FILENAME
    good = ledger.read_text("utf-8")
    ledger.write_text(good + '{"id": \n', "utf-8")
    write_decision_answer(
        live, decision_id=item["id"], decision_type=kind, verdict="approve"
    )
    argv = ["ingest-answers", "--path", str(root)]
    for _again in range(2):
        capsys.readouterr()
        assert cli.main(argv) == 1
        said = capsys.readouterr().err
        assert f"line 2 of {ledger}" in said and "remove" in said
    assert "folded_into" not in "".join(p.read_text("utf-8") for p in root.glob("wiki/[!_]*.md"))
    # Once it is repaired the same answer is carried out.
    ledger.write_text(good, "utf-8")
    assert cli.main(argv) == 0
    assert "folded_into" in "".join(p.read_text("utf-8") for p in root.glob("wiki/[!_]*.md"))


def test_anything_else_that_is_kept_keeps_the_hold(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    """A question somebody has answered, for example: no field is left, but work is."""
    decision_id = settled(root, live, client)
    for page, value in zip(pages, ("one", "two"), strict=True):
        page.write_text(page.read_text("utf-8").replace(f"subject: {value}\n", ""), "utf-8")
    values: dict[str, Any] = {"status": "partial", "kept": [{"question": "q", "reason": "r"}]}
    assert release_settled(live, decision_id, {"ok": False, "values": values}) == (True, [])
    values["kept"] = []
    assert release_settled(live, decision_id, {"ok": True, "values": values}) == (False, [])


def test_a_damaged_ledger_does_not_hide_the_rest_of_the_report(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    write(root, "alpha")
    append_settled(live, ANSWER)
    with (root / "wiki" / SETTLED_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write('{"id": \n')
    capsys.readouterr()
    assert cli.main(["triage", "report", "--path", str(root)]) == 0
    said = capsys.readouterr().out
    assert "agreement with the operator" in said and SETTLED_FILENAME in said
    assert cli.main(["triage", "report", "--path", str(root), "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["held"] is None and "agreement" in found


def test_no_page_is_looked_up_while_nothing_was_settled(
    root: Path, live: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import decision_answers

    for name in ("alpha", "beta"):
        write(root, name)
    init_git_repo(root / "wiki")
    fold_question(root, live)
    item = item_of(live)

    def looked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a page was looked up")

    monkeypatch.setattr(decision_answers, "_find_page_path_by_id", looked)
    write_decision_answer(
        live, decision_id=item["id"], decision_type="question", verdict="approve", channel=TOOL
    )
    assert decision_answers.apply_decision_answers(live).applied == 1


def test_a_half_written_answer_that_is_refused_names_the_way_back(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import decision_answers

    ready(root, live, client)
    [outcome] = [o for o in run(live).outcomes if o.action == "settled"]
    write_text = decision_answers._write_text

    def dies(path: Path, text: str, **kwargs: Any) -> Any:
        if path == pages[1]:
            raise KeyboardInterrupt
        return write_text(path, text, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(decision_answers, "_write_text", dies)
        with pytest.raises(KeyboardInterrupt):
            ingest(live)
    pages[1].write_text(texts(pages)[1] + "It is the same thing.\n", "utf-8")
    [refused] = [o for o in ingest(live).outcomes if o.decision_type == "coordinate"]
    assert not refused.applied and "subject: one" in texts(pages)[0]
    assert f"decisions challenge-coordinate {outcome.decision_id}" in refused.message
    assert challenge(root, outcome.decision_id) == 0 and "subject" not in texts(pages)[0]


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
