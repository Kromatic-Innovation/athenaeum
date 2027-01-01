# SPDX-License-Identifier: Apache-2.0
"""Tests for the merge-vs-fold write paths (issue athenaeum#425; issue athenaeum#716
lane 716-B extends this with the tombstone fold, coordinate widening, the
narrowing-invariant refusal, and the fold-graph invariants).

Covers:

1. ``fold-into-existing`` folds sources into the pre-existing target page —
   ``target_exists`` is unreachable for a correctly-classified proposal.
2. ``create-merged`` is UNCHANGED — a misclassified create-kind proposal
   that hits an existing slug still fails closed with ``target_exists``.
3. Inbound wikilink rewrite across ``wiki/``; old source files TOMBSTONED
   (issue athenaeum#716, never deleted); ``aliases:`` added + deduped on re-fold;
   link-time alias resolution.
4. Vector-store hygiene: tombstoned slugs purged, aliases never embedded.
5. Provenance recording + the read API (library + CLI); the ledger's
   reversal-sufficient fields (issue athenaeum#716).
6. Coordinate widening (issue athenaeum#716): valid-time union, scope
   ancestor-widening, and the narrowing-invariant refusal.
7. Fold-graph invariants (issue athenaeum#716): acyclic refusal, exactly-one-
   live-canonical (including the chained A->B->C case), and the
   already-tombstoned-source refusal.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.merge_provenance import read_merge_provenance
from athenaeum.merge_resolution import _apply_fold_into_existing, resolve_merge
from athenaeum.models import is_tombstone, parse_frontmatter, slugify, tombstone_target
from athenaeum.pending_merges import (
    NAME_COLLISION_RATIONALE_PREFIX,
    parse_pending_merges,
    write_pending_merge,
)
from tests.conftest import init_git_repo


def _kstore(directory: Path) -> Any:
    """The store over the knowledge root that holds *directory* (``wiki`` or ``raw``)
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(directory.parent)


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _write_source(path: Path, *, name: str, body: str = "body\n") -> None:
    path.write_text(
        "---\n" f"name: {name}\n" "type: feedback\n" "---\n" f"{body}",
        encoding="utf-8",
    )


def _write_wiki_page(
    path: Path, *, name: str, body: str = "", aliases=None, extra: dict | None = None
) -> None:
    fm = [f"name: {name}", "type: concept"]
    if aliases:
        alias_yaml = ", ".join(f'"{a}"' for a in aliases)
        fm.append(f"aliases: [{alias_yaml}]")
    for key, value in (extra or {}).items():
        fm.append(f"{key}: {value}")
    path.write_text(
        "---\n" + "\n".join(fm) + "\n---\n" + body, encoding="utf-8"
    )


