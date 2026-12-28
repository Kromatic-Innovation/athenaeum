# SPDX-License-Identifier: Apache-2.0
"""Queue items about pages that are no longer live are retired (athenaeum#4154)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from athenaeum._cmd_pending import _resolve_fold_question
from athenaeum.answer_ingest import IngestAnswersReport, ingest_answers
from athenaeum.answers import parse_pending_questions, resolve_by_id
from athenaeum.calibration import sample_tier_decision
from athenaeum.cli import main
from athenaeum.comparator import page_from_text, record_comparison
from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import list_pending_decisions, list_pending_decisions_page
from athenaeum.librarian import _run_finalize_phase
from athenaeum.pending_merges import write_pending_merge
from athenaeum.queue_tombstones import retire_tombstoned_items
from athenaeum.reasoning_screens import t1_screen_rejects_merge_proposal
from athenaeum.storage import RunLock, dir_view
from athenaeum.t1_census import get_t1_census, reset_t1_census
from athenaeum.verdict_effects import _queue, parse_coordinate_batch_members, queue_coordinate_batch
from tests.conftest import init_git_repo
from tests.store_support import open_test_store, queue_store
from tests.test_coordinate_answer_loop import _conflicting_client
from tests.test_librarian_retire_finalize_open_store import _finalize_ctx


def _page(root: Path, page_id: str, **extra: str) -> Path:
    path = root / "wiki" / f"{page_id}.md"
    lines = [f"name: {page_id}"] + [f"{k}: {v}" for k, v in extra.items()]
    path.write_text("---\n" + "\n".join(lines) + "\n---\nbody\n", encoding="utf-8")
    return path


def _folded(root: Path, page_id: str, target: str) -> Path:
    return _page(root, page_id, status="folded", folded_into=target)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "wiki").mkdir()
    for page_id in ("live-a", "live-b", "live-c", "canon-x", "canon-y"):
        _page(tmp_path, page_id)
    _folded(tmp_path, "gone-a", "canon-x")
    _folded(tmp_path, "gone-b", "canon-y")
    _page(tmp_path, "old-a", status="retired")
    _page(tmp_path, "old-b", status="retired")
    return tmp_path


def _ask(root: Path, a: str, b: str, conflict_type: str = "duplicate") -> None:
    _queue(
        open_test_store(root),
        config=None,
        entity_name=f'"{a}" / "{b}"',
        conflict_type=conflict_type,
        raw_ref=f"comparator:{a}+{b}",
        description=f"Question about {a} and {b}?",
    )


def _batch(root: Path, *pairs: tuple[str, str]) -> None:
    queue_coordinate_batch(
        [
            {
                "pair_key": f"{a}+{b}",
                "conflict_type": "ambiguous",
                "request": {
                    "dimensions": ["subject"],
                    "question": f"Same subject, {a} and {b}?",
                    "sides": {"a": {"id": a, "title": a}, "b": {"id": b, "title": b}},
                },
            }
            for a, b in pairs
        ],
        store=open_test_store(root),
        config=None,
    )


def _pending(root: Path):
    return [
        q
        for q in parse_pending_questions(root / "wiki" / "_pending_questions.md")
        if not q.answered
    ]


def _archive(root: Path) -> str:
    path = root / "wiki" / "_pending_questions_archive.md"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _revalidate(root: Path, *extra: str) -> int:
    return main(["decisions", "revalidate", "--path", str(root), *extra])


def test_batch_loses_only_the_tombstone_pair(root: Path) -> None:
    _batch(root, ("gone-a", "live-a"), ("live-b", "live-c"))
    before = _pending(root)[0]

    assert _revalidate(root, "--apply") == 0

    (after,) = _pending(root)
    assert after.id == before.id
    assert [m["pair"] for m in parse_coordinate_batch_members(after.description)] == [
        "live-b+live-c"
    ]
    assert "- gone-a+live-a:" not in after.raw_block
    assert "- live-b+live-c:" in after.raw_block
    assert "gone-a folded into canon-x" in after.description


def test_batch_with_no_live_pair_is_archived_naming_the_fold(root: Path) -> None:
    _batch(root, ("gone-a", "live-a"), ("gone-b", "live-b"))

    assert _revalidate(root, "--apply") == 0

    assert _pending(root) == []
    assert "**Retired**: gone-a folded into canon-x; gone-b folded into canon-y" in _archive(root)


@pytest.mark.parametrize("conflict_type", ["duplicate", "principled", "ambiguous"])
def test_question_naming_a_tombstone_is_archived(root: Path, conflict_type: str) -> None:
    _ask(root, "gone-a", "live-a", conflict_type)
    pages = {p.name: p.read_bytes() for p in (root / "wiki").glob("[!_]*.md")}

    assert _revalidate(root, "--apply") == 0

    assert _pending(root) == []
    assert "**Retired**: gone-a folded into canon-x" in _archive(root)
    assert {p.name: p.read_bytes() for p in (root / "wiki").glob("[!_]*.md")} == pages
    assert not (root / "wiki" / "_pending_merges.md").exists()


def test_reason_names_both_targets(root: Path) -> None:
    _ask(root, "gone-a", "gone-b")
    _revalidate(root, "--apply")
    assert (
        "**Retired**: gone-a folded into canon-x; gone-b folded into canon-y" in _archive(root)
    )


def test_reason_follows_a_fold_chain(root: Path) -> None:
    _folded(root, "canon-x", "canon-y")
    _ask(root, "gone-a", "live-a")
    _revalidate(root, "--apply")
    assert "**Retired**: gone-a folded into canon-y" in _archive(root)


@pytest.mark.parametrize(
    ("a", "b", "retired"),
    [
        ("live-a", "live-b", False),
        ("old-a", "live-a", False),
        ("old-a", "old-b", True),
        ("old-a", "gone-a", True),
        ("no-such-page", "live-a", False),
        ("no-such-page", "old-a", False),
    ],
)
def test_which_pairs_are_settled(root: Path, a: str, b: str, retired: bool) -> None:
    _ask(root, a, b)
    result = retire_tombstoned_items(dir_view(root / "wiki"), apply=True)
    assert bool(result.retired) is retired
    assert len(_pending(root)) == (0 if retired else 1)


def test_id_shared_with_a_live_page_is_not_a_tombstone(root: Path) -> None:
    _page(root, "Gone A")  # slugs to gone-a, and is live
    _ask(root, "gone-a", "live-a")
    assert retire_tombstoned_items(dir_view(root / "wiki")).retired == []


def test_dry_run_lists_and_writes_nothing(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ask(root, "gone-a", "live-a")
    _batch(root, ("gone-a", "live-a"), ("live-b", "live-c"))
    before = (root / "wiki" / "_pending_questions.md").read_bytes()
    capsys.readouterr()

    assert _revalidate(root) == 0

    out = capsys.readouterr().out
    assert all(q.id in out for q in _pending(root))
    assert (root / "wiki" / "_pending_questions.md").read_bytes() == before
    assert _archive(root) == ""


def test_answered_block_is_left_for_ingest(root: Path) -> None:
    _ask(root, "gone-a", "live-a")
    path = root / "wiki" / "_pending_questions.md"
    resolve_by_id(path, _pending(root)[0].id, "approve")
    assert retire_tombstoned_items(dir_view(root / "wiki"), apply=True).retired == []


def test_list_and_digest_hide_items_with_no_live_pair(root: Path) -> None:
    _ask(root, "gone-a", "live-a")
    _batch(root, ("gone-a", "live-a"), ("gone-b", "live-b"))
    _batch(root, ("gone-a", "live-c"), ("live-b", "live-c"))
    _ask(root, "live-a", "live-b")
    before = (root / "wiki" / "_pending_questions.md").read_bytes()
    store = open_test_store(root)

    listed = list_pending_decisions(store)

    assert len(listed) == 2
    assert sorted(i["type"] for i in listed) == ["coordinate", "question"]
    assert queue_digest(store)["by_type"] == {"coordinate": 1, "question": 1}
    assert (root / "wiki" / "_pending_questions.md").read_bytes() == before


def test_unfolding_does_not_bring_the_item_back(root: Path) -> None:
    _ask(root, "gone-a", "live-a")
    _revalidate(root, "--apply")
    _page(root, "gone-a")

    assert list_pending_decisions(open_test_store(root)) == []
    _ask(root, "gone-a", "live-a")
    assert len(list_pending_decisions(open_test_store(root))) == 1


def test_no_proposal_is_written_for_a_tombstoned_source(root: Path) -> None:
    merges = root / "wiki" / "_pending_merges.md"
    block = write_pending_merge(
        merges, store=queue_store(merges),
        merge_target_name="canon-z",
        sources=[str(root / "wiki" / "gone-a.md"), str(root / "wiki" / "live-a.md")],
        rationale="r",
        draft_merged_body="b",
        confidence=1.0,
    )
    assert block == ""
    assert not merges.exists()


def test_screen_drops_a_tombstoned_proposal_without_screening(root: Path) -> None:
    assert t1_screen_rejects_merge_proposal(
        member_paths=[str(root / "wiki" / "gone-a.md"), str(root / "wiki" / "live-a.md")],
        merge_target_name="canon-z",
        cluster_id="c",
        client=None,
        usage=None,
        store=open_test_store(root),
        config=None,
        provider="x",
        authority_manifest=None,
        enabled=False,
        dry_run=False,
    )


def test_audit_sampler_skips_a_tombstoned_source(root: Path) -> None:
    config = {"librarian": {"audit_sample_rate_t1_rejects": 1.0}}
    store = open_test_store(root)

    def sample(proposal_id: str, source: str):
        return sample_tier_decision(
            store,
            tier="T1",
            verdict="reject",
            proposal_id=proposal_id,
            reason="r",
            config=config,
            sources=[str(root / "wiki" / source), str(root / "wiki" / "live-a.md")],
        )

    assert sample("p1", "gone-a.md") is None
    assert sample("p2", "live-b.md") is not None


@pytest.mark.parametrize("answer", ["approve", "reject"])
def test_answering_a_fold_question_on_tombstones_writes_nothing(
    root: Path, answer: str
) -> None:
    # No page sits at the name's slug: the case that reached the create branch.
    for page_id in ("gone-a", "gone-b"):
        _page(root, page_id, status="folded", folded_into="canon-x", uid=page_id)
        path = root / "wiki" / f"{page_id}.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(f"name: {page_id}", "name: Other Name"),
            encoding="utf-8",
        )
    init_git_repo(root / "wiki")
    _ask(root, "gone-a", "gone-b")
    pending = root / "wiki" / "_pending_questions.md"
    resolve_by_id(pending, _pending(root)[0].id, answer)
    pages = {p.name for p in (root / "wiki").glob("[!_]*.md")}
    (root / "raw").mkdir()
    store = open_test_store(root)
    report = IngestAnswersReport()

    ingest_answers(
        pending,
        store,
        report=report,
        fold_applier=lambda pq: _resolve_fold_question(pq, store, config=None),
    )

    assert report.folds_refused == 1
    assert {p.name for p in (root / "wiki").glob("[!_]*.md")} == pages
    assert not (root / "wiki" / "_pending_merges.md").exists()
    assert "create-merged" not in "".join(
        p.read_text(encoding="utf-8") for p in root.rglob("*.jsonl")
    )


def test_tombstone_retirement_withdraws_comparator_questions(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for page_id in ("aaaa1111-alpha", "bbbb2222-beta"):
        _page(root, page_id, uid=page_id[:8])
    for conflict_type in ("duplicate", "principled", "ambiguous"):
        _ask(root, "aaaa1111-alpha", "bbbb2222-beta", conflict_type)
    _ask(root, "aaaa1111-alpha", "live-a")
    ids = [q.id for q in _pending(root)]
    (root / "athenaeum.yaml").write_text("{}\n", encoding="utf-8")
    init_git_repo(root)
    argv = [
        "retire", "--path", str(root), "--cache-dir", str(root.parent / "cache"),
        "--backend", "fts5", "--reason", "out of scope", "--mode", "tombstone",
        "--uids", "aaaa1111", "bbbb2222",
    ]  # fmt: skip
    capsys.readouterr()

    assert main(argv) == 2  # a dry run that would change something
    dry = capsys.readouterr().out
    assert all(i in dry for i in ids)
    assert f"{ids[3]}: question also names a live page; left pending" in dry
    assert len(_pending(root)) == 4

    assert main([*argv, "--apply"]) == 0
    assert [q.id for q in _pending(root)] == ids[3:]
    assert _archive(root).count("**Retired**: withdrawn:") == 3


def test_nightly_finalize_retires_and_counts_by_type(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = _finalize_ctx(tmp_path)
    wiki = ctx.wiki_root
    wiki.mkdir(exist_ok=True)
    root = ctx.knowledge_root
    _page(root, "live-a")
    _folded(root, "gone-a", "live-a")
    _ask(root, "gone-a", "live-a")
    _batch(root, ("gone-a", "live-a"))
    caplog.set_level("INFO", logger="athenaeum")

    _run_finalize_phase(ctx)

    assert _pending(root) == []
    summary = next(
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("librarian-run-summary")
    )
    assert re.search(
        r"queue-retire secs=\d+\.\d+ coordinate=1 fold=1 question=0 coordinate_pairs=0", summary
    )


def test_unfolded_pair_is_compared_again(root: Path) -> None:
    store = open_test_store(root)
    text = "---\nname: {0}\n---\nbody {0}\n"
    pages = [page_from_text(i, text.format(i)) for i in ("live-a", "live-b")]
    client = _conflicting_client()
    with RunLock(root) as lock:
        first = record_comparison(store, *pages, client=client, lock=lock)
        assert first["ok"] and first["skipped"] is None
        assert record_comparison(store, *pages, client=client, lock=lock)["skipped"] == "fresh"
    _ask(root, "live-a", "live-b")
    _folded(root, "live-a", "canon-x")
    assert _revalidate(root, "--apply") == 0
    _page(root, "live-a")

    with RunLock(root) as lock:
        assert record_comparison(store, *pages, client=client, lock=lock)["skipped"] is None



def test_retiring_a_canonical_withdraws_items_naming_pages_folded_into_it(root: Path) -> None:
    _page(root, "aaaa1111-alpha", uid="aaaa1111")
    _folded(root, "was-alpha", "aaaa1111-alpha")
    _ask(root, "was-alpha", "live-a")
    (root / "athenaeum.yaml").write_text("{}\n", encoding="utf-8")
    init_git_repo(root)

    assert (
        main(
            [
                "retire", "--path", str(root), "--cache-dir", str(root.parent / "cache"),
                "--backend", "fts5", "--reason", "out of scope", "--mode", "tombstone",
                "--uids", "aaaa1111", "--apply",
            ]  # fmt: skip
        )
        == 0
    )
    assert _pending(root) == []


# A retired page beside a live one: the operator's answer still counts.


def _fold_answer(root: Path, a: str, b: str, answer: str) -> IngestAnswersReport:
    _ask(root, a, b)
    pending = root / "wiki" / "_pending_questions.md"
    resolve_by_id(pending, _pending(root)[-1].id, answer)
    (root / "raw").mkdir(exist_ok=True)
    store = open_test_store(root)
    report = IngestAnswersReport()
    ingest_answers(
        pending,
        store,
        report=report,
        fold_applier=lambda pq: _resolve_fold_question(pq, store, config=None),
    )
    return report


@pytest.mark.parametrize(("a", "b"), [("old-a", "live-a"), ("live-a", "old-a")])
def test_rejecting_a_retired_and_live_pair_records_the_rejection(
    root: Path, a: str, b: str
) -> None:
    init_git_repo(root / "wiki")

    report = _fold_answer(root, a, b, "reject")

    assert report.folds_rejected == 1
    text = (root / "wiki" / "live-a.md").read_text(encoding="utf-8")
    assert "merge_rejected_with" in text and "old-a" in text


def test_approving_a_retired_and_live_pair_is_held(root: Path) -> None:
    init_git_repo(root / "wiki")
    before = {p.name: p.read_bytes() for p in (root / "wiki").glob("[!_]*.md")}

    report = _fold_answer(root, "old-a", "live-a", "approve")

    assert (report.folds_applied, report.folds_refused) == (0, 0)
    pending = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    assert "comparator:old-a+live-a" in pending and "athenaeum retire --restore" in pending
    assert {p.name: p.read_bytes() for p in (root / "wiki").glob("[!_]*.md")} == before


@pytest.mark.parametrize("value", ["2024", "[x]", "true"])
def test_a_non_string_folded_into_is_not_a_fold(root: Path, value: str) -> None:
    _page(root, "odd", folded_into=value)
    _ask(root, "odd", "live-a")

    assert retire_tombstoned_items(dir_view(root / "wiki"), apply=True).retired == []
    assert len(_pending(root)) == 1


def test_a_sweep_killed_before_the_rewrite_finishes_on_the_next_run(root: Path) -> None:
    _ask(root, "gone-a", "live-a")

    def killed(_result: object) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        retire_tombstoned_items(dir_view(root / "wiki"), apply=True, before_rewrite=killed)
    assert len(_pending(root)) == 1
    assert _archive(root).count("**Retired**:") == 1

    retire_tombstoned_items(dir_view(root / "wiki"), apply=True)

    assert _pending(root) == []
    assert _archive(root).count("**Retired**:") == 1


@pytest.mark.parametrize("as_json", [True, False])
def test_revalidate_with_the_lock_held_changes_nothing(
    root: Path, capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    _ask(root, "gone-a", "live-a")
    merges = root / "wiki" / "_pending_merges.md"
    write_pending_merge(
        merges, store=queue_store(merges),
        merge_target_name="canon-z",
        sources=[str(root / "wiki" / "live-b.md"), str(root / "wiki" / "live-c.md")],
        rationale="r",
        draft_merged_body="b",
        confidence=1.0,
    )
    _folded(root, "live-b", "canon-x")  # makes the proposal stale
    before = {p.name: p.read_bytes() for p in (root / "wiki").glob("_*.md")}
    capsys.readouterr()

    with RunLock(root):
        assert _revalidate(root, "--apply", *(["--json"] if as_json else [])) == 75

    out = capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in (root / "wiki").glob("_*.md")} == before
    if as_json:
        payload = json.loads(out)
        assert payload["applied"] is False and payload["done"] == []
        assert len(payload["not_done"]["items"]) == 1
        assert len(payload["not_done"]["merge_proposals"]) == 1
    else:
        assert "Nothing was changed" in out


def test_hidden_items_are_counted(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _ask(root, "gone-a", "live-a")
    _ask(root, "live-a", "live-b")
    store = open_test_store(root)

    assert queue_digest(store)["hidden_total"] == 1
    assert list_pending_decisions_page(store)["hidden_total"] == 1
    capsys.readouterr()
    assert main(["decisions", "list", "--json", "--path", str(root)]) == 0
    captured = capsys.readouterr()
    assert len(json.loads(captured.out)) == 1
    assert "1 item(s) not listed" in captured.err


def test_the_dropped_screen_is_censused_apart_from_a_model_reject(root: Path) -> None:
    reset_t1_census()
    test_screen_drops_a_tombstoned_proposal_without_screening(root)
    census = get_t1_census()
    assert census.screened == 0
    assert census.unscreened_by_reason == {"tombstoned-source-dropped": 1}


def test_qualified_name_scan_counts_only_written_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import name_structure, pending_merges

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for name, body in (("Widget", "short"), ("Widget (beta)", "short too")):
        slug = name.lower().replace(" ", "-").replace("(", "").replace(")", "")
        (wiki / f"{slug}.md").write_text(
            f"---\nname: {name}\ntype: concept\n---\n{body}\n", encoding="utf-8"
        )
    store = open_test_store(tmp_path)
    assert name_structure.propose_qualified_name_merges(store)["queued"] == 1
    monkeypatch.setattr(pending_merges, "write_pending_merge", lambda *a, **k: "")
    assert name_structure.propose_qualified_name_merges(store)["queued"] == 0


def test_nightly_dry_run_reports_what_it_would_retire(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = _finalize_ctx(tmp_path)
    ctx.wiki_root.mkdir(exist_ok=True)
    root = ctx.knowledge_root
    _page(root, "live-a")
    _folded(root, "gone-a", "live-a")
    _ask(root, "gone-a", "live-a")
    ctx.dry_run = True
    caplog.set_level("INFO", logger="athenaeum")

    _run_finalize_phase(ctx)

    assert len(_pending(root)) == 1
    assert "would retire queue items for tombstoned pages: coordinate=0, fold=1" in caplog.text
