# SPDX-License-Identifier: Apache-2.0
"""How often the triage researcher agrees with the operator (athenaeum#4360).

The live store and the snapshot are two invented stores in a temporary folder:
items are raised by the engine's own producers, the store is copied, and the
answers are given in the live one. The model client is always a fake.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli, spend, storage, triage_measure, triage_researcher
from athenaeum.answers import parse_pending_questions_text
from athenaeum.calibration import record_audit_review, sample_triage_decision
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.decisions import list_pending_decisions
from athenaeum.pending_merges import parse_pending_merges_text
from athenaeum.storage import load_config
from athenaeum.triage import run_triage
from athenaeum.triage_agreement import (
    AGREEMENT_FILENAME,
    Evidence,
    agreement,
    agreement_report,
    agreement_row,
    append_agreement,
    read_evidence,
)
from athenaeum.triage_kinds import KINDS, item_kind
from athenaeum.triage_measure import (
    SnapshotRefused,
    collect_labels,
    compare_answers,
    open_snapshot,
)
from athenaeum.triage_merge_safety import merge_is_small_and_safe
from athenaeum.triage_recommendations import (
    append_recommendation,
)
from athenaeum.triage_settings import (
    resolve_triage_min_agreement,
    resolve_triage_min_answers,
)
from tests.test_triage_evidence import (
    ALPHA,
    BETA,
    KEYS,
    ask,
    contradiction,
    coordinate,
    direction,
    fold,
    merge,
    opened,
    page_id,
    path_of,
    raised,
    short_name,
    widen,
    write,
)
from tests.test_triage_researcher import FakeClient

VERSION = "page-reader:invented:model"
FIGURE = {
    "researcher_version": VERSION,
    "kind": "merge",
    "answer_class": "reject",
    "confidence": "high",
}


# -- The bar ----


def row(n: int, outcome: str = "agree", **changes: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "at": "2026-12-27T10:00:00Z",
        "source": "labels",
        "decision_id": f"item-{n}",
        "kind": "merge",
        "researcher_version": VERSION,
        "answer_class": "reject",
        "confidence": "high",
        "outcome": outcome,
        "answered_at": "2026-12-26T10:00:00Z",
        "seen_before_answering": False,
        "names_a_person": True,
        "small_and_safe": True,
    }
    return agreement_row(**{**fields, **changes})


def rows(agree: int, differ: int = 0, **changes: Any) -> list[dict[str, Any]]:
    return [row(n, "agree" if n < agree else "disagree", **changes) for n in range(agree + differ)]


def figure(found: list[dict[str, Any]], **changes: Any) -> tuple[int, int, bool]:
    got = agreement(Evidence(rows=tuple(found)), **{**FIGURE, **changes})
    return got.counted, got.agreed, got.met


@pytest.mark.parametrize(
    ("agree", "differ", "met"),
    [(38, 2, True), (37, 3, False), (39, 0, False), (40, 0, True), (57, 3, True), (56, 4, False)],
)
def test_the_bar_is_95_percent_of_at_least_40(agree: int, differ: int, met: bool) -> None:
    assert figure(rows(agree, differ)) == (agree + differ, agree, met)


@pytest.mark.parametrize(
    "other",
    [
        {"researcher_version": "page-reader:invented:other"},
        {"answer_class": "approve"},
        {"confidence": "medium"},
        {"confidence": "low"},
        {"kind": "coordinate"},
        {"source": "live"},
        {"seen_before_answering": True},
        {"outcome": "declined"},
        {"outcome": "not-measurable"},
    ],
)
def test_a_row_of_another_figure_is_not_counted(other: dict[str, Any]) -> None:
    assert figure([*rows(39), row(39)]) == (40, 40, True)
    assert figure([*rows(39), row(39, **other)]) == (39, 39, False)


def test_a_disagreement_counts_even_when_it_was_seen_first() -> None:
    seen = [row(n, "disagree", seen_before_answering=True, source="live") for n in (90, 91, 92)]
    assert figure([*rows(40), *seen]) == (43, 40, False)


def test_an_item_counts_once_and_a_disagreement_wins() -> None:
    twice = [*rows(39), *rows(39)]
    assert figure(twice) == (39, 39, False)
    assert figure([*rows(40), row(0, "disagree"), row(1, "disagree"), row(2, "disagree")]) == (
        40,
        37,
        False,
    )


def test_a_withdrawn_agreement_is_not_counted_and_a_disagreement_stays() -> None:
    gone = [row(0, "withdrawn"), row(40, "withdrawn")]
    assert figure([*rows(40, 1), *gone]) == (40, 39, True)


def test_small_and_safe_narrows_a_merge_figure() -> None:
    mixed = [
        *rows(40),
        row(50, small_and_safe=False),
        row(51, small_and_safe=None),
        row(52, "disagree", small_and_safe=False),
        row(53, "disagree", small_and_safe=None),
    ]
    assert figure(mixed) == (44, 42, True)
    # Not knowing whether a merge was safe keeps out an agreement only.
    assert figure(mixed, small_and_safe=True) == (41, 40, True)


def test_the_thresholds_can_be_raised_and_not_lowered(caplog: pytest.LogCaptureFixture) -> None:
    lower = {"triage": {"min_agreement": 0.5123, "min_answers": 3}}
    assert resolve_triage_min_agreement(lower) == 0.95
    assert resolve_triage_min_answers(lower) == 40
    assert "triage.min_agreement is 0.5123" in caplog.text
    assert "triage.min_answers is 3" in caplog.text
    assert figure(rows(37, 3), config=lower) == (40, 37, False)
    higher = {"triage": {"min_agreement": 0.97, "min_answers": 100}}
    assert figure(rows(97, 3), config=higher) == (100, 97, True)
    assert figure(rows(96, 4), config=higher) == (100, 96, False)
    assert figure(rows(99), config=higher) == (99, 99, False)


@pytest.mark.parametrize("value", [95, 1.01, "0.95", True, float("nan"), float("inf")])
def test_a_share_that_makes_no_sense_is_refused(value: Any) -> None:
    with pytest.raises(ValueError, match=r"triage\.min_agreement"):
        resolve_triage_min_agreement({"triage": {"min_agreement": value}})


@pytest.mark.parametrize("value", [40.5, "40", True])
def test_a_count_that_is_not_whole_is_refused(value: Any) -> None:
    with pytest.raises(ValueError, match=r"triage\.min_answers"):
        resolve_triage_min_answers({"triage": {"min_answers": value}})


# -- Two stores ----


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    for name in (
        "ATHENAEUM_TRIAGE_MODEL",
        "ATHENAEUM_LLM_PROVIDER",
        "ATHENAEUM_TRIAGE_LLM_PROVIDER",
        "ATHENAEUM_SPEND_MAX_USD_PER_RUN",
        "ATHENAEUM_SPEND_MAX_USD_PER_DAY",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    (path / "wiki").mkdir(parents=True)
    (path / "raw").mkdir()
    return path


@pytest.fixture
def live(root: Path) -> Iterator[Any]:
    with opened(root) as facade:
        yield facade


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    fake = FakeClient()
    monkeypatch.setattr(triage_researcher, "build_llm_client", lambda *a, **k: fake)
    return fake


def reply(value: str, confidence: str = "high") -> str:
    return json.dumps(
        {
            "value": value,
            "confidence": confidence,
            "rationale": "The pages say so.",
            "evidence": [{"page": ALPHA, "quote": "Invented note about alpha."}],
        }
    )


def snap(root: Path) -> Path:
    """An earlier copy of the store as it is now."""
    copy = root.parent / "snapshot"
    shutil.copytree(root, copy, symlinks=True)
    return copy


def coordinates(alpha: str = "one", beta: str = "two", **others: tuple[str, str]) -> str:
    dimensions = {"subject": (alpha, beta), **others}
    return json.dumps(
        {
            "answers": [
                {
                    "pair": f"{ALPHA}+{BETA}",
                    "dimensions": {
                        name: {ALPHA: a, BETA: b} for name, (a, b) in dimensions.items()
                    },
                }
            ]
        }
    )


ANSWERS = {
    "merge": "reject",
    "coordinate": coordinates(),
    "question-contradiction": "no conflict",
    "question-direction": "no conflict",
    "question-fold": "reject",
    "question-short-name": KEYS["develop"],
    "question-widen": "guideline",
    "question-other": "The second one, since the move.",
}


def items(live: Any) -> dict[str, dict[str, Any]]:
    return {str(item_kind(i)): i for i in list_pending_decisions(live)}


def answer(root: Path, item: dict[str, Any], verdict: str = "", **flags: str) -> None:
    """Answer *item* the way a person does, with ``decisions answer``."""
    given = verdict or ANSWERS[str(item_kind(item))]
    extra = [part for k, v in flags.items() for part in (f"--{k.replace('_', '-')}", v)]
    argv = ["decisions", "answer", "--path", str(root), "--id", item["id"]]
    argv += ["--type", item["type"], "--answer", json.dumps({"verdict": given}), *extra]
    assert cli.main(argv) == 0


def labels_of(live: Any, copy: Path) -> Any:
    with open_snapshot(copy, live) as snapshot:
        return collect_labels(live, snapshot)


def tree(folder: Path) -> dict[str, Any]:
    """Every path below *folder*, with its bytes, mode and time."""
    found = {}
    for path in sorted(folder.rglob("*")):
        state = path.lstat()
        content = path.read_bytes() if path.is_file() else b""
        found[str(path.relative_to(folder))] = (state.st_mode, state.st_mtime_ns, content)
    return found


def labels_cli(
    root: Path, copy: Path, capsys: pytest.CaptureFixture[str], name: str = "labels.jsonl"
) -> Path:
    out = root.parent / name
    argv = ["triage", "labels", "--path", str(root), "--snapshot", str(copy)]
    assert cli.main([*argv, "--out", str(out)]) == 0
    capsys.readouterr()
    return out


def measure_cli(
    root: Path, copy: Path, labels: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> dict[str, Any]:
    capsys.readouterr()
    argv = ["triage", "measure", "--path", str(root), "--snapshot", str(copy)]
    assert cli.main([*argv, "--labels", str(labels), "--json", *extra]) == 0
    return json.loads(capsys.readouterr().out)


def report_cli(root: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    capsys.readouterr()
    assert cli.main(["triage", "report", "--path", str(root), "--json"]) == 0
    return json.loads(capsys.readouterr().out)["agreement"]


def stored(live: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in read_evidence(live).rows]


def everything(root: Path, live: Any) -> None:
    for raise_it in (merge, coordinate, contradiction, direction, fold, short_name):
        raise_it(root, live)
    ask(root, "Which of the two is current?")


# -- Labels ----


def test_labels_lists_what_was_open_and_has_been_answered(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_client(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no client may be constructed")

    monkeypatch.setattr(triage_researcher, "build_llm_client", no_client)
    everything(root, live)
    copy = snap(root)
    asked = items(live)
    unanswered = asked.pop("question-direction")
    for kind, item in asked.items():
        named = {"answerer_id": "robin", "answerer_kind": "human"} if kind == "merge" else {}
        answer(root, item, **named)
    before = tree(root), tree(copy)

    out = labels_cli(root, copy, capsys)

    lines = {row["kind"]: row for row in map(json.loads, out.read_text("utf-8").splitlines())}
    assert set(lines) == set(asked)
    for kind, line in lines.items():
        assert set(line) == {"id", "kind", "answer", "answered_at", "names_a_person"}
        assert line["id"] == asked[kind]["id"] and line["id"] != unanswered["id"]
        assert line["answer"] == ANSWERS[kind]
        assert line["answered_at"].endswith("Z")
        assert line["names_a_person"] is (kind == "merge")
    assert (tree(root), tree(copy)) == before
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_labels_says_that_pruning_is_the_operators_job(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    copy = snap(root)
    answer(root, items(live)["question-contradiction"])
    capsys.readouterr()
    argv = ["triage", "labels", "--path", str(root), "--snapshot", str(copy)]
    assert cli.main([*argv, "--out", str(root.parent / "l.jsonl")]) == 0
    said = capsys.readouterr().out
    assert "1 of the listed answers name no person" in said and "delete every answer" in said
    for command in ("labels", "measure"):
        with pytest.raises(SystemExit):
            cli.main(["triage", "--help"])
        shown = " ".join(capsys.readouterr().out.split())
        assert command in shown
        assert "Reading" in shown and "your job" in shown
    guide = " ".join(Path("docs/guides/decisions.md").read_text("utf-8").split())
    assert "Reading and pruning the file is your job" in guide


@pytest.mark.parametrize("place", ["existing", "live", "snapshot"])
def test_labels_writes_only_a_new_file_outside_both_stores(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str], place: str
) -> None:
    contradiction(root, live)
    copy = snap(root)
    out = {
        "existing": root.parent / "mine.jsonl",
        "live": root / "labels.jsonl",
        "snapshot": copy / "labels.jsonl",
    }[place]
    if place == "existing":
        out.write_text("pruned\n", encoding="utf-8")
    argv = ["triage", "labels", "--path", str(root), "--snapshot", str(copy), "--out", str(out)]
    assert cli.main(argv) == 1
    assert "error:" in capsys.readouterr().err
    assert out.read_text("utf-8") == "pruned\n" if place == "existing" else not out.exists()


#: The day before the items are raised: a day of slack is allowed for a time zone.
DAY = date.today() - timedelta(days=1)


def give(
    live: Any, item: dict[str, Any], verdict: str, hour: int, day: date = DAY, **fields: Any
) -> Path:
    """An answer file as given at *hour* of *day*, not applied yet."""
    path = write_decision_answer(
        live, decision_id=item["id"], decision_type=item["type"], verdict=verdict, **fields
    )
    text = path.read_text("utf-8")
    stamp = next(line for line in text.splitlines() if line.startswith("resolved_at:"))
    target = path.with_name(f"{day:%Y%m%d}T{hour}0000Z-{item['type']}-{item['id']}.md")
    given = text.replace(stamp, f"resolved_at: '{day}T{hour}:00:00Z'")
    target.write_text(given, encoding="utf-8")
    path.unlink()
    return target


AGENT = {"answerer": {"id": "helper", "kind": "agent"}}
UNKNOWN = {"answerer": {"id": "someone", "kind": "unknown"}}


def test_only_the_newest_answer_that_was_applied_counts(root: Path, live: Any) -> None:
    merge(root, live)
    copy = snap(root)
    item = items(live)["merge"]
    give(live, item, "approve", 10, **AGENT)
    give(live, item, "approve", 11)
    give(live, item, "reject", 12)
    apply_decision_answers(live)
    # Refused: the item is settled. It is the newest file all the same.
    give(live, item, "approve", 13, date(2098, 1, 1))

    (label,) = labels_of(live, copy).labels
    assert (label.answer, label.answered_at) == ("reject", f"{DAY}T12:00:00Z")


@pytest.mark.parametrize("who", [AGENT, UNKNOWN])
@pytest.mark.parametrize("raise_it", [merge, contradiction])
def test_an_answer_no_person_gave_is_never_listed(
    root: Path, live: Any, raise_it: Callable[..., None], who: dict[str, Any]
) -> None:
    item = raised(root, live, raise_it)
    copy = snap(root)
    verdict = ANSWERS[str(item_kind(item))]
    if raise_it is merge:  # a person's older answer to it was not the one applied
        give(live, item, verdict, 10)
    give(live, item, verdict, 12, **who)
    assert apply_decision_answers(live).applied == 1

    found = labels_of(live, copy)
    assert found.labels == [] and found.skipped == {"not_answered_by_a_person": 1}


@pytest.mark.parametrize(
    "fields",
    [
        {"acted_by": {"id": "helper", "kind": "service", "proof": "none", "channel": "cli"}},
        {"channel": {"host": "athenaeum", "surface": "triage"}},
        {"note": "(decided_by: agent:helper)"},
    ],
)
def test_other_signs_of_an_agent_keep_an_answer_out(
    root: Path, live: Any, fields: dict[str, Any]
) -> None:
    merge(root, live)
    copy = snap(root)
    give(live, items(live)["merge"], "reject", 12, **fields)
    assert apply_decision_answers(live).applied == 1
    assert labels_of(live, copy).labels == []


def test_an_answer_that_is_not_applied_or_was_edited_since_is_not_listed(
    root: Path, live: Any
) -> None:
    contradiction(root, live)
    copy = snap(root)
    give(live, items(live)["question-contradiction"], "A supersedes B", 12)
    assert labels_of(live, copy).skipped == {"still_open": 1}
    apply_decision_answers(live)
    assert len(labels_of(live, copy).labels) == 1
    queue = root / "wiki" / "_pending_questions.md"
    text = queue.read_text("utf-8")
    queue.write_text(text.replace("\nA supersedes B\n", "\nB supersedes A\n"), "utf-8")
    assert labels_of(live, copy).skipped == {"unclear_which_answer": 1}
    queue.write_text(text.rstrip() + "\n\n**Write-back**: held — a page changed\n", "utf-8")
    assert labels_of(live, copy).skipped == {"no_applied_answer": 1}


def test_an_item_that_reads_differently_in_the_snapshot_is_not_listed(
    root: Path, live: Any
) -> None:
    contradiction(root, live)
    merge(root, live)
    copy = snap(root)
    for name, old, new in (
        ("_pending_questions.md", "Invented note", "Another note"),
        ("_pending_merges.md", "look alike", "looked alike once"),
    ):
        queue = copy / "wiki" / name
        text = queue.read_text("utf-8")
        assert old in text
        queue.write_text(text.replace(old, new), "utf-8")
    for item in items(live).values():
        answer(root, item)
    assert labels_of(live, copy).skipped == {"item_changed_since_snapshot": 2}


def test_an_id_that_was_used_before_does_not_bring_back_the_old_answer(
    root: Path, live: Any
) -> None:
    merge(root, live)
    queue = root / "wiki" / "_pending_merges.md"
    as_asked = queue.read_text("utf-8")
    answer(root, items(live)["merge"])
    answered = queue.read_text("utf-8")
    # The same proposal is raised again, and the copy is taken then.
    (root / "wiki" / "_pending_merges_archive.md").write_text(
        answered.replace("# Pending Merges", "# Archived Merges"), "utf-8"
    )
    queue.write_text(as_asked, "utf-8")
    copy = snap(root)
    assert labels_of(live, copy).skipped == {"still_open": 1}
    queue.write_text("# Pending Merges\n", "utf-8")
    assert labels_of(live, copy).skipped == {"answered_before_snapshot": 1}
    shutil.rmtree(copy / "raw")  # nor when the copy holds no answer files
    assert labels_of(live, copy).skipped == {"answered_before_snapshot": 1}


def test_an_answer_older_than_the_item_is_not_taken_for_its_answer(root: Path, live: Any) -> None:
    merge(root, live)
    copy = snap(root)
    shutil.rmtree(copy / "raw")
    # Something settled the item again and left no answer file of its own.
    give(live, items(live)["merge"], "reject", 12, DAY - timedelta(days=30))
    assert apply_decision_answers(live).applied == 1
    assert labels_of(live, copy).skipped == {"no_applied_answer": 1}


def test_archived_answers_are_found(root: Path, live: Any) -> None:
    everything(root, live)
    copy = snap(root)
    asked = items(live)
    for kind in ("merge", "question-other", "question-fold", "question-short-name", "coordinate"):
        answer(root, asked[kind])
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    wiki = root / "wiki"
    pending = parse_pending_questions_text((wiki / "_pending_questions.md").read_text("utf-8"))
    assert asked["question-other"]["id"] not in {q.id for q in pending}
    found = {label.kind: label.answer for label in labels_of(live, copy).labels}
    assert found == {kind: ANSWERS[kind] for kind in found}
    assert set(found) == {
        "merge",
        "question-other",
        "question-fold",
        "question-short-name",
        "coordinate",
    }


# -- The snapshot ----


def test_the_snapshot_must_be_a_separate_copy_of_a_store(root: Path, live: Any) -> None:
    merge(root, live)
    inside = root / "raw" / "copy"
    (inside / "wiki").mkdir(parents=True)
    alias = root.parent / "alias"
    alias.symlink_to(root)
    (root.parent / "wiki").mkdir()  # makes the folder around the store look like one
    for place in (root, alias, inside, root.parent, root.parent / "nowhere"):
        with pytest.raises(SnapshotRefused), open_snapshot(place, live):
            pass


@pytest.mark.parametrize("folder", ["wiki", "raw"])
def test_a_snapshot_whose_folder_is_a_link_out_of_it_is_refused(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str], folder: str
) -> None:
    copy = snap(root)
    shutil.rmtree(copy / folder)
    (copy / folder).symlink_to(root / folder)
    argv = ["triage", "labels", "--path", str(root), "--snapshot", str(copy)]
    assert cli.main([*argv, "--out", str(root.parent / "l.jsonl")]) == 1
    assert "is a link that leaves it" in capsys.readouterr().err


def test_nothing_can_be_written_through_a_snapshot(root: Path, live: Any) -> None:
    merge(root, live)
    copy = snap(root)
    (copy / "athenaeum.yaml").unlink(missing_ok=True)
    before = tree(copy)
    with open_snapshot(copy, live) as snapshot:
        with pytest.raises(storage.AccessDenied):
            append_agreement(snapshot, row(1))
        with pytest.raises(storage.AccessDenied):
            storage.dir_view(copy / "wiki").files.put("x.md", b"x")
    assert tree(copy) == before


def fold_merge(root: Path, live: Any) -> None:
    """Alpha and beta fold into the page of alpha; the draft keeps every value."""
    write(root, "alpha", "owner_team: blue\n")
    write(root, "beta", "owner_team: blue\n")
    draft = path_of(root, "alpha").read_text("utf-8")
    merge(
        root,
        live,
        merge_target_name=ALPHA,
        write_kind="fold-into-existing",
        draft_merged_body=draft,
    )


def test_only_the_snapshots_pages_are_read(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    """The proposals hold the live store's absolute paths, and its pages are folded."""
    fold_merge(root, live)
    contradiction(root, live)
    coordinate(root, live)
    short_name(root, live)
    ask(root, "Is this page current?", source=str(path_of(root, "alpha")))
    copy = snap(root)
    assert str(root) in (copy / "wiki" / "_pending_merges.md").read_text("utf-8")
    asked = items(live)
    answer(root, asked["question-contradiction"])
    answer(root, asked["coordinate"])
    answer(root, asked["question-short-name"], "dismiss")
    answer(root, asked["merge"], "approve")
    live_beta = path_of(root, "beta").read_text("utf-8")
    assert "folded_into" in live_beta
    for name in ("alpha", "beta", "develop"):
        page = path_of(root, name)
        page.write_text(page.read_text("utf-8") + "\nLIVE ONLY\n", "utf-8")
    client.replies = [
        lambda params: reply(
            "approve"
            if '"approve"' in str(params)
            else "dismiss"
            if '"dismiss"' in str(params)
            else "no conflict"
        )
    ]
    out = labels_cli(root, copy, capsys)
    before = tree(copy)

    first = measure_cli(root, copy, out, capsys)

    assert tree(copy) == before
    assert first["items_read"] == len(client.calls) == first["listed"] == 4
    prompts = [call["messages"][0]["content"] for call in client.calls]
    for prompt in prompts:
        assert "LIVE ONLY" not in prompt and "folded_into" not in prompt
        assert "not opened" not in prompt and "file not found" not in prompt
        assert str(root) + "/" not in prompt.replace(str(copy), "")
    kinds = {r["kind"]: r for r in stored(live)}
    assert kinds["merge"]["outcome"] == "agree" and kinds["merge"]["small_and_safe"] is True

    # The same prompts with every live page gone.
    (root / "wiki" / AGREEMENT_FILENAME).unlink()
    for page in (root / "wiki").glob("*-*.md"):
        page.unlink()
    client.calls.clear()
    assert measure_cli(root, copy, out, capsys)["items_read"] == 4
    assert [call["messages"][0]["content"] for call in client.calls] == prompts


