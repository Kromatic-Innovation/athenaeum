# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811 - the fixtures are those of test_triage_agreement
"""An agent's approval of a merge is not a person's, and triage may approve small merges
without a person where that was measured (athenaeum#4362).

Invented pages, a fake model client and an invented agreement ledger. The queue, the page
reader, the answer files, the applier and the commands are the real ones.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli, triage, triage_measure, triage_merge_safety
from athenaeum.calibration import read_calibration_ledger, record_audit_review
from athenaeum.decision_answers import write_decision_answer
from athenaeum.decision_framing import ACCEPT_LOSS_VERDICT
from athenaeum.merge_provenance import read_merge_provenance
from athenaeum.models import is_tombstone, parse_frontmatter
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.storage import load_config
from athenaeum.triage_agreement import append_agreement
from athenaeum.triage_kinds import REVERSIBLE_ANSWERS
from athenaeum.triage_merge_safety import merge_is_small_and_safe
from athenaeum.triage_researcher import build_page_reader, configured_version
from athenaeum.triage_settled import SETTLED_FILENAME, Settled, append_settled, held_by
from tests.conftest import init_git_repo
from tests.test_triage_agreement import client, isolated, live, reply, root, row  # noqa: F401
from tests.test_triage_auto_settle import ALL, answers, configure, ingest, measured, run
from tests.test_triage_evidence import KEYS, fold, item_of, merge, page_id, path_of, write
from tests.test_triage_researcher import FakeClient

AGENT = {"id": "invented-agent", "kind": "agent"}
UNKNOWN = {"id": "somebody"}
PERSON = {"id": "robin", "kind": "human"}


def proposal(root: Path) -> Any:
    [found] = parse_pending_merges(root / "wiki" / "_pending_merges.md")
    return found


def folded(path: Path) -> bool:
    return is_tombstone(parse_frontmatter(path.read_text("utf-8"))[0])


# -- Who approved it ----


def approve_as(
    root: Path, live: Any, answerer: dict[str, str] | None, extra: str = ""
) -> tuple[list[Path], Any]:
    """Queue a fold of beta into alpha, answer it as *answerer*, and apply the answer."""
    pages = [
        write(root, "alpha", extra and f"{extra}: one\n"),
        write(root, "beta", extra and f"{extra}: two\n"),
    ]
    merge(
        root,
        live,
        merge_target_name=page_id("alpha"),
        sources=[str(p) for p in pages],
        write_kind="fold-into-existing",
        draft_merged_body=pages[0].read_text("utf-8"),
    )
    init_git_repo(root / "wiki")
    write_decision_answer(
        live,
        decision_id=item_of(live, "merge")["id"],
        decision_type="merge",
        verdict="approve",
        **({"answerer": answerer} if answerer else {}),
    )
    [outcome] = ingest(live).outcomes
    return pages, outcome


@pytest.mark.parametrize("answerer", [AGENT, UNKNOWN])
def test_a_fold_only_a_person_may_widen_is_refused_to_anybody_else(
    root: Path, live: Any, answerer: dict[str, str]
) -> None:
    pages, outcome = approve_as(root, live, answerer, "subject")
    assert (outcome.applied, outcome.error_code) == (False, "fold_narrows_coordinate")
    assert not any(folded(p) for p in pages)
    assert not proposal(root).resolved
    assert read_merge_provenance(root / "wiki") == []


@pytest.mark.parametrize("answerer", [AGENT, UNKNOWN])
def test_the_record_says_that_no_person_approved_it(
    root: Path, live: Any, answerer: dict[str, str]
) -> None:
    pages, outcome = approve_as(root, live, answerer)
    assert outcome.applied, outcome
    assert folded(pages[1]) and proposal(root).auto_applied
    [record] = read_merge_provenance(root / "wiki")
    assert record["auto_applied"] is True


@pytest.mark.parametrize("answerer", [PERSON, None])
def test_a_persons_approval_is_what_it_was(
    root: Path, live: Any, answerer: dict[str, str] | None
) -> None:
    pages, outcome = approve_as(root, live, answerer, "subject")
    assert outcome.applied, outcome
    assert folded(pages[1]) and not proposal(root).auto_applied
    [record] = read_merge_provenance(root / "wiki")
    assert record["auto_applied"] is False
    assert parse_frontmatter(path_of(root, "alpha").read_text("utf-8"))[0]["subject"] == "one"


# -- Triage approves a small merge ----

ON = "triage:\n  researcher: page-reader\n  auto_settle: [merge]\n"
APPROVE = {"kind": "merge", "answer_class": "approve", "small_and_safe": True}


@pytest.fixture(autouse=True)
def invented_figures(monkeypatch: pytest.MonkeyPatch) -> None:
    """The invented agreements have no answers in the store, which would withdraw them."""
    for module in (triage, triage_measure):
        monkeypatch.setattr(module, "live_comparison", lambda *a, **k: [])


def queue_fold(root: Path, live: Any, sources: tuple[str, ...] = ("beta",)) -> list[Path]:
    """A proposal to fold *sources* into alpha, in a wiki where a third page links to beta."""
    pages = [write(root, name) for name in ("alpha", *sources)]
    write(root, "develop", body=f"See [[{page_id('beta')}]].")
    merge(
        root,
        live,
        merge_target_name=page_id("alpha"),
        sources=[str(p) for p in pages],
        write_kind="fold-into-existing",
        draft_merged_body=pages[0].read_text("utf-8"),
    )
    init_git_repo(root / "wiki")
    return pages


def ready(root: Path, live: Any, client: FakeClient, value: str = "approve") -> list[Path]:
    configure(root, ON + ALL)
    pages = queue_fold(root, live)
    measured(live, **APPROVE)
    client.replies = [reply(value)]
    return pages


def settled(root: Path, live: Any, client: FakeClient) -> tuple[list[Path], str]:
    """The merge, approved by triage and applied; its pages and its id."""
    pages = ready(root, live, client)
    report = run(live)
    assert [o.action for o in report.outcomes] == ["settled"], report.to_dict()
    [outcome] = ingest(live).outcomes
    assert outcome.applied, outcome
    return pages, str(outcome.decision_id)


def wiki(root: Path) -> dict[str, Any]:
    return {
        p.name: parse_frontmatter(p.read_text("utf-8")) for p in (root / "wiki").glob("[!_]*.md")
    }


def unfold(root: Path, page: Path) -> int:
    return cli.main(["decisions", "unfold", page.stem, "--path", str(root), "--apply"])


def left(root: Path, live: Any, why: str) -> None:
    """One run leaves the merge to a person for the reason *why*, with a recommendation."""
    report = run(live)
    assert dict(report.not_settled) == {why: 1}, report.to_dict()
    assert [o.action for o in report.outcomes] == ["recommended"]
    assert answers(root) == [] and not (root / "wiki" / SETTLED_FILENAME).exists()


def test_a_settled_merge_is_applied_and_unfold_puts_every_page_back(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = ready(root, live, client)
    before = wiki(root)
    assert run(live).competence_settled == 1
    [answered] = answers(root)
    assert "verdict: approve\n" in answered.read_text("utf-8")
    [outcome] = ingest(live).outcomes
    assert outcome.applied, outcome
    assert folded(pages[1]) and wiki(root) != before
    [record] = read_merge_provenance(root / "wiki")
    assert record["auto_applied"] is True and proposal(root).auto_applied
    assert held_by(pages[:1]) == outcome.decision_id

    assert REVERSIBLE_ANSWERS[("merge", "approve")] == "athenaeum decisions unfold"
    capsys.readouterr()
    assert unfold(root, pages[1]) == 0
    assert "no longer held" in capsys.readouterr().out
    assert wiki(root) == before
    assert held_by(pages) == ""
    # The reader was wrong about it, which counts against it.
    [entry] = triage.settling_now(live, load_config(root), measured=True)
    assert (entry["counted"], entry["agreed"]) == (41, 40)


def test_a_merge_of_pages_that_were_unfolded_is_left_to_a_person(
    root: Path, live: Any, client: FakeClient
) -> None:
    pages, _ = settled(root, live, client)
    assert unfold(root, pages[1]) == 0
    measured(live, 200, **APPROVE)
    merge(
        root,
        live,
        merge_target_name=page_id("beta"),
        sources=[str(p) for p in reversed(pages)],
        write_kind="fold-into-existing",
        draft_merged_body=pages[1].read_text("utf-8"),
    )
    report = run(live)
    assert dict(report.not_settled) == {"merge_of_these_pages_taken_back_before": 1}


def test_a_merge_that_a_person_approved_and_undid_is_left_to_a_person(
    root: Path, live: Any, client: FakeClient
) -> None:
    configure(root, ON + ALL)
    pages = queue_fold(root, live)
    measured(live, **APPROVE)
    write_decision_answer(
        live, decision_id=proposal(root).id, decision_type="merge", verdict="approve",
        answerer=PERSON,
    )
    [outcome] = ingest(live).outcomes
    assert outcome.applied and unfold(root, pages[1]) == 0
    merge(
        root,
        live,
        merge_target_name=page_id("alpha"),
        sources=[str(p) for p in pages],
        write_kind="fold-into-existing",
        draft_merged_body=pages[0].read_text("utf-8"),
    )
    client.replies = [reply("approve")]
    report = run(live)
    assert dict(report.not_settled) == {"merge_of_these_pages_taken_back_before": 1}


def test_pages_stay_held_until_every_folded_page_is_restored(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(root, ON + ALL)
    pages = queue_fold(root, live, ("beta", "gamma"))
    before = wiki(root)
    measured(live, **APPROVE)
    client.replies = [reply("approve")]
    assert run(live).competence_settled == 1 and ingest(live).applied == 1
    assert unfold(root, pages[1]) == 0
    assert "still held" in capsys.readouterr().out and held_by(pages[:1])
    assert unfold(root, pages[2]) == 0
    assert held_by(pages) == "" and wiki(root) == before


@pytest.mark.parametrize("value", ["reject", "attach-as-subpage", "already-merged"])
def test_every_other_answer_to_a_merge_stays_a_recommendation(
    root: Path, live: Any, client: FakeClient, value: str
) -> None:
    ready(root, live, client, value)
    measured(live, **{**APPROVE, "answer_class": value})
    left(root, live, "answer_not_reversible")
    assert item_of(live, "merge")["presentation"]["recommendation"]["value"] == value


def test_giving_up_a_value_is_never_settled(root: Path, live: Any, client: FakeClient) -> None:
    ready(root, live, client)
    config = load_config(root)
    reader = build_page_reader(
        live, first=triage.coordinate_request_researcher, config=config, max_items=1, max_usd=1.0
    )
    settling = triage._Settling(
        live, config, reader, triage.PageMap(live), triage.TriageReport(), dry_run=False
    )
    item = item_of(live, "merge")
    assert triage.answer_class(item, ACCEPT_LOSS_VERDICT) == "approve"
    why, _given, _fp = settling._check(item, item, ACCEPT_LOSS_VERDICT, "high", {}, "")
    assert why == "answer_not_reversible"


# -- What is counted ----


@pytest.mark.parametrize(
    "other",
    [
        {"answer_class": "reject", "small_and_safe": True},
        {"answer_class": "approve", "small_and_safe": False},
        {"answer_class": "approve", "small_and_safe": None},
    ],
    ids=["rejections", "larger-merges", "not-judged"],
)
def test_only_agreement_on_approving_small_merges_counts(
    root: Path, live: Any, client: FakeClient, other: dict[str, Any]
) -> None:
    configure(root, ON + ALL)
    queue_fold(root, live)
    measured(live, 39, **APPROVE)
    for n in range(100, 500):
        version = configured_version(load_config(root))
        fields = {"kind": "merge", "researcher_version": version, **other}
        append_agreement(live, row(n, "agree", **fields))
    client.replies = [reply("approve")]
    left(root, live, "bar_not_met")
    append_agreement(live, row(39, "agree", **APPROVE, researcher_version=version))
    assert run(live).competence_settled == 1


# -- Which merge ----


def test_a_merge_that_is_not_small_and_safe_is_left(
    root: Path, live: Any, client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decided by the function that the measurement uses, and by nothing else."""
    pages = ready(root, live, client)
    pages[1].write_text(pages[1].read_text("utf-8") + "Write to beta@example.com.\n", "utf-8")
    left(root, live, "merge_not_small_and_safe")
    assert triage_measure.merge_is_small_and_safe is triage_merge_safety.merge_is_small_and_safe