def _write_tombstone_page(
    path: Path, *, name: str, folded_into: str, body: str = ""
) -> None:
    """A page already carrying the issue athenaeum#716 tombstone stamp — used to
    fixture a fold-graph invariant scenario without going through a real
    fold first."""
    path.write_text(
        "---\n"
        f"name: {name}\n"
        "type: concept\n"
        "status: folded\n"
        f"folded_into: {folded_into}\n"
        "embedded: false\n"
        "---\n" + body,
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# AC 1 — fold-into-existing folds into the existing page; target_exists
# unreachable for a correctly-classified proposal.
# ---------------------------------------------------------------------------


class TestFoldIntoExisting:
    def test_fold_writes_draft_body_to_existing_target(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Pre-existing canonical target.
        target = wiki / "existing-topic.md"
        _write_wiki_page(target, name="Existing Topic", body="OLD BODY\n")

        src_a = wiki / "topic-variant-a.md"
        src_b = wiki / "topic-variant-b.md"
        _write_wiki_page(src_a, name="Topic Variant A", body="variant a\n")
        _write_wiki_page(src_b, name="Topic Variant B", body="variant b\n")
        init_git_repo(wiki)

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Existing Topic",
            sources=[str(src_a), str(src_b)],
            rationale="r",
            draft_merged_body="MERGED BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        assert result["error_code"] is None
        # target_exists never fires for a correctly-classified fold.
        written = target.read_text(encoding="utf-8")
        assert "MERGED BODY" in written
        assert "OLD BODY" not in written

    def test_target_exists_unreachable_for_fold_fixture(self, tmp_path: Path) -> None:
        """The exact fixture shape that would trip target_exists on create-merged
        must succeed cleanly when classified fold-into-existing."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "already-here.md"
        _write_wiki_page(target, name="Already Here", body="pre-existing\n")
        src = wiki / "src-one.md"
        _write_wiki_page(src, name="Src One", body="one\n")
        init_git_repo(wiki)

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Already Here",
            sources=[str(src)],
            rationale="r",
            draft_merged_body="new merged content\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert result["ok"] is True
        assert result["error_code"] != "target_exists"

    def test_source_files_tombstoned_after_fold(self, tmp_path: Path) -> None:
        """Issue athenaeum#716: fold no longer deletes sources — it tombstones
        them in place (status: folded, folded_into: <canonical>, embedded:
        false), preserving the file (and its body) on disk."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        src_b = wiki / "old-b.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")
        _write_wiki_page(src_b, name="Old B", body="b\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a), str(src_b)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True
        assert src_a.exists()
        assert src_b.exists()
        assert set(result["folded_sources"]) == {str(src_a), str(src_b)}
        for src in (src_a, src_b):
            meta, src_body = parse_frontmatter(src.read_text(encoding="utf-8"))
            assert is_tombstone(meta)
            assert tombstone_target(meta) == "canonical"
            assert meta["embedded"] is False
            # athenaeum#3619: the tree keeps only the redirect stub. The body is in
            # the shared undo area (named on the stub), never destroyed.
            assert src_body == ""
            assert meta["fold_body_undo"]

    def test_fold_does_not_tombstone_canonical_reappearing_in_own_sources(
        self, tmp_path: Path
    ) -> None:
        """A source path that IS the canonical page (same slug) must never be
        tombstoned — only the OTHER sources are folded away."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_b = wiki / "old-b.md"
        _write_wiki_page(src_b, name="Old B", body="b\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(target), str(src_b)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True
        assert target.exists()
        target_meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert not is_tombstone(target_meta)  # canonical stays live
        assert src_b.exists()
        src_meta, _ = parse_frontmatter(src_b.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)
        assert tombstone_target(src_meta) == "canonical"
        assert result["folded_sources"] == [str(src_b)]


# ---------------------------------------------------------------------------
# Issue athenaeum#947 — removal must be git-only for recoverability.
#
# AC1: an approved fold lands as a provenance-snapshot commit BEFORE any
#      page is deleted, and the fold itself is its own commit.
# AC2: the fold REFUSES (rather than deleting) when the knowledge root is
#      not a git repo — no file removed, checkbox not flipped.
# ---------------------------------------------------------------------------


def _git_log_messages(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "log", "--format=%s"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line]


class TestGitRecoverability:
    def test_fold_lands_as_two_commits_snapshot_then_fold(
        self, tmp_path: Path
    ) -> None:
        """A successful fold-into-existing approve takes a provenance-
        snapshot commit of the target + sources BEFORE any write, then
        commits the fold itself as its own commit — two NEW commits beyond
        the fixture's seed commit, in that order (newest first in
        ``git log``: fold commit, then snapshot commit)."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Seed the repo with UNRELATED content only. The target + source
        # pages are written and committed as their own step below (after
        # init), so they are still untracked when the fold runs and the
        # provenance-snapshot commit has real new content to capture —
        # see ``test_fold_no_op_snapshot_still_commits_fold`` below for the
        # already-committed (no-op snapshot) case.
        _write_wiki_page(wiki / "unrelated.md", name="Unrelated", body="x\n")
        init_git_repo(wiki)
        seed_messages = _git_log_messages(wiki)
        assert len(seed_messages) == 1  # just the fixture's seed commit

        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")
        # target/src_a are UNTRACKED here — not part of the seed commit.

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert result["ok"] is True

        messages = _git_log_messages(wiki)
        assert len(messages) == 3  # seed + snapshot + fold
        fold_msg, snapshot_msg, seed_msg = messages
        assert "provenance snapshot" in snapshot_msg
        assert "canonical" in snapshot_msg
        assert "athenaeum#947" in snapshot_msg
        assert "fold" in fold_msg
        assert "old-a" in fold_msg
        assert "canonical" in fold_msg
        assert "athenaeum#947" in fold_msg
        assert seed_msg == seed_messages[0]

    def test_fold_no_op_snapshot_still_commits_fold(self, tmp_path: Path) -> None:
        """When the target + sources are already fully committed (the
        common case — this fixture's seed commit already covers them), the
        provenance-snapshot commit is a legitimate no-op (nothing new to
        stage), but the fold commit still lands."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")
        init_git_repo(wiki)  # seed commit already covers target + src_a

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert result["ok"] is True

        messages = _git_log_messages(wiki)
        # No SEPARATE snapshot commit (nothing new was staged at that point —
        # target/src_a were already captured by the seed commit), but the
        # fold itself still commits.
        assert len(messages) == 2  # seed + fold
        assert "provenance snapshot" not in messages
        assert "fold" in messages[0]

    def test_fold_outside_git_repo_runs_with_undo_copies(self, tmp_path: Path) -> None:
        """No ``.git`` anywhere above ``wiki_root``: the fold runs (athenaeum#3790 retired
        the ``no_git_repo`` refusal). The canonical page's pre-image and the folded
        source's body are both in the shared undo area, so the fold is reversible."""
        import os

        wiki = tmp_path / "wiki"
        wiki.mkdir()  # deliberately NOT a git repo
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="OLD BODY\n")
        target_before = target.read_bytes()
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")
        src_before = src_a.read_bytes()

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="MERGED BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        assert "MERGED BODY" in target.read_text(encoding="utf-8")
        undo_dir = Path(os.environ["ATHENAEUM_CACHE_DIR"]) / "undo"
        kept: dict[str, list[bytes]] = {}
        for entry in undo_dir.glob("*.undo"):
            head, _, body = entry.read_bytes().partition(b"\n")
            kept.setdefault(os.path.realpath(json.loads(head)["path"]), []).append(body)
        assert kept[os.path.realpath(target)] == [target_before]
        assert src_before in kept[os.path.realpath(src_a)]


# ---------------------------------------------------------------------------
# AC 2 — create-merged UNCHANGED; misclassified create-kind still fails closed.
# ---------------------------------------------------------------------------


class TestCreateMergedUnchanged:
    def test_create_merged_writes_fresh_target(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        src_a = wiki / "a.md"
        src_b = wiki / "b.md"
        _write_source(src_a, name="a")
        _write_source(src_b, name="b")

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Brand New Topic",
            sources=[str(src_a), str(src_b)],
            rationale="r",
            draft_merged_body="fresh body",
            confidence=0.9,
            write_kind="create-merged",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True
        target = wiki / f"{slugify('Brand New Topic')}.md"
        assert target.read_text(encoding="utf-8") == "fresh body"
        # create-merged never deletes/rewrites sources.
        assert src_a.exists()
        assert src_b.exists()
        assert "folded_sources" not in result

    def test_misclassified_create_merged_fails_closed_on_existing_slug(
        self, tmp_path: Path
    ) -> None:
        """Defense in depth: a stale/hand-edited block claiming create-merged
        must still fail closed if the slug is actually taken.

        Since athenaeum#748 ``write_pending_merge`` derives ``write_kind`` and
        would refuse to STORE this misclassified block, the misclassified block
        is hand-written directly into the sidecar (the exact shape a legacy /
        hand-edited ``_pending_merges.md`` can carry) so the approve-time
        ``target_exists`` guard is exercised on its own."""
        from athenaeum.pending_merges import render_block

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "existing-name.md"
        target.write_text("PRE-EXISTING\n", encoding="utf-8")

        src_a = wiki / "x.md"
        src_b = wiki / "y.md"
        _write_source(src_a, name="x")
        _write_source(src_b, name="y")

        merges_path = wiki / "_pending_merges.md"
        # Hand-write a misclassified create-merged block for a slug that IS
        # taken — bypassing write_pending_merge's athenaeum#748 write-time guard.
        block = render_block(
            merge_target_name="existing-name",
            sources=[str(src_a), str(src_b)],
            rationale="r",
            draft_merged_body="draft",
            confidence=0.9,
            write_kind="create-merged",
        )
        merges_path.write_text("# Pending Merges\n\n" + block + "\n", encoding="utf-8")
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is False
        assert result["error_code"] == "target_exists"
        assert target.read_text(encoding="utf-8") == "PRE-EXISTING\n"
        # Checkbox still unchecked — merge remains pending.
        md = merges_path.read_text(encoding="utf-8")
        assert "- [ ]" in md
        assert "- [x]" not in md


# ---------------------------------------------------------------------------
# AC 3 — inbound-ref rewrite, alias map + dedup, link-time resolution.
# ---------------------------------------------------------------------------


class TestReferenceRewriteAndAliases:
    def test_inbound_wikilinks_rewritten_to_canonical(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        referrer = wiki / "referrer.md"
        _write_wiki_page(
            referrer,
            name="Referrer",
            body="See [[old-a]] for details, also [[old-a|the older page]].\n",
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True
        assert result["links_rewritten"] == 1
        rewritten_text = referrer.read_text(encoding="utf-8")
        assert "[[canonical]]" in rewritten_text
        assert "[[canonical|the older page]]" in rewritten_text
        assert "[[old-a]]" not in rewritten_text
        assert "[[old-a|" not in rewritten_text

    def test_aliases_added_and_deduped(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="old\n", aliases=["already-there"]
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True
        assert result["aliases_added"] == ["old-a"]
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["aliases"] == ["already-there", "old-a"]

    def test_fold_carries_merge_rejected_with_from_both_sides(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#2546 AC2 ("carried through folds"): when C folds into A,
        A keeps its OWN merge_rejected_with AND C's is merged into it. A
        bogus self-reference already sitting on the target (naming itself
        -- a legacy data glitch the new athenaeum#2546 resolver preflight
        cannot see, since it only compares the target against EACH SOURCE,
        never against itself) is stripped rather than carried forward.
        """
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target,
            name="Canonical",
            body="old\n",
            extra={"merge_rejected_with": '["unrelated-rejection", "Canonical"]'},
        )
        src_c = wiki / "old-c.md"
        _write_wiki_page(
            src_c,
            name="Old C",
            body="c\n",
            extra={"merge_rejected_with": '["c-own-rejection"]'},
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_c)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        rejected = meta.get("merge_rejected_with")
        assert isinstance(rejected, list)
        assert set(rejected) == {"unrelated-rejection", "c-own-rejection"}
        assert "Canonical" not in rejected
        assert "old-c" not in rejected

    def test_aliases_deduped_on_second_merge(self, tmp_path: Path) -> None:
        """A second fold that re-folds an already-aliased slug must not
        duplicate the aliases: entry."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n", aliases=["old-a"])
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged again\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True
        assert result["aliases_added"] == []  # already present, nothing new
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["aliases"] == ["old-a"]  # no duplicate


# ---------------------------------------------------------------------------
# AC 4 — vector store hygiene: deleted slugs purged, aliases never embedded.
# ---------------------------------------------------------------------------


class TestVectorHygiene:
    @pytest.fixture(autouse=True)
    def _require_chromadb(self) -> None:
        pytest.importorskip("chromadb")

    def test_deleted_slug_purged_from_vector_store(self, tmp_path: Path) -> None:
        from athenaeum.search import VectorBackend

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="canonical content\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="old a content\n")

        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        backend = VectorBackend()
        backend.build_index(_wiki_store(wiki), cache)

        # Sanity: old-a.md is indexed before the fold.
        import chromadb
        from chromadb.api.client import SharedSystemClient

        SharedSystemClient.clear_system_cache()
        client = chromadb.PersistentClient(path=str(cache / "wiki-vectors"))
        collection = client.get_collection("wiki")
        before = collection.get(ids=["old-a.md"])
        assert before["ids"] == ["old-a.md"]

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged content\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(
            merges_path,
            pm_id,
            "approve",
            store=_wiki_store(wiki),
            cache_dir=cache,
            search_backend="vector",
        )
        assert result["ok"] is True

        SharedSystemClient.clear_system_cache()
        client = chromadb.PersistentClient(path=str(cache / "wiki-vectors"))
        collection = client.get_collection("wiki")
        after = collection.get(ids=["old-a.md"])
        assert after["ids"] == []

    def test_no_cache_dir_skips_purge_without_error(self, tmp_path: Path) -> None:
        """cache_dir=None (the default) must not raise — purge is opportunistic."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert result["ok"] is True

    def test_aliases_never_embedded(self, tmp_path: Path) -> None:
        """A folded-away alias slug must never become its OWN embedded
        document — aliases are pointers recorded on the canonical page's
        frontmatter, not content that gets a vector entry of its own. The
        canonical page's document is the real merged body, and no id in the
        collection carries an alias's filename after the fold."""
        from athenaeum.search import VectorBackend

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="genuinely merged prose\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        backend = VectorBackend()
        backend.build_index(_wiki_store(wiki), cache)

        import chromadb
        from chromadb.api.client import SharedSystemClient

        SharedSystemClient.clear_system_cache()
        client = chromadb.PersistentClient(path=str(cache / "wiki-vectors"))
        collection = client.get_collection("wiki")
        # old-a.md was deleted by the fold, so it was never (re-)embedded
        # under its own filename id — no alias-only stub entry exists.
        result = collection.get(ids=["old-a.md"])
        assert result["ids"] == []
        # Every id in the whole collection is the canonical page only —
        # confirms the fold didn't leave a second (alias) entry behind.
        all_ids = collection.get()["ids"]
        assert all_ids == ["canonical.md"]
        # The canonical page's embedded document is the real merged body.
        canon = collection.get(ids=["canonical.md"], include=["documents"])
        assert "genuinely merged prose" in canon["documents"][0]


# ---------------------------------------------------------------------------
# AC 5 — provenance recording + read API.
# ---------------------------------------------------------------------------


class TestProvenanceRecording:
    def test_fold_records_provenance(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert result["ok"] is True

        records = read_merge_provenance(wiki)
        assert len(records) == 1
        rec = records[0]
        assert rec["merge_id"] == pm_id
        assert rec["write_kind"] == "fold-into-existing"
        assert rec["canonical_slug"] == "canonical"
        assert rec["source_paths"] == [str(src_a)]
        assert rec["v"] == 2
        assert "ts" in rec
        # Issue athenaeum#716: the record must be sufficient to reverse the
        # fold — the tombstoned source, the resulting post-fold content
        # hash, and (an empty) widened-coordinates map are all present.
        assert rec["folded_sources"] == [str(src_a)]
        assert rec["aliases_added"] == ["old-a"]
        assert rec["links_rewritten"] == []
        from athenaeum.content_hashing import content_hash

        assert rec["canonical_content_hash"] == content_hash(
            target.read_text(encoding="utf-8")
        )
        assert rec["coordinates_widened"] == {}

    def test_canonical_hash_is_taken_from_the_page_as_stored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#3225: a screened write stores other bytes than it was given; the
        recorded hash is the stored page's, the basis ``unfold`` compares against."""
        from athenaeum import merge_resolution, pending_merges
        from athenaeum.content_hashing import content_hash

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")
        init_git_repo(wiki)

        real_write = pending_merges.write_text

        def screened(path: Path, text: str, **kw: object) -> object:
            if path.name == "canonical.md":
                text = text.replace("old-a", "[[vault:alias-1]]")
            return real_write(path, text, **kw)

        for owner in (pending_merges, merge_resolution):
            monkeypatch.setattr(owner, "write_text", screened)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        assert resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))["ok"] is True

        stored = target.read_text(encoding="utf-8")
        assert "[[vault:alias-1]]" in stored
        rec = read_merge_provenance(wiki)[0]
        assert rec["canonical_content_hash"] == content_hash(stored)

    def test_create_merged_records_provenance_too(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        src_a = wiki / "a.md"
        src_b = wiki / "b.md"
        _write_source(src_a, name="a")
        _write_source(src_b, name="b")

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Fresh Topic",
            sources=[str(src_a), str(src_b)],
            rationale="r",
            draft_merged_body="fresh",
            confidence=0.9,
            write_kind="create-merged",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        records = read_merge_provenance(wiki)
        assert len(records) == 1
        assert records[0]["write_kind"] == "create-merged"
        assert records[0]["canonical_slug"] == slugify("Fresh Topic")

    def test_read_filters_by_canonical_slug_and_merge_id(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target_a = wiki / "canon-a.md"
        target_b = wiki / "canon-b.md"
        _write_wiki_page(target_a, name="Canon A", body="a\n")
        _write_wiki_page(target_b, name="Canon B", body="b\n")
        src_1 = wiki / "old-1.md"
        src_2 = wiki / "old-2.md"
        _write_wiki_page(src_1, name="Old 1", body="1\n")
        _write_wiki_page(src_2, name="Old 2", body="2\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canon A",
            sources=[str(src_1)],
            rationale="r",
            draft_merged_body="m1\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canon B",
            sources=[str(src_2)],
            rationale="r",
            draft_merged_body="m2\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pms = parse_pending_merges(merges_path)
        id_a = next(pm.id for pm in pms if pm.merge_target_name == "Canon A")
        id_b = next(pm.id for pm in pms if pm.merge_target_name == "Canon B")
        resolve_merge(merges_path, id_a, "approve", store=_wiki_store(wiki))
        resolve_merge(merges_path, id_b, "approve", store=_wiki_store(wiki))

        all_records = read_merge_provenance(wiki)
        assert len(all_records) == 2

        by_slug = read_merge_provenance(wiki, canonical_slug="canon-a")
        assert len(by_slug) == 1
        assert by_slug[0]["canonical_slug"] == "canon-a"

        by_id = read_merge_provenance(wiki, merge_id=id_b)
        assert len(by_id) == 1
        assert by_id[0]["merge_id"] == id_b

    def test_read_missing_ledger_returns_empty(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        assert read_merge_provenance(wiki) == []

    def test_ledger_tolerates_torn_trailing_line(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        ledger = wiki / "_merge_provenance.jsonl"
        good = json.dumps(
            {
                "v": 1,
                "ts": "2026-07-24T00:00:00Z",
                "merge_id": "abc123",
                "write_kind": "fold-into-existing",
                "canonical_slug": "canonical",
                "source_paths": ["/x/old-a.md"],
            }
        )
        ledger.write_text(good + "\n" + '{"v": 1, "merge_id": "torn"' , encoding="utf-8")
        records = read_merge_provenance(wiki)
        assert len(records) == 1
        assert records[0]["merge_id"] == "abc123"

    def test_cli_provenance_subcommand(self, tmp_path: Path) -> None:
        import io
        from contextlib import redirect_stdout

        from athenaeum.cli import main as cli_main

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "decisions",
                    "provenance",
                    "--path",
                    str(tmp_path),
                    "--json",
                ]
            )
        assert rc == 0
        records = json.loads(buf.getvalue())
        assert len(records) == 1
        assert records[0]["canonical_slug"] == "canonical"

    def test_cli_provenance_empty_text(self, tmp_path: Path) -> None:
        import io
        from contextlib import redirect_stdout

        from athenaeum.cli import main as cli_main

        (tmp_path / "wiki").mkdir()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["decisions", "provenance", "--path", str(tmp_path)])
        assert rc == 0
        assert "0 recorded" in buf.getvalue()


# ---------------------------------------------------------------------------
# Internal helper coverage — direct unit tests for the smaller building
# blocks, mirroring the granularity of existing pending_merges tests.
# ---------------------------------------------------------------------------


class TestInternalHelpers:
    def test_apply_fold_into_existing_signature_has_registry_param(self) -> None:
        """Issue athenaeum#716: _apply_fold_into_existing now DOES have failure
        branches (the fold-graph + narrowing-invariant preflight below) —
        the pre-athenaeum#716 claim that it never returns ``ok: False`` no longer
        holds (see TestCoordinateWidening / TestFoldGraphInvariants for the
        behavioral tests of each new refusal). This is now just a signature
        smoke test for the ``registry`` parameter those checks are gated on."""
        import inspect

        sig = inspect.signature(_apply_fold_into_existing)
        assert "target_path" in sig.parameters
        assert "target_slug" in sig.parameters
        assert "registry" in sig.parameters


# ---------------------------------------------------------------------------
# AC 6 — coordinate widening (issue athenaeum#716): valid-time union, scope
# ancestor-widening, and the narrowing-invariant refusal.
# ---------------------------------------------------------------------------


class TestCoordinateWidening:
    def test_valid_time_widens_to_the_union_of_canonical_and_source(
        self, tmp_path: Path
    ) -> None:
        """Overlapping (here: nested) validity windows fold to their union —
        the canonical's prior window is narrower than the folded source's on
        BOTH ends, so the post-fold window must cover both."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target,
            name="Canonical",
            body="old\n",
            extra={"valid_from": "2026-01-01", "valid_until": "2026-06-30"},
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a,
            name="Old A",
            body="a\n",
            extra={"valid_from": "2025-01-01", "valid_until": "2026-12-31"},
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["valid_from"] == "2025-01-01"
        assert meta["valid_until"] == "2026-12-31"

        records = read_merge_provenance(wiki)
        assert records[0]["coordinates_widened"]["valid-time"] == [
            "2025-01-01",
            "2027-01-01",
        ]

    def test_scope_widens_to_the_shorter_ancestor_prefix(self, tmp_path: Path) -> None:
        """Issue athenaeum#716: "Equivalent content at nested scopes folds into
        the claim with the WIDEST coordinates." The canonical's own PRIOR
        scope is the narrow one here; a folded source carries the wider
        ancestor scope, and the canonical must end up at the wider one even
        though the draft body itself is silent on scope."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="old\n", extra={"claimed_scope": "org/team-a"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"claimed_scope": "org"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",  # silent on scope
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["claimed_scope"] == "org"
        records = read_merge_provenance(wiki)
        assert records[0]["coordinates_widened"]["scope"] == "org"

    def test_no_widening_needed_reports_empty_coordinates_widened(
        self, tmp_path: Path
    ) -> None:
        """A fold where nothing actually widens (no separator-dimension
        coordinates anywhere) ships an empty ``coordinates_widened`` map —
        not absent, not null."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="old\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(src_a, name="Old A", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert result["ok"] is True

        records = read_merge_provenance(wiki)
        assert records[0]["coordinates_widened"] == {}

    def test_fold_refuses_when_canonical_would_narrow_a_sources_scope(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#716: "silent scope collapse is a fold bug by
        definition." Two genuinely DIFFERENT (sibling, not ancestor/
        descendant) scopes reaching fold-apply time is exactly the
        malformed-proposal case the narrowing invariant exists to catch —
        the widening step cannot manufacture a common ancestor between
        siblings, so it must refuse rather than silently pick one.
        Refusal happens BEFORE any mutation: no commit, no checkbox flip.

        Issue athenaeum#2076: the athenaeum#2069/athenaeum#2076 widen path
        now applies to every HUMAN-approved fold regardless of rationale,
        so this narrowing-invariant coverage moved to a non-human
        (``auto_applied=True``) apply through a detector other than
        issue athenaeum#1170's name-collision scan — a
        T2-auto-finalize-shaped apply is the only case left that still
        hits the pre-athenaeum#2069 hard refusal."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"claimed_scope": "team-a"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"claimed_scope": "team-b"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(
            merges_path, pm_id, "approve", store=_wiki_store(wiki), auto_applied=True
        )

        assert result["ok"] is False
        assert result["error_code"] == "fold_narrows_coordinate"
        assert result["resolved_block"] is None
        # Nothing was mutated: no commit taken, target untouched, source
        # untouched, checkbox still unflipped.
        assert target.read_text(encoding="utf-8") == (
            "---\nname: Canonical\ntype: concept\nclaimed_scope: team-a\n"
            "---\nOLD BODY\n"
        )
        assert src_a.exists()
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert not is_tombstone(src_meta)
        log = subprocess.run(
            ["git", "log", "--format=%H"], cwd=str(wiki), capture_output=True, text=True, check=True
        )
        assert len(log.stdout.splitlines()) == 1  # only init_git_repo's seed commit
        md = merges_path.read_text(encoding="utf-8")
        assert "- [ ]" in md
        assert "- [x]" not in md

    def test_name_collision_fold_widens_disjoint_scope_to_universal(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2069 reproduction + fix. Two independently
        compiled name-collision pages carry different free-text
        ``claimed_scope`` strings that are siblings, not ancestor/
        descendant ("team-a" vs "team-b", same shape the real corpus hit
        162/177 times) -- the pre-fix widen silently picked one side
        (not a real union) and the narrowing check then refused every
        single one. For a proposal whose rationale carries the
        name-collision-scan prefix, a human `approve` must now actually
        apply: the canonical's scope widens to the explicit universal
        marker (the only value guaranteed to cover two disjoint siblings
        on a single-string HIERARCHY coordinate), and the provenance
        records what was widened."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"claimed_scope": "team-a"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"claimed_scope": "team-b"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale=(
                f"{NAME_COLLISION_RATIONALE_PREFIX}: 2 pages share the name "
                "'Canonical' (type: concept); classified ambiguous "
                "(canonical: canonical.md)."
            ),
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["claimed_scope"] == "*"
        records = read_merge_provenance(wiki)
        assert records[0]["coordinates_widened"]["scope"] == "*"
        assert src_a.exists()
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)
        md = merges_path.read_text(encoding="utf-8")
        assert "- [x]" in md

    def test_name_collision_fold_keeps_canonical_subject_and_aliases_source(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2071 AC: ``subject`` is an opaque per-page
        IDENTITY-kind id with no universal escape, but a name-collision
        ``approve`` has already ruled the two pages the SAME real-world
        thing -- the only correct answer is the canonical's own id, with
        the folded source's differing id preserved as an alias rather than
        a pending human decision (athenaeum#2069's behaviour for this one
        dimension/origin combination)."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"subject": "subject-x"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "subject-y"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale=(
                f"{NAME_COLLISION_RATIONALE_PREFIX}: 2 pages share the name "
                "'Canonical' (type: concept); classified ambiguous "
                "(canonical: canonical.md)."
            ),
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["subject"] == "subject-x"
        assert "subject-y" in meta.get("aliases", [])
        records = read_merge_provenance(wiki)
        assert "subject-y" in records[0]["aliases_added"]
        # The draft body carries no frontmatter of its own, so the
        # canonical's resolved value is recorded as widened even though
        # it is unchanged from the PRIOR canonical's own "subject-x".
        assert records[0]["coordinates_widened"]["subject"] == "subject-x"
        assert src_a.exists()
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)
        md = merges_path.read_text(encoding="utf-8")
        assert "- [x]" in md
        # No pending decision raised for this case.
        pending_path = wiki / "_pending_questions.md"
        if pending_path.exists():
            from athenaeum.answers import parse_pending_questions

            assert parse_pending_questions(pending_path) == []

    def test_name_collision_fold_undeterminable_canonical_takes_source_subject(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2071 AC: when the canonical's own ``subject`` is
        ``undeterminable`` (the degraded-resolver sentinel,
        ``parsed_coordinate`` normalizes it to ``None``) and exactly one
        concrete id exists among the folded sources, the canonical ends up
        carrying that one concrete id rather than staying undeterminable."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target,
            name="Canonical",
            body="OLD BODY\n",
            extra={"subject": "undeterminable"},
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "subject-x"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale=(
                f"{NAME_COLLISION_RATIONALE_PREFIX}: 2 pages share the name "
                "'Canonical' (type: concept); classified ambiguous "
                "(canonical: canonical.md)."
            ),
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["subject"] == "subject-x"
        records = read_merge_provenance(wiki)
        assert records[0]["coordinates_widened"]["subject"] == "subject-x"

    def test_non_human_non_collision_fold_with_differing_subject_still_refuses(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2069 AC2 (kept, athenaeum#2071 scope boundary),
        narrowed by athenaeum#2076: the IDENTITY-kind pick-one-and-alias
        shortcut above is gated on ``NAME_COLLISION_RATIONALE_PREFIX`` --
        a fold proposed through any OTHER path still hits the pre-existing
        hard refusal for a differing ``subject``, with no pending decision
        auto-applied, but ONLY when it is also non-human
        (``auto_applied=True``) -- a human approval of this same proposal
        instead raises ``fold_widen_impossible`` (see
        ``test_qualified_name_scan_fold_subject_mismatch_raises_fold_widen_impossible``
        below), never this narrowing refusal."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"subject": "subject-a"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "subject-b"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="some other detector scan found these two related",
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(
            merges_path, pm_id, "approve", store=_wiki_store(wiki), auto_applied=True
        )

        assert result["ok"] is False
        assert result["error_code"] == "fold_narrows_coordinate"
        # Nothing mutated -- same no-op-on-refusal contract as before.
        assert target.read_text(encoding="utf-8") == (
            "---\nname: Canonical\ntype: concept\nsubject: subject-a\n"
            "---\nOLD BODY\n"
        )
        assert src_a.exists()
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert not is_tombstone(src_meta)

    def test_qualified_name_scan_fold_widens_disjoint_scope_to_universal(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2076 AC1/AC4: a HUMAN-approved fold proposed by
        the qualified-name scan (athenaeum#1577) -- no
        ``NAME_COLLISION_RATIONALE_PREFIX`` rationale -- widens a disjoint
        ``claimed_scope`` to the universal marker exactly like a
        name-collision-scan proposal does, because the proposal's origin
        does not change the fold algebra once a human has ruled on it."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"claimed_scope": "team-a"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"claimed_scope": "team-b"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="athenaeum#1577 qualified-name scan: same qualified name",
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["claimed_scope"] == "*"
        records = read_merge_provenance(wiki)
        assert records[0]["coordinates_widened"]["scope"] == "*"
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)

    def test_wiki_dedupe_cluster_fold_widens_disjoint_scope_to_universal(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2076 AC1/AC4: a HUMAN-approved wiki-dedupe
        cluster proposal -- also no name-collision rationale -- widens a
        disjoint ``claimed_scope`` to the universal marker, same as the
        qualified-name-scan class above."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"claimed_scope": "team-a"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"claimed_scope": "team-b"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="wiki-dedupe cluster: 2 pages in the same semantic cluster",
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["claimed_scope"] == "*"
        records = read_merge_provenance(wiki)
        assert records[0]["coordinates_widened"]["scope"] == "*"
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)

    @pytest.mark.parametrize(
        "rationale",
        [
            "athenaeum#1577 qualified-name scan: same qualified name",
            "wiki-dedupe cluster: 2 pages in the same semantic cluster",
        ],
    )
    def test_non_collision_human_approved_fold_enum_mismatch_raises_fold_widen_impossible(
        self, tmp_path: Path, rationale: str
    ) -> None:
        """Issue athenaeum#2076 AC4 (retargeted by athenaeum#2083): a
        HUMAN-approved fold of any class still raises ``fold_widen_impossible``
        with a pending decision for an incompatible NON-identity dimension
        with no universal escape (here the ENUM ``memory-class``) when the
        canonical carries no class of its own (athenaeum#2115: a canonical
        that does keeps it). The
        IDENTITY-kind shortcut (athenaeum#2083) does not cover it. The
        structured skip detail (proposal id, dimension, both values) is
        present on the refusal."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="OLD BODY\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"memory_class": "guideline"}
        )
        src_b = wiki / "old-b.md"
        _write_wiki_page(
            src_b, name="Old B", body="b\n", extra={"memory_class": "fact"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a), str(src_b)],
            rationale=rationale,
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is False
        assert result["error_code"] == "fold_widen_impossible"
        assert result["proposal_id"] == pm_id
        assert result["dimension"] == "memory-class"
        assert {result["value_a"], result["value_b"]} == {"fact", "guideline"}
        # No mutation on refusal.
        assert src_a.exists()
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert not is_tombstone(src_meta)

    def test_fold_widen_impossible_raises_its_question_once_across_retries(
        self, tmp_path: Path
    ) -> None:
        """Seer review on Kromatic-Innovation/athenaeum#2076
        (Kromatic-Innovation/athenaeum#2081): a refused fold does not
        consume the approval, so ``ingest-answers`` retries it on every tick.
        The pending question must be raised ONCE while it is open -- a second
        identical refusal appends no second block."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="OLD BODY\n")
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"memory_class": "guideline"}
        )
        src_b = wiki / "old-b.md"
        _write_wiki_page(
            src_b, name="Old B", body="b\n", extra={"memory_class": "fact"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a), str(src_b)],
            rationale="wiki pages cluster on the same topic",
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        first = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        second = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert first["error_code"] == "fold_widen_impossible"
        assert second["error_code"] == "fold_widen_impossible"
        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        question = "Fold of 'canonical' cannot auto-widen its 'memory-class' coordinate"
        assert pending.count(question) == 1, pending

    def test_name_collision_fold_withdraws_stale_subject_widen_question(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2071 AC: a ``fold_widen_impossible`` pending
        question a PRIOR (pre-athenaeum#2071) ``ingest-answers`` tick raised
        for this exact fold's ``subject`` coordinate must be withdrawn
        (resolved, never re-raised) once the fold applies automatically --
        reuses :func:`athenaeum.answers.resolve_by_id`, the same path a
        human answering by hand goes through."""
        from athenaeum.answers import parse_pending_questions, raise_pending_question

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"subject": "subject-x"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "subject-y"}
        )

        init_git_repo(wiki)
        pending_path = wiki / "_pending_questions.md"
        raise_pending_question(
            pending_path,
            question=(
                "Fold of 'canonical' cannot auto-widen its 'subject' "
                "coordinate — what should the canonical's value be?"
            ),
            context="pre-fix athenaeum#2069 question, stale once athenaeum#2071 ships",
            entity="canonical",
            source=str(target),
        )
        assert len(parse_pending_questions(pending_path)) == 1
        assert parse_pending_questions(pending_path)[0].answered is False

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale=(
                f"{NAME_COLLISION_RATIONALE_PREFIX}: 2 pages share the name "
                "'Canonical' (type: concept); classified ambiguous "
                "(canonical: canonical.md)."
            ),
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        questions = parse_pending_questions(pending_path)
        assert len(questions) == 1
        assert questions[0].answered is True

    @pytest.mark.parametrize(
        "rationale",
        [
            "athenaeum#1577 qualified-name scan: same qualified name",
            "operator ruling 2026-10-15",
        ],
    )
    def test_human_approved_non_collision_fold_picks_canonical_subject_and_aliases(
        self, tmp_path: Path, rationale: str
    ) -> None:
        """Issue athenaeum#2083 AC1/AC3 (operator ruling 2026-10-22): a
        HUMAN-approved qualified-name-scan or manual fold with differing
        concrete ``subject`` ids applies -- the canonical's id wins, the
        source's id is kept as an alias, and the provenance ledger records
        the chosen id and the alias exactly as for a name-collision fold."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"subject": "subject-x"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "subject-y"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale=rationale,
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["subject"] == "subject-x"
        assert "subject-y" in meta.get("aliases", [])
        records = read_merge_provenance(wiki)
        assert "subject-y" in records[0]["aliases_added"]
        assert records[0]["coordinates_widened"]["subject"] == "subject-x"
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)

    def test_human_approved_non_collision_fold_withdraws_stale_subject_widen_question(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2083 AC2: the stale ``fold_widen_impossible``
        question a prior tick raised is withdrawn through the existing
        athenaeum#2071 path when a human-approved non-collision fold
        now succeeds."""
        from athenaeum.answers import parse_pending_questions, raise_pending_question

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"subject": "subject-x"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "undeterminable"}
        )
        src_b = wiki / "old-b.md"
        _write_wiki_page(
            src_b, name="Old B", body="b\n", extra={"subject": "subject-z"}
        )

        init_git_repo(wiki)
        pending_path = wiki / "_pending_questions.md"
        raise_pending_question(
            pending_path,
            question=(
                "Fold of 'canonical' cannot auto-widen its 'subject' "
                "coordinate — what should the canonical's value be?"
            ),
            context="stale fold_widen_impossible question",
            entity="canonical",
            source=str(target),
        )
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a), str(src_b)],
            rationale="athenaeum#1577 qualified-name scan: same qualified name",
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["subject"] == "subject-x"
        assert "subject-z" in meta.get("aliases", [])
        questions = parse_pending_questions(pending_path)
        assert len(questions) == 1
        assert questions[0].answered is True

    def test_identity_resolved_subject_leaves_a_different_proposals_widen_question_open(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2117 AC1: ``entity + dimension`` alone is
        proposal-blind. Two proposals, P1 and P2, both fold into the same
        canonical and each has an open ``subject`` widen question naming
        its OWN ``(proposal <id>)`` in the description (the athenaeum#2115
        marker). Resolving P1's subject through the athenaeum#2071/#2083
        IDENTITY shortcut must withdraw only P1's question -- P2's fold has
        not been decided, so its question must stay open. Against the
        unmodified entity+dimension-only matcher this fails: both get
        withdrawn."""
        from athenaeum.answers import parse_pending_questions, raise_pending_question

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"subject": "subject-x"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "subject-y"}
        )
        src_b = wiki / "old-b.md"
        _write_wiki_page(
            src_b, name="Old B", body="b\n", extra={"subject": "subject-z"}
        )

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="operator ruling 2026-10-24: P1 same real-world thing",
            draft_merged_body="NEW BODY A\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_b)],
            rationale="operator ruling 2026-10-24: P2 same real-world thing",
            draft_merged_body="NEW BODY B\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        proposals = parse_pending_merges(merges_path)
        assert len(proposals) == 2
        pm1_id = next(p.id for p in proposals if "old-a.md" in p.sources[0])
        pm2_id = next(p.id for p in proposals if "old-b.md" in p.sources[0])

        pending_path = wiki / "_pending_questions.md"
        question_text = (
            "Fold of 'canonical' cannot auto-widen its 'subject' "
            "coordinate — what should the canonical's value be?"
        )
        # Each question cites its OWN source page in the header (rather
        # than both citing the shared canonical) so the two blocks mint
        # distinct ids -- the real raiser always uses the same
        # question/source text, so two widen questions against the same
        # canonical + dimension raised the same day collide on id
        # (:func:`athenaeum.answers._make_id` hashes header + question
        # text only); that collision is a separate, out-of-scope concern
        # from the proposal-blind matching this test targets, so it is
        # avoided here rather than exercised.
        raise_pending_question(
            pending_path,
            question=question_text,
            context=(
                f"Human-approved fold (proposal {pm1_id}) into 'canonical' "
                "found incompatible 'subject' values ('subject-x' vs "
                "'subject-y')."
            ),
            entity="canonical",
            source=str(src_a),
        )
        raise_pending_question(
            pending_path,
            question=question_text,
            context=(
                f"Human-approved fold (proposal {pm2_id}) into 'canonical' "
                "found incompatible 'subject' values ('subject-x' vs "
                "'subject-z')."
            ),
            entity="canonical",
            source=str(src_b),
        )
        before = parse_pending_questions(pending_path)
        assert len(before) == 2
        assert all(not pq.answered for pq in before)

        result = resolve_merge(merges_path, pm1_id, "approve", store=_wiki_store(wiki))
        assert result["ok"] is True, result

        after = parse_pending_questions(pending_path)
        assert len(after) == 2
        by_proposal = {
            pm1_id: next(pq for pq in after if pm1_id in pq.description),
            pm2_id: next(pq for pq in after if pm2_id in pq.description),
        }
        assert by_proposal[pm1_id].answered is True
        assert by_proposal[pm2_id].answered is False

    def test_identity_resolved_subject_still_withdraws_marker_less_legacy_widen_question(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2117 AC2: a widen question raised before the
        athenaeum#2115 ``(proposal <id>)`` description marker existed carries
        no proposal id at all. The athenaeum#2117 proposal filter must not
        strand it -- it is still withdrawn by entity + dimension, same as
        before this fix."""
        from athenaeum.answers import parse_pending_questions, raise_pending_question

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(
            target, name="Canonical", body="OLD BODY\n", extra={"subject": "subject-x"}
        )
        src_a = wiki / "old-a.md"
        _write_wiki_page(
            src_a, name="Old A", body="a\n", extra={"subject": "subject-y"}
        )

        init_git_repo(wiki)
        pending_path = wiki / "_pending_questions.md"
        raise_pending_question(
            pending_path,
            question=(
                "Fold of 'canonical' cannot auto-widen its 'subject' "
                "coordinate — what should the canonical's value be?"
            ),
            context="pre-athenaeum#2115 legacy question, no proposal marker",
            entity="canonical",
            source=str(target),
        )
        assert parse_pending_questions(pending_path)[0].answered is False

        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="operator ruling 2026-10-24: legacy marker-less fallback",
            draft_merged_body="NEW BODY\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        questions = parse_pending_questions(pending_path)
        assert len(questions) == 1
        assert questions[0].answered is True


# ---------------------------------------------------------------------------
# Issue athenaeum#2115 — widen-question read-back, canonical-keeps-class rule,
# superseded-question withdrawal, stub-canonical coordinates.
# ---------------------------------------------------------------------------


def _fold_setup(
    wiki: Path,
    *,
    canonical_extra: dict | None,
    source_classes: list[str],
    rationale: str = "athenaeum#1577 qualified-name scan: same qualified name",
    canonical_text: str | None = None,
) -> tuple[Path, Path, str, list[Path]]:
    """A wiki with one canonical page, one source per entry of
    *source_classes*, git-initialised, and one fold-into-existing proposal.
    Returns ``(target, merges_path, proposal_id, sources)``."""
    wiki.mkdir()
    target = wiki / "canonical.md"
    if canonical_text is not None:
        target.write_text(canonical_text, encoding="utf-8")
    else:
        _write_wiki_page(target, name="Canonical", body="OLD BODY\n", extra=canonical_extra)
    sources: list[Path] = []
    for i, cls in enumerate(source_classes):
        src = wiki / f"old-{i}.md"
        _write_wiki_page(src, name=f"Old {i}", body=f"{i}\n", extra={"memory_class": cls})
        sources.append(src)
    init_git_repo(wiki)
    merges_path = wiki / "_pending_merges.md"
    write_pending_merge(
        merges_path,
        store=_wiki_store(merges_path.parent),
        merge_target_name="Canonical",
        sources=[str(s) for s in sources],
        rationale=rationale,
        draft_merged_body="NEW BODY\n",
        confidence=0.9,
        write_kind="fold-into-existing",
    )
    return target, merges_path, parse_pending_merges(merges_path)[0].id, sources


class TestWidenQuestionReadBack:
    def test_answered_widen_question_is_consumed_and_recorded(
        self, tmp_path: Path
    ) -> None:
        """AC1: once the question raised for (proposal, dimension) is
        answered, the fold applies with the canonical's value set to the
        answer and the ledger names the answer id. Counter-example (the old
        behaviour): the fold is refused again after the answer."""
        from athenaeum.answers import parse_pending_questions, resolve_by_id

        wiki = tmp_path / "wiki"
        target, merges_path, pm_id, _ = _fold_setup(
            wiki, canonical_extra=None, source_classes=["guideline", "fact"]
        )
        first = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert first["error_code"] == "fold_widen_impossible"
        pending = wiki / "_pending_questions.md"
        (question,) = parse_pending_questions(pending)
        assert resolve_by_id(pending, question.id, "fact")["ok"]

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["memory_class"] == "fact"
        record = read_merge_provenance(wiki)[0]
        assert record["coordinates_widened"]["memory-class"] == "fact"
        assert record["widen_answers"] == {"memory-class": question.id}

    def test_answer_already_archived_is_still_consumed(self, tmp_path: Path) -> None:
        """AC1: an ingest-answers tick archives an answered block; the
        read-back must find the answer in the archive too."""
        from athenaeum.answer_ingest import ingest_answers
        from athenaeum.answers import parse_pending_questions, resolve_by_id

        wiki = tmp_path / "wiki"
        target, merges_path, pm_id, _ = _fold_setup(
            wiki, canonical_extra=None, source_classes=["guideline", "fact"]
        )
        resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        pending = wiki / "_pending_questions.md"
        (question,) = parse_pending_questions(pending)
        resolve_by_id(pending, question.id, "guideline")
        ingest_answers(pending, _kstore(tmp_path / "raw"), quiet=True)
        assert (wiki / "_pending_questions_archive.md").exists()
        assert parse_pending_questions(pending) == []

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["memory_class"] == "guideline"

    def test_free_text_answer_never_lands_in_frontmatter(self, tmp_path: Path) -> None:
        """AC2 counter-example: an answer that is not one of the offered
        values is not written onto the page; the fold stays refused and a
        fresh question is raised."""
        from athenaeum.answers import parse_pending_questions, resolve_by_id

        wiki = tmp_path / "wiki"
        target, merges_path, pm_id, _ = _fold_setup(
            wiki, canonical_extra=None, source_classes=["guideline", "fact"]
        )
        resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        pending = wiki / "_pending_questions.md"
        (question,) = parse_pending_questions(pending)
        resolve_by_id(pending, question.id, "make it pirate-flavoured")

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["error_code"] == "fold_widen_impossible"
        assert "pirate" not in target.read_text(encoding="utf-8")
        assert len([q for q in parse_pending_questions(pending) if not q.answered]) == 1

    def test_answer_is_not_inherited_by_another_proposal_into_same_canonical(
        self, tmp_path: Path
    ) -> None:
        """Two proposals fold into the same class-less canonical; answering
        P1's question must not unblock P2, whose own question stays open."""
        from athenaeum.answers import parse_pending_questions, resolve_by_id

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="OLD BODY\n")
        srcs = {}
        for n, cls in (("a", "guideline"), ("b", "fact"), ("c", "reference"), ("d", "fact")):
            p = wiki / f"old-{n}.md"
            _write_wiki_page(p, name=f"Old {n}", body=f"{n}\n", extra={"memory_class": cls})
            srcs[n] = p
        init_git_repo(wiki)
        merges = wiki / "_pending_merges.md"
        for pair, label in ((("a", "b"), "P1"), (("c", "d"), "P2")):
            write_pending_merge(
                merges,
                store=_wiki_store(merges.parent),
                merge_target_name="Canonical",
                sources=[str(srcs[k]) for k in pair],
                rationale=f"athenaeum#1577 qualified-name scan: {label}",
                draft_merged_body=f"NEW {label}\n",
                confidence=0.9,
                write_kind="fold-into-existing",
            )
        p1, p2 = [pm.id for pm in parse_pending_merges(merges)]
        assert p1 != p2
        pending = wiki / "_pending_questions.md"

        first = resolve_merge(merges, p1, "approve", store=_wiki_store(wiki))
        assert first["error_code"] == "fold_widen_impossible"
        (q1,) = parse_pending_questions(pending)
        assert f"(proposal {p1})" in q1.description
        assert resolve_by_id(pending, q1.id, "fact")["ok"]

        second = resolve_merge(merges, p2, "approve", store=_wiki_store(wiki))

        assert second["ok"] is False
        assert second["error_code"] == "fold_widen_impossible"
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert "memory_class" not in meta
        open_qs = [q for q in parse_pending_questions(pending) if not q.answered]
        assert len(open_qs) == 1
        assert f"(proposal {p2})" in open_qs[0].description

    def test_widen_question_offers_both_source_values_and_canonical_value(
        self, tmp_path: Path
    ) -> None:
        """AC2: the item's published response_schema is an enum of the two
        source values plus the canonical's current value when it has one."""
        from athenaeum.answers import parse_pending_questions
        from athenaeum.decision_framing import frame_decision, widen_candidates
        from athenaeum.decisions import question_to_decision

        wiki = tmp_path / "wiki"
        # An auto-applied name-collision fold is widen-eligible but not a
        # human approve, so the canonical's own class is offered, not kept.
        _, merges_path, pm_id, _ = _fold_setup(
            wiki,
            canonical_extra={"memory_class": "fact"},
            source_classes=["guideline", "reference"],
            rationale=f"{NAME_COLLISION_RATIONALE_PREFIX}: 3 pages share a name",
        )
        result = resolve_merge(
            merges_path, pm_id, "approve", store=_wiki_store(wiki), auto_applied=True
        )
        assert result["error_code"] == "fold_widen_impossible"
        (question,) = parse_pending_questions(wiki / "_pending_questions.md")
        assert widen_candidates(question.description) == ["fact", "guideline", "reference"]

        framed = frame_decision(question_to_decision(question), max_context_tokens=4000)
        verdict = framed["response_schema"]["properties"]["verdict"]
        assert verdict["enum"] == ["fact", "guideline", "reference"]

    def test_canonical_class_kept_on_human_approved_fold(self, tmp_path: Path) -> None:
        """AC3: a canonical carrying a memory_class keeps it on a human
        approve and the differing source values are recorded in provenance."""
        wiki = tmp_path / "wiki"
        target, merges_path, pm_id, _ = _fold_setup(
            wiki, canonical_extra={"memory_class": "fact"}, source_classes=["guideline"]
        )

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["memory_class"] == "fact"
        record = read_merge_provenance(wiki)[0]
        assert record["coordinates_kept"] == {
            "memory-class": {"kept": "fact", "differing": ["guideline"]}
        }
        assert not (wiki / "_pending_questions.md").exists()

    def test_classless_canonical_raises_the_question(self, tmp_path: Path) -> None:
        """AC3: only a canonical with no class gets the widen question."""
        wiki = tmp_path / "wiki"
        _, merges_path, pm_id, _ = _fold_setup(
            wiki, canonical_extra=None, source_classes=["guideline", "fact"]
        )

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["error_code"] == "fold_widen_impossible"
        assert result["dimension"] == "memory-class"
        assert (wiki / "_pending_questions.md").exists()

    def test_auto_applied_fold_keeps_the_hard_refusal(self, tmp_path: Path) -> None:
        """AC3 counter-example: an auto-applied (non-human) fold must not
        silently widen memory-class even when the canonical carries one."""
        wiki = tmp_path / "wiki"
        target, merges_path, pm_id, _ = _fold_setup(
            wiki,
            canonical_extra={"memory_class": "fact"},
            source_classes=["guideline"],
            rationale="T2 auto-finalize",
        )

        result = resolve_merge(
            merges_path, pm_id, "approve", store=_wiki_store(wiki), auto_applied=True
        )

        assert result["ok"] is False
        assert result["error_code"] == "fold_narrows_coordinate"
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["memory_class"] == "fact"
        # A refusal writes no ledger row at all.
        assert read_merge_provenance(wiki) == []

    def test_applied_fold_withdraws_every_open_widen_question(
        self, tmp_path: Path
    ) -> None:
        """AC4: the 2026-10-22 ``subject`` question shape (open, naming the
        proposal) is closed with a superseded outcome once the fold applies.
        Counter-example: it staying open forever."""
        from athenaeum.answers import parse_pending_questions, raise_pending_question

        wiki = tmp_path / "wiki"
        target, merges_path, pm_id, _ = _fold_setup(
            wiki, canonical_extra={"subject": "subject-x"}, source_classes=["fact"]
        )
        pending = wiki / "_pending_questions.md"
        raise_pending_question(
            pending,
            question=(
                "Fold of 'canonical' cannot auto-widen its 'subject' "
                "coordinate — what should the canonical's value be?"
            ),
            context=f"Human-approved fold (proposal {pm_id}) into 'canonical' x.",
            entity="canonical",
            source=str(target),
        )
        raise_pending_question(
            pending,
            question=(
                "Fold of 'canonical' cannot auto-widen its 'memory-class' "
                "coordinate — what should the canonical's value be?"
            ),
            context="Human-approved fold (proposal ffffffffffff) into 'canonical' x.",
            entity="canonical",
            source=str(target),
        )

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        by_text = {q.question: q for q in parse_pending_questions(pending)}
        ours = next(q for t, q in by_text.items() if "'subject'" in t)
        other = next(q for t, q in by_text.items() if "'memory-class'" in t)
        assert ours.answered is True
        # Issue athenaeum#2514 AC4 withdraws this one EARLIER — in the widen
        # loop, the moment `subject` stops needing a human — so the note now
        # comes from `_withdraw_stale_widen_question` rather than the
        # end-of-fold "Superseded" sweep. What this case guards is unchanged:
        # the question does not stay open.
        assert "no longer needs an answer" in "\n".join(ours.answer_lines)
        # A question for a DIFFERENT proposal is untouched.
        assert other.answered is False

    def test_archived_proposal_withdraws_its_widen_question(
        self, tmp_path: Path
    ) -> None:
        """AC4: archiving a (here rejected) proposal supersedes its open
        widen question."""
        from athenaeum.answers import parse_pending_questions
        from athenaeum.pending_merges import ingest_resolved_merges

        wiki = tmp_path / "wiki"
        _, merges_path, pm_id, _ = _fold_setup(
            wiki, canonical_extra=None, source_classes=["guideline", "fact"]
        )
        resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        pending = wiki / "_pending_questions.md"
        assert parse_pending_questions(pending)[0].answered is False
        resolve_merge(merges_path, pm_id, "reject", store=_wiki_store(wiki))

        assert ingest_resolved_merges(merges_path, store=_wiki_store(wiki)) == 1

        assert parse_pending_questions(pending)[0].answered is True

    def test_stub_canonical_is_never_left_without_a_class(self, tmp_path: Path) -> None:
        """AC5: a "From wiki/..." stub canonical with no frontmatter takes
        the class from the sources that carry one, and the ledger records
        it. Counter-example: a stub left with empty frontmatter."""
        wiki = tmp_path / "wiki"
        target, merges_path, pm_id, _ = _fold_setup(
            wiki,
            canonical_extra=None,
            canonical_text="From `wiki/old-0.md`\n",
            source_classes=["guideline", "guideline"],
        )

        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is True, result
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["memory_class"] == "guideline"
        record = read_merge_provenance(wiki)[0]
        assert record["coordinates_widened"] == {"memory-class": "guideline"}
        # The new ledger fields are omitted unless non-empty.
        assert "widen_answers" not in record and "coordinates_kept" not in record