def test_a_page_linked_from_the_snapshot_to_the_live_store_is_not_read(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    copy = snap(root)
    answer(root, items(live)["question-contradiction"])
    linked = copy / "wiki" / f"{BETA}.md"
    linked.unlink()
    linked.symlink_to(path_of(root, "beta"))
    report = measure_cli(root, copy, labels_cli(root, copy, capsys), capsys)
    assert report["declined"] == 1 and client.calls == []


def test_the_live_stores_settings_are_used_and_never_the_snapshots(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    merge(root, live)
    (root / "athenaeum.yaml").write_text(
        "models:\n  triage: claude-opus-5\ntriage:\n  max_items_per_run: 1\n", "utf-8"
    )
    copy = snap(root)
    (copy / "athenaeum.yaml").write_text(
        "models:\n  triage: claude-haiku-4-5\ntriage:\n  max_items_per_run: 9\n", "utf-8"
    )
    for item in items(live).values():
        answer(root, item)
    report = measure_cli(root, copy, labels_cli(root, copy, capsys), capsys)
    assert (report["items_read"], report["not_reached"]) == (1, 1)
    assert [c["model"] for c in client.calls] == ["claude-opus-5"]


def test_a_snapshot_whose_settings_lead_outside_it_is_refused(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    copy = snap(root)
    answer(root, items(live)["question-contradiction"])
    out = labels_cli(root, copy, capsys)
    elsewhere = root.parent / "elsewhere"
    elsewhere.mkdir()
    (copy / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    extra:\n"
        f"      surface_root: {elsewhere}\n      backing_store: markdown\n"
        "      corpus_policy: {embedded: true, recallable: true}\n",
        "utf-8",
    )
    argv = ["triage", "measure", "--path", str(root), "--snapshot", str(copy)]
    assert cli.main([*argv, "--labels", str(out)]) == 1
    assert "outside the snapshot" in capsys.readouterr().err
    assert client.calls == [] and stored(live) == []


# -- The labels file, read back ----


def test_a_line_that_is_not_the_stores_own_is_refused(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    everything(root, live)
    copy = snap(root)
    asked = items(live)
    for kind in ("merge", "question-contradiction", "question-fold"):
        answer(root, asked[kind])
    out = labels_cli(root, copy, capsys)
    lines = {row["kind"]: row for row in map(json.loads, out.read_text("utf-8").splitlines())}
    kept, changed, deleted = (
        lines[k] for k in ("merge", "question-contradiction", "question-fold")
    )
    text = [
        json.dumps(kept),
        json.dumps(kept),  # twice is once
        json.dumps({**changed, "answer": "A supersedes B"}),
        json.dumps({**changed, "names_a_person": True}),
        json.dumps({**changed, "names_a_person": 0}),
        json.dumps({**changed, "more": 1}),
        json.dumps({**changed, "answered_at": "2026-01-01T00:00:00Z"}),
        json.dumps({**kept, "id": asked["question-direction"]["id"]}),
        "[1]",
        "not json",
        "",
    ]
    out.write_text("\n".join(text) + "\n", "utf-8")
    report = measure_cli(root, copy, out, capsys)
    assert (report["listed"], report["refused_lines"]) == (1, 8)
    assert [r["id"] for r in stored(live)] == [kept["id"]]
    assert deleted["id"] not in str(stored(live))
    assert client.calls and len(client.calls) == 1


def test_a_label_no_longer_counts_once_the_item_is_answered_again(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    fold_merge(root, live)
    queue = root / "wiki" / "_pending_merges.md"
    as_asked = queue.read_text("utf-8")
    copy = snap(root)
    item = items(live)["merge"]
    give(live, item, "reject", 12)
    apply_decision_answers(live)
    client.replies = [reply("reject")]
    out = labels_cli(root, copy, capsys)
    assert measure_cli(root, copy, out, capsys)["agree"] == 1
    merged = {"researcher_version": triage_researcher.configured_version(), "kind": "merge"}
    asked = {**merged, "answer_class": "reject", "confidence": "high"}
    assert agreement(read_evidence(live), **asked).agreed == 1

    # It is raised again, and the person now decides the other way.
    queue.write_text(as_asked, "utf-8")
    answer(root, items(live)["merge"], "attach-as-subpage")
    assert report_cli(root, capsys)["figures"][0]["agreed"] == 0
    again = measure_cli(root, copy, out, capsys)
    assert (again["refused_lines"], again["listed"]) == (1, 0)
    assert agreement(read_evidence(live), **asked).agreed == 0
    fresh = measure_cli(root, copy, labels_cli(root, copy, capsys, "again.jsonl"), capsys)
    assert fresh["disagree"] == 1 and len(client.calls) == 2


# -- Limits, and a run that stops ----


def test_a_run_stopped_by_a_limit_goes_on_and_pays_for_nothing_twice(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    for raise_it in (merge, contradiction, fold):
        raise_it(root, live)
    copy = snap(root)
    for item in items(live).values():
        answer(root, item)
    out = labels_cli(root, copy, capsys)

    first = measure_cli(root, copy, out, capsys, "--limit", "2")
    assert (first["items_read"], first["not_reached"], first["agree"]) == (2, 1, 2)
    second = measure_cli(root, copy, out, capsys)
    assert (second["items_read"], second["already_measured"], second["agree"]) == (1, 2, 1)
    third = measure_cli(root, copy, out, capsys)
    assert (third["items_read"], third["already_measured"]) == (0, 3)
    assert len(client.calls) == 3 and len(stored(live)) == 3
    booked = spend.read_ledger(spend.resolve_ledger_path(None))
    assert [r["run_type"] for r in booked] == ["triage", "triage"]
    assert first["cost_usd"] > 0

    # Another model is another researcher.
    (root / "athenaeum.yaml").write_text("models:\n  triage: claude-opus-5\n", "utf-8")
    assert measure_cli(root, copy, out, capsys)["items_read"] == 3
    assert len({r["researcher_version"] for r in stored(live)}) == 2


def test_the_dollar_limit_and_the_spend_ceiling_stop_a_measurement(
    root: Path,
    live: Any,
    client: FakeClient,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client.usage = (100_000, 10_000)
    for raise_it in (merge, contradiction, fold):
        raise_it(root, live)
    copy = snap(root)
    for item in items(live).values():
        answer(root, item)
    out = labels_cli(root, copy, capsys)
    (root / "athenaeum.yaml").write_text("triage:\n  max_usd_per_run: 0.1\n", "utf-8")
    assert measure_cli(root, copy, out, capsys)["not_reached"] == 2
    asked_of: list[Any] = []

    def ceiling(usage: Any, *, store: Any, **kwargs: Any) -> str:
        asked_of.append(store.directory())
        return "reached"

    monkeypatch.setattr(spend, "ceiling_tripped", ceiling)
    assert measure_cli(root, copy, out, capsys)["not_reached"] == 2
    assert asked_of == [root, root]  # the live store's batches count, not the snapshot's


def test_an_interrupted_run_keeps_its_rows_and_books_its_calls(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    for raise_it in (merge, contradiction):
        raise_it(root, live)
    copy = snap(root)
    for item in items(live).values():
        answer(root, item)
    out = labels_cli(root, copy, capsys)
    good = client.replies[0]
    client.replies = [good, KeyboardInterrupt()]
    argv = ["triage", "measure", "--path", str(root), "--snapshot", str(copy)]
    with pytest.raises(KeyboardInterrupt):
        cli.main([*argv, "--labels", str(out)])
    assert len(stored(live)) == 1
    assert len(spend.read_ledger(spend.resolve_ledger_path(None))) == 1
    client.replies = [good]
    assert measure_cli(root, copy, out, capsys)["already_measured"] == 1
    assert len(stored(live)) == 2


def test_a_failed_reply_stores_nothing_and_is_tried_again(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    copy = snap(root)
    answer(root, items(live)["question-contradiction"])
    out = labels_cli(root, copy, capsys)
    good = client.replies[0]
    client.replies = ["nonsense"]
    assert measure_cli(root, copy, out, capsys)["failed"] == 1
    assert stored(live) == []
    client.replies = [good]
    assert measure_cli(root, copy, out, capsys)["agree"] == 1


def test_an_unusable_reader_is_an_error_and_not_another_researcher(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    copy = snap(root)
    answer(root, items(live)["question-contradiction"])
    out = labels_cli(root, copy, capsys)
    (root / "athenaeum.yaml").write_text("models:\n  triage: unpriced\n", "utf-8")
    argv = ["triage", "measure", "--path", str(root), "--snapshot", str(copy)]
    assert cli.main([*argv, "--labels", str(out)]) == 1
    assert "has no price" in capsys.readouterr().err
    assert stored(live) == []


# -- Seen before answering ----


def recommend(root: Path, live: Any, client: FakeClient) -> None:
    """One pass of the page reader over the live queue."""
    reader = triage_researcher.build_page_reader(
        live, first=lambda *a, **k: None, config=None, max_items=50, max_usd=1.0
    )
    assert run_triage(live, researcher=reader).competence_recommended


def test_a_labelled_item_with_an_earlier_recommendation_is_marked_as_seen(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    merge(root, live)
    copy = snap(root)
    item = items(live)["question-contradiction"]
    append_recommendation(
        live,
        {
            "at": "2026-01-01T00:00:00Z",
            "id": item["id"],
            "kind": "question-contradiction",
            "researcher_version": "an older one",
            "value": "no conflict",
        },
    )
    for one in items(live).values():
        answer(root, one)
    measure_cli(root, copy, labels_cli(root, copy, capsys), capsys)
    seen = {r["kind"]: r["seen_before_answering"] for r in stored(live) if r["source"] == "labels"}
    assert seen == {"question-contradiction": True, "merge": False}


def test_a_recommendation_ledger_that_cannot_be_read_does_not_pass_for_an_empty_one(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    copy = snap(root)
    item = items(live)["question-contradiction"]
    answer(root, item)
    ledger = root / "wiki" / "_triage_recommendations.jsonl"
    ledger.write_text(f'{{"at": "2026-01-01T00:00:00Z", "id": "{item["id"]}", "va\n', "utf-8")
    measure_cli(root, copy, labels_cli(root, copy, capsys), capsys)
    assert [r["seen_before_answering"] for r in stored(live)] == [True]


@pytest.mark.parametrize(
    ("verdict", "outcome"), [("no conflict", "agree"), ("A supersedes B", "disagree")]
)
def test_a_live_answer_after_a_recommendation_is_compared_and_marked_as_seen(
    root: Path,
    live: Any,
    client: FakeClient,
    capsys: pytest.CaptureFixture[str],
    verdict: str,
    outcome: str,
) -> None:
    contradiction(root, live)
    recommend(root, live, client)
    assert triage_measure.live_comparison(live) == []  # nobody has answered yet
    item = items(live)["question-contradiction"]
    answer(root, item, verdict, shown_fingerprint=item["fingerprint"])

    # The report counts it before any row is stored, and stores none.
    (shown,) = report_cli(root, capsys)["figures"]
    assert stored(live) == []
    differs = int(outcome == "disagree")
    assert (shown["counted"], shown["agreed"], shown["seen_before_answering"]) == (differs, 0, 1)

    assert triage_measure.save_live_comparison(live) == 1
    assert triage_measure.save_live_comparison(live) == 0
    (kept,) = stored(live)
    assert (kept["source"], kept["outcome"]) == ("live", outcome)
    assert kept["seen_before_answering"] is True and kept["answer_class"] == "no-conflict"


def rename_beta(root: Path, live: Any) -> dict[str, Any]:
    """A page's title is part of a merge item, so the item is now another one."""
    page = path_of(root, "beta")
    page.write_text(page.read_text("utf-8").replace("name: beta", "name: bravo"), "utf-8")
    return items(live)["merge"]


def test_an_answer_to_another_state_of_the_item_is_not_compared(
    root: Path, live: Any, client: FakeClient
) -> None:
    merge(root, live)
    recommend(root, live, client)  # reject
    before = items(live)["merge"]["fingerprint"]
    assert rename_beta(root, live)["fingerprint"] != before
    client.replies = ['{"decline": "not-enough-evidence"}']
    reader = triage_researcher.build_page_reader(
        live, first=lambda *a, **k: None, config=None, max_items=50, max_usd=1.0
    )
    assert run_triage(live, researcher=reader).competence_declined == 1
    answer(root, items(live)["merge"], "approve")
    assert triage_measure.live_comparison(live) == []


def test_a_change_that_no_pass_has_seen_does_not_hide_a_disagreement(
    root: Path, live: Any, client: FakeClient
) -> None:
    merge(root, live)
    recommend(root, live, client)
    item = rename_beta(root, live)
    answer(root, item, "approve", shown_fingerprint=item["fingerprint"])
    (compared,) = triage_measure.live_comparison(live)
    assert compared["outcome"] == "disagree"


# -- Small and safe ----


def judged(root: Path, live: Any) -> bool:
    return merge_is_small_and_safe(items(live)["merge"], live)


def test_a_small_clean_merge_is_small_and_safe(root: Path, live: Any) -> None:
    fold_merge(root, live)
    assert judged(root, live) is True


def add(root: Path, name: str, front: str = "", text: str = "") -> None:
    page = path_of(root, name)
    page.write_text(page.read_text("utf-8").replace("---\n", f"---\n{front}", 1) + text, "utf-8")


@pytest.mark.parametrize(
    ("front", "text"),
    [
        ("pii: true\n", ""),
        ("memory_class: axiom\n", ""),
        ("memory_class: guideline\n", ""),  # beta alone has a class
        ("", "Call +1 415 555 0132 about it.\n"),
        ("", "Write to alpha@example.com about it.\n"),
        ("region: north\n", ""),  # the draft does not carry it
        ("status: folded\nfolded_into: elsewhere\n", ""),
        ("broken: [\n", ""),
    ],
)
def test_each_failing_check_makes_a_merge_unsafe(
    root: Path, live: Any, front: str, text: str
) -> None:
    fold_merge(root, live)
    if front == "memory_class: guideline\n":
        add(root, "alpha", "memory_class: fact\n")
    add(root, "beta", front, text)
    item = {
        "id": parse_pending_merges_text((root / "wiki" / "_pending_merges.md").read_text("utf-8"))[
            0
        ].id,
        "payload": {"sources": ["a", "b"], "sources_omitted": 0},
    }
    assert merge_is_small_and_safe(item, live) is False


def test_a_merge_with_many_or_missing_or_omitted_sources_is_not_safe(root: Path, live: Any) -> None:
    fold_merge(root, live)
    item = items(live)["merge"]
    payload = item["payload"]
    assert merge_is_small_and_safe(item, live)
    assert not merge_is_small_and_safe({**item, "payload": {**payload, "sources_omitted": 1}}, live)
    one = {**payload, "sources": payload["sources"][:1]}
    assert not merge_is_small_and_safe({**item, "payload": one}, live)
    assert not merge_is_small_and_safe({**item, "id": "another"}, live)
    path_of(root, "beta").unlink()
    assert not merge_is_small_and_safe(item, live)


def test_four_pages_are_not_small(root: Path, live: Any) -> None:
    names = ("alpha", "beta", "gamma", "develop")
    paths = [str(write(root, name)) for name in names]
    merge(root, live, sources=paths[:3])
    assert judged(root, live) is True
    (root / "wiki" / "_pending_merges.md").unlink()
    merge(root, live, sources=paths)
    assert judged(root, live) is False


# -- Whether two answers agree ----


def verdict_on(root: Path, live: Any, raise_it: Any, one: str, other: str) -> str:
    return compare_answers(raised(root, live, raise_it), one, other, None)


@pytest.mark.parametrize(
    ("raise_it", "one", "other", "outcome"),
    [
        (merge, "reject", "Reject", "agree"),
        (merge, "approve", "reject", "disagree"),
        (merge, "approve", "approve-drop-values", "disagree"),
        (contradiction, "no conflict", "No conflict because both are fine.", "agree"),
        (contradiction, "A supersedes B", "Side A supersedes side B", "agree"),
        (contradiction, "A supersedes B", "B supersedes A", "disagree"),
        (contradiction, "no conflict", "it depends", "not-measurable"),
        (direction, "A", "Side A is more specific", "agree"),
        (direction, "A", "B", "disagree"),
        (fold, "approve", "ratify", "agree"),
        (fold, "approve", "reject", "disagree"),
        (widen, "guideline", " `Guideline` ", "agree"),
        (widen, "guideline", "fact", "disagree"),
        (short_name, "0a0a0a0a", "0a0a0a0a", "agree"),
        (short_name, "0a0a0a0a", "0b0b0b0b", "disagree"),
        (short_name, "0a0a0a0a", "dismiss", "disagree"),
    ],
)
def test_closed_answers_agree_on_the_class_and_the_choice(
    root: Path, live: Any, raise_it: Any, one: str, other: str, outcome: str
) -> None:
    assert verdict_on(root, live, raise_it, one, other) == outcome


SCOPED = {"scope": ("work/a", "work/b")}


@pytest.mark.parametrize(
    ("one", "other", "outcome"),
    [
        (coordinates("one", "two"), coordinates("this", "that"), "agree"),
        (coordinates("one", "one"), coordinates("this", " THIS "), "agree"),
        (coordinates("one", "two"), coordinates("one", "one"), "disagree"),
        (coordinates(**SCOPED), coordinates(scope=("Work/A ", "work/b")), "agree"),
        (coordinates(**SCOPED), coordinates(scope=("work/a", "work/c")), "disagree"),
        (coordinates(**SCOPED), coordinates(scope=("work/a", "work/a")), "disagree"),
        (coordinates(**SCOPED), coordinates(), "disagree"),
        (coordinates(), "dismiss", "disagree"),
        ("dismiss", "Dismiss", "agree"),
    ],
)
def test_coordinate_answers_agree_pair_by_pair_and_dimension_by_dimension(
    root: Path, live: Any, one: str, other: str, outcome: str
) -> None:
    assert verdict_on(root, live, coordinate, one, other) == outcome


def test_a_coordinate_answer_for_one_page_only_is_not_the_same_answer(
    root: Path, live: Any
) -> None:
    half = json.loads(coordinates("one", "one"))
    del half["answers"][0]["dimensions"]["subject"][BETA]
    assert verdict_on(root, live, coordinate, coordinates("one", "one"), json.dumps(half)) == (
        "disagree"
    )


def test_free_text_is_not_scored_and_not_paid_for(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(root, "Is alpha current?", source=str(write(root, "alpha")))
    copy = snap(root)
    answer(root, items(live)["question-other"])
    report = measure_cli(root, copy, labels_cli(root, copy, capsys), capsys)
    assert report["not_measurable"] == 1 and client.calls == []
    assert report_cli(root, capsys)["kinds"] == {
        "question-other": {"declined": 0, "not_measurable": 1}
    }


def test_what_the_deterministic_researcher_settles_is_not_the_models(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    coordinate(root, live)
    copy = snap(root)
    answer(root, items(live)["coordinate"])
    for name, subject in (("alpha", "one"), ("beta", "two")):
        page = copy / "wiki" / f"{page_id(name)}.md"
        page.write_text(page.read_text("utf-8").replace("---\n", f"---\nsubject: {subject}\n", 1))
    report = measure_cli(root, copy, labels_cli(root, copy, capsys), capsys)
    assert report["not_measurable"] == 1 and client.calls == []


# -- Audits ----


def audit(live: Any, n: int, word: str, **changes: str) -> None:
    fields = {
        "item_kind": "merge",
        "answer_class": "reject",
        "confidence": "high",
        "researcher_version": VERSION,
        **changes,
    }
    record = sample_triage_decision(
        live,
        proposal_id=f"audited-{n}",
        verdict="reject",
        reason="r",
        config={"librarian": {"audit_sample_rate_agent_triage": 1.0}},
        **fields,
    )
    assert record is not None
    record_audit_review(live, audit_id=record["id"], human_verdict=word)


def test_an_overturned_audit_is_a_disagreement_and_a_confirmed_one_is_only_reported(
    live: Any,
) -> None:
    for one in rows(40):
        append_agreement(live, one)
    audit(live, 1, "confirm")
    assert agreement(read_evidence(live), **FIGURE).counted == 40
    audit(live, 2, "overturn")
    audit(live, 3, "overturn", researcher_version="another")
    audit(live, 4, "overturn", item_kind="coordinate")
    got = agreement(read_evidence(live), **FIGURE)
    assert (got.counted, got.agreed, got.met) == (41, 40, True)
    # One that does not say its class counts in each it could be.
    audit(live, 5, "overturn", answer_class="")
    audit(live, 6, "overturn", confidence="")
    got = agreement(read_evidence(live), **FIGURE)
    assert (got.counted, got.agreed, got.met) == (43, 40, False)
    shown = agreement_report(read_evidence(live), researcher_version=VERSION)
    assert shown["audits_confirmed"] == {"merge": 1}


# -- The ledger and the report ----


def test_the_ledger_holds_ids_kinds_classes_versions_flags_and_dates(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    everything(root, live)
    copy = snap(root)
    asked = items(live)
    for kind in ("merge", "question-contradiction", "coordinate", "question-other"):
        answer(root, asked[kind])
    measure_cli(root, copy, labels_cli(root, copy, capsys), capsys)
    found = stored(live)
    assert len(found) == 4
    for one in found:
        assert set(one) == set(row(1))
        assert one["kind"] in KINDS and one["id"] in {i["id"] for i in asked.values()}
    text = (root / "wiki" / AGREEMENT_FILENAME).read_text("utf-8")
    for private in ("Invented", "alpha", "beta", "actually conflict", "second one", str(root)):
        assert private not in text


def test_no_output_shows_an_answer(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    ask(root, "Is alpha current?")
    copy = snap(root)
    asked = items(live)
    answer(root, asked["question-contradiction"], "A supersedes B")
    answer(root, asked["question-other"], "Ask Robin at robin@example.com")
    capsys.readouterr()
    base = ["--path", str(root), "--snapshot", str(copy)]
    out = root.parent / "l.jsonl"
    assert cli.main(["triage", "labels", *base, "--out", str(out)]) == 0
    assert cli.main(["triage", "measure", *base, "--labels", str(out)]) == 0
    assert cli.main(["triage", "report", "--path", str(root)]) == 0
    said = capsys.readouterr()
    for private in ("robin", "supersedes B", "Invented"):
        assert private not in said.out + said.err


def test_a_damaged_ledger_line_keeps_every_bar_unmet(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    for one in rows(40):
        append_agreement(live, one)
    assert agreement(read_evidence(live), **FIGURE).met is True
    ledger = root / "wiki" / AGREEMENT_FILENAME
    whole = ledger.read_text("utf-8")
    for bad in ('{"id": "item-41", "outc', json.dumps({**row(41), "outcome": "Disagree"})):
        ledger.write_text(whole + bad + "\n", "utf-8")
        got = agreement(read_evidence(live), **FIGURE)
        assert (got.counted, got.met) == (40, False)
    assert cli.main(["triage", "report", "--path", str(root)]) == 0
    assert "1 ledger line(s) cannot be read" in capsys.readouterr().out


@pytest.mark.parametrize("lost", ["torn review", "missing sample"])
def test_an_overturn_that_cannot_be_placed_keeps_every_bar_unmet(
    root: Path, live: Any, lost: str
) -> None:
    for one in rows(40):
        append_agreement(live, one)
    audit(live, 1, "overturn")
    ledger = root / "wiki" / "_calibration.jsonl"
    sample, review = ledger.read_text("utf-8").splitlines()
    cut = review[: review.index('"tier"')]
    assert agreement(read_evidence(live), **FIGURE).met is True  # 40 of 41
    ledger.write_text(f"{sample}\n{cut}\n" if lost == "torn review" else f"{review}\n", "utf-8")
    got = agreement(read_evidence(live), **FIGURE)
    assert (got.counted, got.met) == (40, False)


def test_the_report_shows_the_figures_as_text_and_json(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    version = triage_researcher.configured_version(load_config(root))
    mine = {"researcher_version": version}
    for one in (
        *rows(40, 2, **mine),
        row(60, seen_before_answering=True, names_a_person=False, **mine),
        row(61, "declined", answer_class="", confidence="", small_and_safe=None, **mine),
        row(62, "not-measurable", kind="question-other", small_and_safe=None, **mine),
        row(63),
    ):
        append_agreement(live, one)
    before = tree(root)
    found = report_cli(root, capsys)
    assert found["figures"] == [
        {
            "kind": "merge",
            "answer_class": "reject",
            "confidence": "high",
            "counted": 42,
            "agreed": 40,
            "met": True,
            "seen_before_answering": 1,
            "names_no_person": 1,
            "small_and_safe": {"counted": 42, "agreed": 40, "met": True},
        }
    ]
    assert found["kinds"] == {
        "merge": {"declined": 1, "not_measurable": 0},
        "question-other": {"declined": 0, "not_measurable": 1},
    }
    assert found["rows_of_other_versions"] == 1
    assert cli.main(["triage", "report", "--path", str(root)]) == 0
    text = capsys.readouterr().out
    assert "bar: 95% of at least 40 answers" in text
    assert (
        "merge reject high: 40 of 42 agree, bar met; 1 seen before answering, 1 name no person"
        in text
    )
    assert "merge: 1 declined, 0 not measurable" in text
    assert tree(root) == before


def test_a_new_labels_file_is_private_whatever_the_umask(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    contradiction(root, live)
    copy = snap(root)
    old = os.umask(0)
    try:
        out = labels_cli(root, copy, capsys)
    finally:
        os.umask(old)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
