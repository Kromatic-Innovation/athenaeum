# SPDX-License-Identifier: Apache-2.0
"""Tests for the fold-question apply path (issue athenaeum#2518).

Before this fix, EVERY answer to a fold question (a `duplicate`-verdict
question raised by `athenaeum.verdict_effects._apply_duplicate` with a
`comparator:<pair_key>` source ref) landed in the `**Write-back**: held`
state forever: the ref never resolves to a file, so
`athenaeum.answer_ingest._writeback_source` could never act on it regardless of
the answer. Over 1,100 real answers were recorded this way and nothing
ever folded (issue athenaeum#2518's reported incident).

The fix routes a fold question's answer through
`athenaeum._cmd_pending._resolve_fold_question` instead -- wired into
`athenaeum.answer_ingest.ingest_answers` as its `fold_applier` callback -- which
hands the pair to the normal merge machinery
(`athenaeum.pending_merges.write_pending_merge` +
`athenaeum.merge_resolution.resolve_merge`) so the fold applies immediately,
in the same `ingest-answers` pass, with the SAME safety checks any other
merge is subject to.

Synthetic fixture pages only.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum._cmd_pending import _resolve_fold_question
from athenaeum.answer_ingest import IngestAnswersReport, ingest_answers
from athenaeum.answers import parse_pending_questions, resolve_by_id
from athenaeum.models import parse_frontmatter
from athenaeum.pending_merges import parse_pending_merges
from tests.conftest import init_git_repo

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _write_page(path: Path, *, name: str, body: str) -> None:
    path.write_text(
        f"---\nname: {name}\ntype: concept\n---\n{body}\n", encoding="utf-8"
    )


def _fold_block(
    *,
    pair_key: str = "canonical-page+other-page",
    canonical_id: str = "canonical-page",
    checkbox: str = "[x]",
    answer: str = "approve",
) -> str:
    """A fold question block shaped exactly like
    `verdict_effects._apply_duplicate` -> `_queue` -> `tiers.tier4_escalate`
    renders one: `**Conflict type**: duplicate`, a `comparator:<pair_key>`
    source ref, and a description ending "Proposed canonical side: <side>
    (<id>)." -- the one surviving record of which side was proposed
    canonical, which `_resolve_fold_question` recovers via regex.
    """
    description = (
        'Approve folding "Canonical Page" and "Other Page" into one page? '
        "Approving folds the two pages immediately (issue athenaeum#2518), "
        "through the normal merge path and its existing safety checks -- "
        "no page body is synthesized here first; see the structural "
        "overlap evidence at /tmp/evidence.md. Proposed canonical side: "
        f"a ({canonical_id})."
    )
    block = (
        '## [2026-11-13] Entity: "Canonical Page vs Other Page" '
        f"(from comparator:{pair_key})\n"
        f"- {checkbox} {description}\n\n"
        "**Conflict type**: duplicate\n"
        f"**Description**: {description}\n"
    )
    if answer:
        block += f"\n{answer}\n"
    return block


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    w = tmp_path / "wiki"
    w.mkdir()
    return w


@pytest.fixture
def raw_root(tmp_path: Path) -> Path:
    r = tmp_path / "raw"
    r.mkdir()
    return r


def _setup_pages(wiki: Path) -> None:
    _write_page(wiki / "canonical-page.md", name="Canonical Page", body="canonical body")
    _write_page(wiki / "other-page.md", name="Other Page", body="other body")


def _run(wiki: Path, raw_root: Path, store, *, answer: str, report: IngestAnswersReport) -> int:
    pending_path = wiki / "_pending_questions.md"
    pending_path.write_text("# Pending Questions\n\n" + _fold_block(answer=answer))
    return ingest_answers(
        pending_path,
        store,
        report=report,
        fold_applier=lambda pq: _resolve_fold_question(pq, store, config=None),
    )


# ---------------------------------------------------------------------------
# AC1 + AC2 — approve folds immediately, in one tick, with no second question
# ---------------------------------------------------------------------------


class TestFoldApprove:
    def test_approve_folds_immediately_in_one_tick(
        self, wiki: Path, raw_root: Path, open_test_store
    ) -> None:
        _setup_pages(wiki)
        init_git_repo(wiki)
        report = IngestAnswersReport()
        count = _run(wiki, raw_root, open_test_store(wiki.parent), answer="approve", report=report)

        assert count == 1
        other_meta, _ = parse_frontmatter(
            (wiki / "other-page.md").read_text(encoding="utf-8")
        )
        assert other_meta.get("status") == "folded"
        assert other_meta.get("folded_into") == "canonical-page"
        canonical_text = (wiki / "canonical-page.md").read_text(encoding="utf-8")
        assert "canonical body" in canonical_text

        archive = (wiki / "_pending_questions_archive.md").read_text(encoding="utf-8")
        assert "**Write-back**: folded" in archive
        assert "held" not in archive.lower()

        assert report.folds_applied == 1
        assert report.held == 0

    def test_approve_raises_no_new_pending_merge_question(
        self, wiki: Path, raw_root: Path, open_test_store
    ) -> None:
        _setup_pages(wiki)
        init_git_repo(wiki)
        report = IngestAnswersReport()
        _run(wiki, raw_root, open_test_store(wiki.parent), answer="approve", report=report)

        pending_path = wiki / "_pending_questions.md"
        # No unanswered fold question left behind.
        assert "- [ ]" not in pending_path.read_text(encoding="utf-8")

        # The merge proposal this run queued through the normal merge path
        # is ALREADY resolved -- never a second open question for a human
        # to separately approve.
        merges_path = wiki / "_pending_merges.md"
        proposals = parse_pending_merges(merges_path)
        assert len(proposals) == 1
        assert proposals[0].resolved is True
        assert proposals[0].decision == "approve"


# ---------------------------------------------------------------------------
# AC3 — a safety check the merge path applies refuses; nothing folds
# ---------------------------------------------------------------------------


class TestFoldSafetyCheckRefusal:
    def test_an_unwritable_undo_area_refuses_and_folds_nothing(
        self, wiki: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch, open_test_store
    ) -> None:
        _setup_pages(wiki)
        # The undo area refuses: trips `resolve_merge`'s `fold_undo_unwritable`
        # gate, the SAME safety check any other fold-into-existing merge is
        # subject to -- reused verbatim, not reimplemented. (athenaeum#3790 retired
        # the `no_git_repo` gate this test used to trip.)
        from athenaeum.fold_bodies import FoldBodyUndoError

        def _full(*_a: object, **_k: object) -> str:
            raise FoldBodyUndoError("the undo area is full")

        monkeypatch.setattr("athenaeum.merge_resolution._stash_fold_source", _full)
        report = IngestAnswersReport()
        count = _run(wiki, raw_root, open_test_store(wiki.parent), answer="approve", report=report)

        assert count == 1
        other_meta, _ = parse_frontmatter(
            (wiki / "other-page.md").read_text(encoding="utf-8")
        )
        assert other_meta.get("status") != "folded"
        canonical_text = (wiki / "canonical-page.md").read_text(encoding="utf-8")
        assert canonical_text == (
            "---\nname: Canonical Page\ntype: concept\n---\ncanonical body\n"
        )

        archive = (wiki / "_pending_questions_archive.md").read_text(encoding="utf-8")
        assert "**Write-back**: refused" in archive
        assert "fold_undo_unwritable" in archive
        assert "held" not in archive.lower()
        assert report.folds_refused == 1
        assert report.held == 0

        # Review finding (MEDIUM, athenaeum#2518, review on athenaeum#2557): the question is
        # archived as "refused", so the merge proposal `_resolve_fold_question`
        # queued for it must not be left open in `_pending_merges.md` —
        # that would split state (queue shows pending work the question
        # says is finished). It is retired to the merges archive instead.
        merges_path = wiki / "_pending_merges.md"
        proposals = parse_pending_merges(merges_path)
        assert proposals == []  # no OPEN (or even resolved) block left behind
        merges_archive = wiki / "_pending_merges_archive.md"
        assert merges_archive.is_file()
        assert "**Retired**:" in merges_archive.read_text(encoding="utf-8")
        assert "fold_undo_unwritable" in merges_archive.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# AC3 (review finding, athenaeum#2518, review on athenaeum#2557) — the ambiguity guard
# `merges propose-fold` applies at proposal time also applies to a fold
# QUESTION's answer, so resolve_merge can never silently target a different
# live page than the one actually proposed as canonical.
# ---------------------------------------------------------------------------


class TestFoldAmbiguousTarget:
    def test_ambiguous_target_is_held_not_folded(
        self, wiki: Path, raw_root: Path, open_test_store
    ) -> None:
        _setup_pages(wiki)
        # A SECOND live page that also identity-resolves to "Canonical
        # Page"'s slug (uid-prefixed form: `<uid>-<slug>.md`) -- the exact
        # shape `find_identity_pages` flags as ambiguous. Before the
        # `find_fold_target_collisions` guard was wired into
        # `_resolve_fold_question`, this collider was never even looked
        # for, so `resolve_target_page` would have silently picked whichever
        # candidate came first instead of refusing.
        (wiki / "collider-canonical-page.md").write_text(
            "---\nname: Canonical Page\ntype: concept\nuid: collider\n---\ncollider\n",
            encoding="utf-8",
        )
        init_git_repo(wiki)
        report = IngestAnswersReport()
        count = _run(wiki, raw_root, open_test_store(wiki.parent), answer="approve", report=report)

        assert count == 0  # held, not archived
        other_meta, _ = parse_frontmatter(
            (wiki / "other-page.md").read_text(encoding="utf-8")
        )
        assert other_meta.get("status") != "folded"
        collider_meta, _ = parse_frontmatter(
            (wiki / "collider-canonical-page.md").read_text(encoding="utf-8")
        )
        assert collider_meta.get("status") != "folded"
        canonical_text = (wiki / "canonical-page.md").read_text(encoding="utf-8")
        assert "canonical body" in canonical_text  # untouched

        pending_text = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "**Write-back**: held" in pending_text
        assert "ambiguous" in pending_text
        assert report.held == 1
        assert report.folds_applied == 0
        # No merge proposal was ever queued for this ambiguous target.
        merges_path = wiki / "_pending_merges.md"
        assert not merges_path.exists()


class TestFoldSameSlugPair:
    """Issue athenaeum#4043: the two pages share a slug and the canonical page
    sorts second, so approve must not keep the page that sorts first."""

    def test_canonical_sorting_second_is_kept(
        self, wiki: Path, raw_root: Path, open_test_store
    ) -> None:
        canonical = wiki / "63c79893-orca.md"
        other = wiki / "11f97c0c-orca.md"
        canonical.write_text(
            "---\nuid: 63c79893\nname: ORCA\ntype: concept\n---\nCANON body\n",
            encoding="utf-8",
        )
        other.write_text(
            "---\nuid: 11f97c0c\nname: ORCA\ntype: concept\n---\nother body\n",
            encoding="utf-8",
        )
        init_git_repo(wiki)
        pending_path = wiki / "_pending_questions.md"
        pending_path.write_text(
            "# Pending Questions\n\n"
            + _fold_block(pair_key="11f97c0c-orca+63c79893-orca", canonical_id="63c79893-orca")
        )
        report = IngestAnswersReport()
        store = open_test_store(wiki.parent)
        count = ingest_answers(
            pending_path,
            store,
            report=report,
            fold_applier=lambda pq: _resolve_fold_question(pq, store, config=None),
        )

        assert count == 1
        assert report.folds_applied == 1
        canonical_meta, _ = parse_frontmatter(canonical.read_text(encoding="utf-8"))
        assert canonical_meta.get("status") != "folded"
        assert "CANON body" in canonical.read_text(encoding="utf-8")
        other_meta, _ = parse_frontmatter(other.read_text(encoding="utf-8"))
        assert other_meta.get("status") == "folded"
        assert other_meta.get("folded_into") == "63c79893-orca"
        queued = parse_pending_merges(wiki / "_pending_merges.md")[0]
        assert queued.merge_target_name == "63c79893-orca"
        assert queued.display_name == "ORCA"


# ---------------------------------------------------------------------------
# AC4 — approve OR reject, never held
# ---------------------------------------------------------------------------


class TestFoldReject:
    def test_reject_never_held_and_folds_nothing(
        self, wiki: Path, raw_root: Path, open_test_store
    ) -> None:
        _setup_pages(wiki)
        init_git_repo(wiki)
        report = IngestAnswersReport()
        count = _run(wiki, raw_root, open_test_store(wiki.parent), answer="reject", report=report)

        assert count == 1
        other_meta, _ = parse_frontmatter(
            (wiki / "other-page.md").read_text(encoding="utf-8")
        )
        assert other_meta.get("status") != "folded"

        canonical_meta, _ = parse_frontmatter(
            (wiki / "canonical-page.md").read_text(encoding="utf-8")
        )
        rejected_with = canonical_meta.get("merge_rejected_with") or []
        assert "Other Page" in rejected_with

        archive = (wiki / "_pending_questions_archive.md").read_text(encoding="utf-8")
        assert "**Write-back**: rejected" in archive
        assert "held" not in archive.lower()
        assert report.folds_rejected == 1
        assert report.held == 0

    def test_unrecognized_answer_is_held_not_folded_or_rejected(
        self, wiki: Path, raw_root: Path, open_test_store
    ) -> None:
        """Only a well-formed approve/reject is guaranteed never to hold
        (AC4). Free text that is neither token is still held -- same
        never-guess posture `_apply_field_correction` already takes for an
        unrecognized field-correction answer."""
        _setup_pages(wiki)
        init_git_repo(wiki)
        report = IngestAnswersReport()
        store = open_test_store(wiki.parent)
        # athenaeum#4242: asked again once first, then held.
        _run(wiki, raw_root, store, answer="maybe later", report=IngestAnswersReport())
        pending_path = wiki / "_pending_questions.md"
        [again] = parse_pending_questions(pending_path)
        assert not again.answered
        assert resolve_by_id(pending_path, again.id, "maybe later")["ok"]
        count = ingest_answers(
            pending_path,
            store,
            report=report,
            fold_applier=lambda pq: _resolve_fold_question(pq, store, config=None),
        )

        assert count == 0
        assert "**Write-back**: held" in pending_path.read_text(encoding="utf-8")
        assert report.held == 1
        assert report.folds_applied == 0
        assert report.folds_rejected == 0


# ---------------------------------------------------------------------------
# Review finding (MEDIUM, athenaeum#2518, review on athenaeum#2557) — an unguarded file read
# inside the fold-apply path must not raise and abort the rest of the
# ingest-answers batch. `_resolve_fold_question`'s own docstring already
# promises "never raises"; this proves the implementation actually keeps
# that promise for an unreadable page, not just for the handled cases.
# ---------------------------------------------------------------------------


class TestFoldUnreadablePage:
    def test_corrupt_canonical_page_is_held_not_raised(
        self, wiki: Path, raw_root: Path, open_test_store
    ) -> None:
        _write_page(wiki / "other-page.md", name="Other Page", body="other body")
        # Invalid UTF-8 bytes -- `canonical_path.read_text(encoding="utf-8")`
        # raises UnicodeDecodeError on this, which the fold-apply path must
        # convert to a "held" outcome rather than let propagate out of
        # `ingest_answers` and abort every other block in this same batch.
        (wiki / "canonical-page.md").write_bytes(b"---\nname: Canonical Page\n---\n\xff\xfe")
        init_git_repo(wiki)

        report = IngestAnswersReport()
        # Must not raise.
        count = _run(wiki, raw_root, open_test_store(wiki.parent), answer="approve", report=report)

        assert count == 0
        pending_path = wiki / "_pending_questions.md"
        assert "**Write-back**: held" in pending_path.read_text(encoding="utf-8")
        assert report.held == 1
        assert report.folds_applied == 0
        assert report.folds_refused == 0
        # Nothing was queued or folded.
        assert not (wiki / "_pending_merges.md").exists()
        other_meta, _ = parse_frontmatter(
            (wiki / "other-page.md").read_text(encoding="utf-8")
        )
        assert other_meta.get("status") != "folded"
