# SPDX-License-Identifier: Apache-2.0
"""The nightly run archives merge questions whose pages are gone (athenaeum#4393)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from athenaeum.cli import main
from athenaeum.decision_answers import LiveQueue
from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import list_pending_decisions
from athenaeum.gone_merges import archive_gone_merges
from athenaeum.librarian import _run_finalize_phase
from athenaeum.merge_drop_guard import DROPS_VALUES_ERROR_CODE
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.prior_rulings import load_prior_rulings, match_rulings
from athenaeum.storage import facade_for
from athenaeum.verdict_effects import _queue
from tests.test_librarian_retire_finalize_open_store import _finalize_ctx

_NOW = datetime.now(timezone.utc).replace(microsecond=0)
_BEFORE = _NOW - timedelta(days=2)


def _page(root: Path, stem: str, name: str = "") -> Path:
    path = root / "wiki" / f"{stem}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name or stem}\n---\nbody of {stem}\n", encoding="utf-8")
    return path


def _ask(root: Path, *stems: str, confidence: float = 0.9) -> str:
    """Queue a merge question about the pages *stems*; return its id."""
    write_pending_merge(
        root / "wiki" / "_pending_merges.md",
        merge_target_name="target-" + "-".join(stems),
        sources=[str(root / "wiki" / f"{s}.md") for s in stems],
        rationale="they overlap",
        draft_merged_body="draft",
        confidence=confidence,
        store=facade_for(root),
    )
    return _open(root)[-1]


def _open(root: Path) -> list[str]:
    return [p.id for p in parse_pending_merges(root / "wiki" / "_pending_merges.md")]


def _sweep(root: Path, when: datetime) -> int:
    return archive_gone_merges(
        root / "wiki" / "_pending_merges.md",
        raw=root / "raw",
        store=facade_for(root),
        now=when,
    )


def _two_passes(root: Path) -> int:
    assert _sweep(root, _BEFORE) == 0
    return _sweep(root, _NOW)


def _queue_text(root: Path) -> str:
    return (root / "wiki" / "_pending_merges.md").read_text(encoding="utf-8")


def _listed(root: Path) -> list[str]:
    return [d["id"] for d in list_pending_decisions(facade_for(root))]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for stem in ("alpha", "beta", "gamma", "delta", "epsilon"):
        _page(tmp_path, stem)
    (tmp_path / "raw").mkdir()
    return tmp_path


def test_archived_on_the_second_pass_with_the_reason_revalidate_writes(root: Path) -> None:
    merge_id = _ask(root, "alpha", "beta")
    (root / "wiki" / "alpha.md").unlink()

    assert _sweep(root, _BEFORE) == 0
    assert _open(root) == [merge_id] and "seen missing since" in _queue_text(root)
    assert _sweep(root, _BEFORE + timedelta(hours=23)) == 0
    assert _sweep(root, _NOW) == 1

    assert _open(root) == []
    archive = (root / "wiki" / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert re.search(r"\*\*Retired\*\*: \S+ — gate: source page missing: 1 of 2\n", archive)
    assert "seen missing" not in archive


def test_a_question_with_two_pages_left_stands(root: Path) -> None:
    _ask(root, "alpha", "beta", "gamma")
    (root / "wiki" / "alpha.md").unlink()

    assert _two_passes(root) == 0
    assert "seen missing" not in _queue_text(root)


def test_other_reasons_are_only_reported(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    ctx = _finalize_ctx(root / "run")
    ctx.wiki_root.mkdir(parents=True, exist_ok=True)
    home = ctx.knowledge_root
    (home / "raw").mkdir(exist_ok=True)
    stems = [f"p{n}" for n in range(7)]  # over the size cap, every page there
    for stem in stems:
        _page(home, stem)
    merge_id = _ask(home, *stems)
    caplog.set_level("INFO", logger="athenaeum")

    _run_finalize_phase(ctx)

    assert _open(home) == [merge_id]
    assert "athenaeum decisions revalidate --apply" in caplog.text
    assert "merge-retire" not in caplog.text


def test_the_run_summary_counts_them(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = _finalize_ctx(tmp_path)
    ctx.wiki_root.mkdir(parents=True, exist_ok=True)
    home = ctx.knowledge_root
    (home / "raw").mkdir(exist_ok=True)
    for stem in ("alpha", "beta", "gamma"):
        _page(home, stem)
    _ask(home, "alpha", "beta")
    (home / "wiki" / "alpha.md").unlink()
    assert _sweep(home, _BEFORE) == 0
    caplog.set_level("INFO", logger="athenaeum")

    _run_finalize_phase(ctx)

    assert _open(home) == []
    summary = next(
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("librarian-run-summary")
    )
    assert re.search(r"merge-retire secs=\d+\.\d+ merge_proposals_archived=1", summary)


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    ctx = _finalize_ctx(tmp_path)
    ctx.wiki_root.mkdir(parents=True, exist_ok=True)
    home = ctx.knowledge_root
    (home / "raw").mkdir(exist_ok=True)
    for stem in ("alpha", "beta", "gamma"):
        _page(home, stem)
    _ask(home, "alpha", "beta")
    (home / "wiki" / "alpha.md").unlink()
    before = _queue_text(home)
    ctx.dry_run = True

    _run_finalize_phase(ctx)

    assert _queue_text(home) == before


def test_a_surviving_page_of_the_same_name_does_not_hold_it(root: Path) -> None:
    _page(root, "one", name="Acme")
    _page(root, "two", name="Acme")
    _ask(root, "one", "two")
    (root / "wiki" / "one.md").unlink()

    assert _two_passes(root) == 1


@pytest.mark.parametrize("trouble", ["unreadable", "no-raw", "empty-wiki", "renamed", "link"])
def test_left_alone_when_the_pages_may_only_be_out_of_sight(root: Path, trouble: str) -> None:
    merge_id = _ask(root, "alpha", "beta")
    wiki = root / "wiki"
    if trouble == "unreadable":
        (wiki / "beta.md").unlink()
        (wiki / "alpha.md").write_bytes(b"\xff\xfe not utf-8")
    elif trouble == "no-raw":
        (wiki / "alpha.md").unlink()
        (root / "raw").rmdir()
    elif trouble == "empty-wiki":
        for page in wiki.glob("[!_]*.md"):
            page.unlink()
    elif trouble == "renamed":
        (wiki / "alpha.md").rename(wiki / "alpha-renamed.md")
    else:
        (wiki / "alpha.md").unlink()
        (wiki / "alpha.md").symlink_to(root / "away" / "alpha.md")

    assert _sweep(root, _BEFORE) == 0
    assert _sweep(root, _NOW) == 0
    assert _open(root) == [merge_id]
    assert _listed(root) == [merge_id]


def test_a_wiki_that_shrank_since_the_first_sighting_is_not_trusted(root: Path) -> None:
    _ask(root, "alpha", "beta")
    (root / "wiki" / "alpha.md").unlink()
    assert _sweep(root, _BEFORE) == 0
    (root / "wiki" / "gamma.md").unlink()

    assert _sweep(root, _NOW) == 0


@pytest.mark.parametrize("answer", ["ticked", "answer-file", "held-fold"])
def test_an_answered_question_is_not_touched(root: Path, answer: str) -> None:
    merge_id = _ask(root, "alpha", "beta")
    (root / "wiki" / "alpha.md").unlink()
    path = root / "wiki" / "_pending_merges.md"
    if answer == "ticked":
        path.write_text(_queue_text(root).replace("- [ ]", "- [x]", 1), encoding="utf-8")
    elif answer == "answer-file":
        (root / "raw" / "answers").mkdir()
        (root / "raw" / "answers" / "a.md").write_text(
            f"---\ndecision_id: {merge_id}\n---\n", encoding="utf-8"
        )
    else:
        _queue(
            facade_for(root),
            config=None,
            entity_name='"alpha" / "beta"',
            conflict_type="duplicate",
            raw_ref="comparator:alpha+beta",
            description="Same?",
        )
        questions = root / "wiki" / "_pending_questions.md"
        text = questions.read_text(encoding="utf-8").replace("- [ ]", "- [x]", 1)
        held = f"**Write-back**: held — {DROPS_VALUES_ERROR_CODE}: a value would be lost"
        questions.write_text(f"{text.rstrip()}\n{held}\n", encoding="utf-8")
    before = _queue_text(root)

    assert _sweep(root, _BEFORE) == 0
    assert _sweep(root, _NOW) == 0
    assert _queue_text(root) == before
    if answer == "answer-file":
        assert merge_id in _listed(root)


def test_a_page_that_comes_back_can_be_asked_about_again(root: Path) -> None:
    _ask(root, "alpha", "beta")
    (root / "wiki" / "alpha.md").unlink()
    assert _two_passes(root) == 1
    sources = [str(root / "wiki" / f"{s}.md") for s in ("alpha", "beta")]
    _page(root, "alpha")

    match = match_rulings(load_prior_rulings(facade_for(root)), sources)
    assert match.in_force is None and match.expired is not None
    merge_id = _ask(root, "alpha", "beta")
    assert _listed(root) == [merge_id]


def test_a_page_back_before_the_archive_starts_the_count_again(root: Path) -> None:
    _ask(root, "alpha", "beta")
    (root / "wiki" / "alpha.md").unlink()
    assert _sweep(root, _BEFORE) == 0
    _page(root, "alpha")
    assert _sweep(root, _BEFORE + timedelta(hours=1)) == 0
    assert "seen missing" not in _queue_text(root)
    (root / "wiki" / "alpha.md").unlink()

    assert _sweep(root, _NOW) == 0


def test_count_and_list_do_not_offer_it_before_the_run(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gone = _ask(root, "alpha", "beta")
    kept = _ask(root, "gamma", "delta")
    (root / "wiki" / "alpha.md").unlink()
    before = _queue_text(root)

    assert main(["decisions", "count", "--path", str(root)]) == 0
    assert capsys.readouterr().out.startswith("1 ")
    assert main(["decisions", "list", "--path", str(root)]) == 0
    out = capsys.readouterr()
    assert kept in out.out and gone not in out.out
    assert "1 item(s) not listed" in out.err
    assert queue_digest(facade_for(root))["hidden_total"] == 1
    assert _queue_text(root) == before
    # The answer path still finds it.
    assert LiveQueue(facade_for(root), config={}).item("merge", gone) is not None