# ---------------------------------------------------------------------------
# AC 7 — fold-graph invariants (issue athenaeum#716): acyclic refusal,
# exactly-one-live-canonical (including the chained case), and the
# already-tombstoned-source refusal.
# ---------------------------------------------------------------------------


class TestFoldGraphInvariants:
    def test_fold_refuses_into_an_already_tombstoned_target(self, tmp_path: Path) -> None:
        """A fold target that is itself already a tombstone is refused —
        this single check is BOTH the acyclic guarantee (a live node can
        never have an outgoing edge, so nothing can loop back to one) and
        the exactly-one-live-canonical guarantee (a tombstone is not a live
        canonical of anything new) at once."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # "already-folded" is itself a tombstone pointing at "elsewhere".
        target = wiki / "already-folded.md"
        _write_tombstone_page(target, name="Already Folded", folded_into="elsewhere")
        wiki_elsewhere = wiki / "elsewhere.md"
        _write_wiki_page(wiki_elsewhere, name="Elsewhere", body="e\n")
        src_a = wiki / "new-source.md"
        _write_wiki_page(src_a, name="New Source", body="a\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Already Folded",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is False
        assert result["error_code"] == "fold_target_is_tombstone"
        assert result["resolved_block"] is None
        assert src_a.exists()
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert not is_tombstone(src_meta)

    def test_fold_refuses_an_already_tombstoned_source(self, tmp_path: Path) -> None:
        """A source that is already a tombstone (folded into a DIFFERENT
        canonical) must not be re-folded — a tombstone's folded_into is set
        once and never overwritten, which is also what keeps the graph
        acyclic by construction."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="c\n")
        other_target = wiki / "other.md"
        _write_wiki_page(other_target, name="Other", body="o\n")
        src_a = wiki / "already-folded-elsewhere.md"
        _write_wiki_page(src_a, name="Already Folded Elsewhere", body="a\n")
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        # Folded elsewhere after it was proposed (athenaeum#4154 keeps a
        # tombstoned source from being proposed at all).
        _write_tombstone_page(
            src_a, name="Already Folded Elsewhere", folded_into="other", body="a\n"
        )
        init_git_repo(wiki)
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is False
        assert result["error_code"] == "fold_source_already_tombstoned"
        assert result["resolved_block"] is None
        # The source's ORIGINAL fold target is unchanged.
        src_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        assert tombstone_target(src_meta) == "other"
        # The would-be new canonical was never written.
        assert target.read_text(encoding="utf-8") == (
            "---\nname: Canonical\ntype: concept\n---\nc\n"
        )

        # Issue athenaeum#2072: this refusal is PERMANENT (a tombstone's
        # folded_into never re-points), so the block is archived — not left
        # queued to be re-refused identically forever.
        assert result["archived"] is True
        assert pm_id not in {pm.id for pm in parse_pending_merges(merges_path)}
        archive_text = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
        assert "fold_source_already_tombstoned" in archive_text
        assert "already-folded-elsewhere.md" in archive_text

        # The outcome is recorded on the provenance ledger like any other
        # resolution, but explicitly marked as NOT applied.
        records = read_merge_provenance(wiki)
        assert len(records) == 1
        assert records[0]["merge_id"] == pm_id
        assert records[0]["applied"] is False
        assert records[0]["error_code"] == "fold_source_already_tombstoned"

        # A second attempt at the SAME merge id no longer re-emits
        # `fold_source_already_tombstoned` — the block is gone from the
        # primary file, so it is a clean, distinct `id_not_found` instead
        # of an endless identical refusal.
        second = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))
        assert second["ok"] is False
        assert second["error_code"] == "id_not_found"

    def test_chained_fold_leaves_exactly_one_live_canonical(self, tmp_path: Path) -> None:
        """A folds into B, B LATER folds into C — both steps are legitimate
        (B is live at the time it absorbs A, and still live at the time IT
        is folded into C). After both: exactly one live page among
        {A, B, C} — C — proving the fold-graph invariant holds across a
        chain, not just a single fold."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        page_a = wiki / "page-a.md"
        page_b = wiki / "page-b.md"
        page_c = wiki / "page-c.md"
        _write_wiki_page(page_a, name="Page A", body="a\n")
        _write_wiki_page(page_b, name="Page B", body="b\n")
        _write_wiki_page(page_c, name="Page C", body="c\n")
        init_git_repo(wiki)

        merges_path = wiki / "_pending_merges.md"

        # Fold A into B.
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Page B",
            sources=[str(page_a)],
            rationale="r",
            draft_merged_body="merged ab\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id_1 = next(
            pm.id for pm in parse_pending_merges(merges_path) if not pm.resolved
        )
        result_1 = resolve_merge(merges_path, pm_id_1, "approve", store=_wiki_store(wiki))
        assert result_1["ok"] is True, result_1

        # B (still live at this point) now folds into C.
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Page C",
            sources=[str(page_b)],
            rationale="r",
            draft_merged_body="merged bc\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id_2 = next(
            pm.id for pm in parse_pending_merges(merges_path) if not pm.resolved
        )
        result_2 = resolve_merge(merges_path, pm_id_2, "approve", store=_wiki_store(wiki))
        assert result_2["ok"] is True, result_2

        a_meta, _ = parse_frontmatter(page_a.read_text(encoding="utf-8"))
        b_meta, _ = parse_frontmatter(page_b.read_text(encoding="utf-8"))
        c_meta, _ = parse_frontmatter(page_c.read_text(encoding="utf-8"))
        live = [
            p
            for p, meta in (("A", a_meta), ("B", b_meta), ("C", c_meta))
            if not is_tombstone(meta)
        ]
        assert live == ["C"]
        assert tombstone_target(a_meta) == "page-b"
        assert tombstone_target(b_meta) == "page-c"

    def test_fold_refuses_to_unite_a_rejected_pair(self, tmp_path: Path) -> None:
        """athenaeum#2546 ("honoured everywhere" / "the resolver"): folding
        TWO sources that are mutually merge_rejected_with into the SAME
        canonical is refused in one shot — this is the direct case; the
        transitive "A+X approved, then separately B+X approved" case is
        covered at the clusterer level (test_wiki_dedupe.py), since the
        resolver only ever sees one already-queued proposal at a time.
        """
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        target = wiki / "canonical.md"
        _write_wiki_page(target, name="Canonical", body="c\n")
        src_a = wiki / "page-a.md"
        _write_wiki_page(
            src_a,
            name="Page A",
            body="a\n",
            extra={"merge_rejected_with": '["Page B"]'},
        )
        src_b = wiki / "page-b.md"
        _write_wiki_page(src_b, name="Page B", body="b\n")

        init_git_repo(wiki)
        merges_path = wiki / "_pending_merges.md"
        write_pending_merge(
            merges_path,
            store=_wiki_store(merges_path.parent),
            merge_target_name="Canonical",
            sources=[str(src_a), str(src_b)],
            rationale="r",
            draft_merged_body="merged\n",
            confidence=0.9,
            write_kind="fold-into-existing",
        )
        pm_id = parse_pending_merges(merges_path)[0].id
        result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

        assert result["ok"] is False
        assert result["error_code"] == "fold_rejected_pair"
        assert result["resolved_block"] is None
        # Nothing was written — neither source was tombstoned.
        a_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
        b_meta, _ = parse_frontmatter(src_b.read_text(encoding="utf-8"))
        assert not is_tombstone(a_meta)
        assert not is_tombstone(b_meta)
        # The proposal is NOT archived — a human revoking the link (via
        # `athenaeum decisions revoke-merge-rejection`) makes the SAME
        # queued proposal approvable on a later retry.
        assert pm_id in {pm.id for pm in parse_pending_merges(merges_path)}