def test_the_measurements_own_function_is_asked(
    root: Path, live: Any, client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(root, live, client)
    monkeypatch.setattr(triage_merge_safety, "merge_is_small_and_safe", lambda *a, **k: False)
    left(root, live, "merge_not_small_and_safe")


def test_a_merge_that_writes_a_new_page_cannot_be_unfolded_and_is_left(
    root: Path, live: Any, client: FakeClient
) -> None:
    configure(root, ON + ALL)
    merge(root, live)
    measured(live, **APPROVE)
    client.replies = [reply("approve")]
    assert merge_is_small_and_safe(item_of(live, "merge"), live)
    left(root, live, "answer_not_reversible")


def test_a_page_with_a_contact_record_outside_the_wiki_is_left(
    root: Path, live: Any, client: FakeClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fold joins those records too, and unfolding does not part them."""
    ready(root, live, client)
    contacts = tmp_path / "contacts"
    contacts.mkdir()
    (contacts / "one.md").write_text(f"---\nuid: {KEYS['beta']}\n---\n", "utf-8")
    monkeypatch.setattr(
        triage_merge_safety, "resolve_contacts_destination", lambda *a, **k: contacts
    )
    left(root, live, "page_with_a_contact_record")


def test_a_page_held_by_another_settled_answer_is_left(
    root: Path, live: Any, client: FakeClient
) -> None:
    ready(root, live, client)
    held = Settled("another", "coordinate", "apart", "high", "v", {KEYS["beta"]: "h"})
    append_settled(live, held)
    assert dict(run(live).not_settled) == {"page_held_by_another_settled_answer": 1}
    assert answers(root) == []


def edit(page: Path) -> None:
    page.write_text(page.read_text("utf-8") + "Another invented line.\n", "utf-8")


@pytest.mark.parametrize("which", [0, 1], ids=["target", "source"])
def test_a_page_edited_after_it_was_read_blocks_the_submission(
    root: Path, live: Any, client: FakeClient, which: int
) -> None:
    pages = ready(root, live, client)

    def meanwhile(params: dict[str, Any]) -> str:
        edit(pages[which])
        return reply("approve")

    client.replies = [meanwhile]
    report = run(live)
    assert report.competence_settled == 0 and answers(root) == []
    assert set(report.not_settled) <= {"page_changed_since_it_was_judged", "item_changed"}
    assert report.not_settled


@pytest.mark.parametrize("which", [0, 1], ids=["target", "source"])
def test_a_page_edited_before_the_answer_is_applied_blocks_it(
    root: Path, live: Any, client: FakeClient, which: int
) -> None:
    pages = ready(root, live, client)
    assert run(live).competence_settled == 1
    edit(pages[which])
    before = wiki(root)
    [outcome] = ingest(live).outcomes
    assert (outcome.applied, outcome.error_code) == (False, "settled_answer_refused")
    assert "page_changed_since_it_was_judged" in outcome.message
    assert wiki(root) == before and not proposal(root).resolved


@pytest.mark.parametrize("stop", ["disagreement", "unlisted", "accept-loss", "human"])
def test_a_waiting_approval_is_checked_again_before_it_is_applied(
    root: Path, live: Any, client: FakeClient, stop: str
) -> None:
    ready(root, live, client)
    assert run(live).competence_settled == 1
    [path] = answers(root)
    text = path.read_text("utf-8")
    if stop == "disagreement":
        version = configured_version(load_config(root))
        for n in (90, 91, 92):
            append_agreement(live, row(n, "disagree", **APPROVE, researcher_version=version))
    elif stop == "unlisted":
        configure(root, "triage:\n  researcher: page-reader\n" + ALL)
    elif stop == "accept-loss":
        path.write_text(
            text.replace("verdict: approve\n", f"verdict: {ACCEPT_LOSS_VERDICT}\n"), "utf-8"
        )
    else:
        path.write_text(text.replace("kind: agent", "kind: human"), "utf-8")
    before = wiki(root)
    [outcome] = ingest(live).outcomes
    assert (outcome.applied, outcome.error_code) == (False, "settled_answer_refused")
    assert wiki(root) == before
    # It is a person's now, and triage does not approve it a second time.
    assert run(live).competence_settled == 0 and len(answers(root)) == 1


@pytest.mark.parametrize("verdict", ["approve", "reject"])
def test_a_persons_answer_goes_first_and_frees_the_pages(
    root: Path, live: Any, client: FakeClient, verdict: str
) -> None:
    pages = ready(root, live, client)
    [outcome] = [o for o in run(live).outcomes if o.action == "settled"]
    assert held_by(pages) == outcome.decision_id
    write_decision_answer(
        live,
        decision_id=outcome.decision_id,
        decision_type="merge",
        verdict=verdict,
        answerer=PERSON,
    )
    ingest(live)
    assert proposal(root).resolved and not proposal(root).auto_applied
    assert folded(pages[1]) is (verdict == "approve")
    assert held_by(pages) == ""


# -- What is said about it ----


def test_a_settled_merge_is_sampled_and_counted_by_itself(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = ready(root, live, client)
    assert cli.main(["triage", "run", "--path", str(root), "--json"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["settled_by_kind"] == {"merge": 1} and said["competence_settled"] == 1
    [sample] = read_calibration_ledger(live)
    assert (sample["item_kind"], sample["answer_class"]) == ("merge", "approve")
    assert {Path(s).name for s in sample["sources"]} >= {pages[1].name}


def test_a_dry_run_names_the_merges_and_writes_nothing(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    ready(root, live, client)
    configure(root, "triage:\n  researcher: page-reader\n" + ALL)
    run(live)
    configure(root, ON + ALL)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert cli.main(["triage", "run", "--path", str(root), "--dry-run"]) == 0
    assert "1 would be settled\n  merge: 1\n" in capsys.readouterr().out
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_a_fold_question_is_never_settled(root: Path, live: Any, client: FakeClient) -> None:
    configure(root, ON + ALL)
    fold(root, live)
    measured(live, **APPROVE)
    measured(live, **{**APPROVE, "kind": "question-fold"})
    client.replies = [reply("approve")]
    left(root, live, "kind_not_listed")


def test_challenge_coordinate_names_the_way_back_and_frees_nothing(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    pages, merge_id = settled(root, live, client)
    argv = ["decisions", "challenge-coordinate", merge_id, "--path", str(root)]
    assert cli.main(argv) == 1
    assert "decisions unfold" in capsys.readouterr().err
    assert folded(pages[1]) and held_by(pages[:1]) == merge_id


def test_an_overturned_merge_is_not_confirmed_and_unfold_is_named(
    root: Path,
    live: Any,
    client: FakeClient,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, merge_id = settled(root, live, client)
    [sample] = read_calibration_ledger(live)
    record_audit_review(live, audit_id=sample["id"], human_verdict="overturn")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert cli.main(["triage", "confirm-settled", merge_id, "--path", str(root)]) == 1
    assert "decisions unfold" in capsys.readouterr().err


@pytest.mark.parametrize("extra", ["subject", ""], ids=["to-widen", "plain"])
def test_a_fold_question_ratified_by_an_agent_is_not_a_persons_approval(
    root: Path, live: Any, extra: str
) -> None:
    pages = [write(root, n, extra and f"{extra}: {n}\n") for n in ("alpha", "beta")]
    fold(root, live)
    init_git_repo(root / "wiki")
    write_decision_answer(
        live,
        decision_id=item_of(live)["id"],
        decision_type="question",
        verdict="approve",
        answerer=AGENT,
    )
    for _ in range(2):  # a second pass changes nothing
        assert cli.main(["ingest-answers", "--path", str(root)]) == 0
        assert any(folded(p) for p in pages) is not bool(extra)
        # What only a person may widen waits in the queue for one.
        assert proposal(root).resolved is not bool(extra)
    assert [r["auto_applied"] for r in read_merge_provenance(root / "wiki")] == (
        [] if extra else [True]
    )
