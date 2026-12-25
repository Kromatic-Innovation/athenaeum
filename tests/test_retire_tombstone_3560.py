# SPDX-License-Identifier: Apache-2.0
"""Reversible retirement (``athenaeum retire --mode tombstone`` / ``--restore``) and
the ``coordinate`` dismiss verdict (athenaeum#3560)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli
from athenaeum.answers import parse_pending_questions
from athenaeum.decision_answers import (
    CoordinateAnswerRefused,
    apply_decision_answers,
    write_decision_answer,
)
from athenaeum.decisions import list_pending_decisions
from athenaeum.fold_graph_lint import scan_fold_graph
from athenaeum.models import is_retired, is_tombstone, parse_frontmatter
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.retire_tombstone import restore_text, retire_text
from athenaeum.search import FTS5Backend, query_fts5_index
from athenaeum.storage.runlock import RunLock
from athenaeum.uid_collision_lint import scan_uid_collisions
from tests.store_support import queue_store
from tests.test_coordinate_answer_loop import _seed_underdetermined_coordinate_item


def _wiki_store(wiki: Path) -> Any:
    """The store whose wiki is the folder *wiki* (``<root>/wiki``): the root's real store."""

    return _store(wiki.parent)


def _store(root: Path):
    """The store of the knowledge root *root* (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True
    ).stdout


def _page(uid: str, name: str, extra: str = "", body: str = "body") -> str:
    return f"---\nuid: {uid}\nname: {name}\ntype: project\n{extra}---\n\n{body}\n"


@pytest.fixture
def kroot(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "canon-rule.md").write_text(_page("c001", "Canon Rule", body="zebra rule"))
    for i, status in enumerate(("folded", "folded", "contradiction-flagged")):
        (wiki / f"tomb-{i}.md").write_text(
            _page(
                f"t00{i}",
                f"Tomb {i}",
                extra=f"status: {status}\nfolded_into: canon-rule\nembedded: false\n",
            )
        )
    (wiki / "nofold.md").write_text(_page("n001", "Nofold", body="zebra note"))
    (wiki / "keeper.md").write_text(_page("k001", "Keeper", body="giraffe fact"))
    # no uid at all: addressable by filename stem only
    (wiki / "no-uid-page.md").write_text("---\nname: No Uid Page\ntype: project\n---\n\nbody\n")
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "seed")
    return root


def _run(*argv: str) -> int:
    return cli.main(["retire", *argv])


def _snapshot(wiki: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(wiki.glob("[!_]*.md"))}


class TestTextRoundTrip:
    @pytest.mark.parametrize(
        "extra",
        [
            "",
            "status: active\n",
            "status: folded\nfolded_into: x\nembedded: false\n",
            "embedded: true\ntags: [a, b]\n",
            "status:   draft  \n",
        ],
    )
    def test_restore_is_byte_identical(self, extra: str) -> None:
        text = _page("u1", "N", extra=extra)
        retired = retire_text(text, 'out "of" scope', "2026-01-01T00:00:00Z")
        meta, _ = parse_frontmatter(retired)
        assert is_retired(meta) and is_tombstone(meta)
        assert meta["embedded"] is False
        assert meta["retired_reason"] == 'out "of" scope'
        assert restore_text(retired) == text

    def test_refuses_a_double_retire_and_a_plain_restore(self) -> None:
        text = _page("u1", "N")
        retired = retire_text(text, "r", "t")
        with pytest.raises(ValueError):
            retire_text(retired, "r", "t")
        with pytest.raises(ValueError):
            restore_text(text)


class TestRetireCommand:
    def test_dry_run_changes_nothing(self, kroot: Path) -> None:
        before = _snapshot(kroot / "wiki")
        rc = _run("--uids", "c001", "--mode", "tombstone", "--reason", "r", "--path", str(kroot))
        assert rc == 2
        assert _snapshot(kroot / "wiki") == before
        assert _git(kroot, "status", "--porcelain", "--", "wiki") == ""

    def test_retire_carries_tombstones_and_restore_is_byte_identical(
        self, kroot: Path
    ) -> None:
        wiki = kroot / "wiki"
        before = _snapshot(wiki)
        head = _git(kroot, "rev-parse", "HEAD")
        rc = _run(
            "--uids", "c001", "no-uid-page.md", "--mode", "tombstone", "--reason", "out of scope",
            "--apply", "--path", str(kroot), "--cache-dir", str(kroot.parent / "cache"),
        )
        assert rc == 0
        # the file and its history are kept, and every carried tombstone is retired
        for name in ("canon-rule", "tomb-0", "tomb-1", "tomb-2", "no-uid-page"):
            meta, _ = parse_frontmatter((wiki / f"{name}.md").read_text())
            assert is_retired(meta), name
            assert meta["retired_reason"] == "out of scope"
        assert not is_retired(parse_frontmatter((wiki / "keeper.md").read_text())[0])
        assert _git(kroot, "rev-parse", "HEAD") != head
        assert _git(kroot, "status", "--porcelain", "--", "wiki") == ""
        # fold-lint reports no dangling or live-less fold set
        assert scan_fold_graph(_store(kroot)).violations == []
        # retired pages are gone from the entity index
        index = (wiki / "_index.md").read_text()
        assert "Canon Rule" not in index and "Keeper" in index

        rc = _run(
            "--restore", "--uids", "canon-rule", "no-uid-page", "--apply",
            "--path", str(kroot), "--cache-dir", str(kroot.parent / "cache"),
        )
        assert rc == 0
        assert _snapshot(wiki) == before

    def test_unknown_token_aborts_the_whole_run(self, kroot: Path) -> None:
        before = _snapshot(kroot / "wiki")
        rc = _run(
            "--uids", "c001", "nope", "--mode", "tombstone", "--reason", "r", "--apply",
            "--path", str(kroot),
        )
        assert rc == 1
        assert _snapshot(kroot / "wiki") == before

    def test_reason_required_to_retire(self, kroot: Path) -> None:
        assert _run("--uids", "c001", "--mode", "tombstone", "--path", str(kroot)) == 1

    def test_pending_merge_naming_a_retired_page_is_withdrawn(self, kroot: Path) -> None:
        wiki = kroot / "wiki"
        merges = wiki / "_pending_merges.md"
        write_pending_merge(
            merges, store=queue_store(merges),
            sources=[str(wiki / "nofold.md"), str(wiki / "keeper.md")],
            merge_target_name="Nofold",
            rationale="dup",
            draft_merged_body="merged",
            confidence=0.9,
        )
        write_pending_merge(
            merges, store=queue_store(merges),
            sources=[str(wiki / "keeper.md")],
            merge_target_name="Keeper Two",
            rationale="dup",
            draft_merged_body="merged",
            confidence=0.9,
        )
        _git(kroot, "add", "-A")
        _git(kroot, "commit", "-m", "queue")
        rc = _run(
            "--uids", "nofold", "--mode", "tombstone", "--reason", "r", "--apply",
            "--path", str(kroot), "--cache-dir", str(kroot.parent / "cache"),
        )
        assert rc == 0
        open_blocks = [m for m in parse_pending_merges(merges) if not m.resolved]
        assert [m.merge_target_name for m in open_blocks] == ["Keeper Two"]


class TestSurfacesHonourRetirement:
    @pytest.fixture
    def retired(self, kroot: Path) -> Path:
        assert (
            _run(
                "--uids", "n001", "--mode", "tombstone", "--reason", "r", "--apply",
                "--path", str(kroot), "--cache-dir", str(kroot.parent / "cache"),
            )
            == 0
        )
        return kroot

    def test_recall_index_excludes_it(self, retired: Path, tmp_path: Path) -> None:
        cache = tmp_path / "idx"
        FTS5Backend().build_index(_store(retired), cache)
        hits = [r[0] for r in query_fts5_index("zebra", cache)]
        assert "nofold.md" not in hits
        assert "canon-rule.md" in hits

    def test_uid_collision_lint_marks_it_a_tombstone(self, retired: Path) -> None:
        wiki = retired / "wiki"
        (wiki / "nofold-dup.md").write_text(_page("n001", "Other", body="x"))
        report = scan_uid_collisions(_store(retired))
        assert len(report.collisions) == 1
        flags = {p.tombstone for p in report.collisions[0].pages}
        assert flags == {True, False}

    def test_dedupe_candidates_skip_it(self, retired: Path) -> None:
        from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates

        (retired / "wiki" / "keeper.md").write_text(
            _page("k001", "Keeper", body="giraffe fact").replace("project", "concept")
        )
        found = discover_wiki_dedupe_candidates(
            _wiki_store(retired / "wiki"), reader=lambda p: p.read_text()  # type: ignore[arg-type,return-value]
        )
        names = [c.path.name for c in found]
        assert "keeper.md" in names and "nofold.md" not in names
        # the control: the same page, un-retired, IS a candidate
        (retired / "wiki" / "nofold.md").write_text(
            _page("n001", "Nofold", body="zebra note").replace("project", "concept")
        )
        names = [
            c.path.name
            for c in discover_wiki_dedupe_candidates(
                _wiki_store(retired / "wiki"), reader=lambda p: p.read_text()  # type: ignore[arg-type,return-value]
            )
        ]
        assert "nofold.md" in names

    def test_decisions_list_drops_items_naming_it(self, kroot: Path) -> None:
        wiki = kroot / "wiki"
        write_pending_merge(
            wiki / "_pending_merges.md", store=queue_store(wiki / "_pending_merges.md"),
            sources=[str(wiki / "nofold.md"), str(wiki / "keeper.md")],
            merge_target_name="Nofold",
            rationale="dup",
            draft_merged_body="merged",
            confidence=0.9,
        )
        assert list_pending_decisions(_store(wiki.parent))
        _git(kroot, "add", "-A")
        _git(kroot, "commit", "-m", "queue")
        assert (
            _run(
                "--uids", "n001", "--mode", "tombstone", "--reason", "r", "--apply",
                "--path", str(kroot), "--cache-dir", str(kroot.parent / "cache"),
            )
            == 0
        )
        assert list_pending_decisions(_store(wiki.parent)) == []


class TestCoordinateItemsOnRetire:
    def test_coordinate_item_is_withdrawn_when_every_pair_is_retired(
        self, tmp_path: Path, open_test_store
    ) -> None:
        seed = tmp_path / "seed" / "wiki"
        with RunLock(tmp_path) as lock:
            _seed_underdetermined_coordinate_item(open_test_store.for_directory(seed).store, lock)
        root = tmp_path.parent / (tmp_path.name + "-kr")
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        for f in seed.glob("*.md"):
            (wiki / f.name).write_text(f.read_text())
        _git(root, "init", "-b", "develop")
        _git(root, "config", "user.email", "t@example.com")
        _git(root, "config", "user.name", "T")
        _git(root, "add", "-A")
        _git(root, "commit", "-m", "seed")
        rc = _run(
            "--uids", "page-a", "--mode", "tombstone", "--reason", "r", "--apply",
            "--path", str(root), "--cache-dir", str(root.parent / "cache"),
        )
        assert rc == 0
        # Archived unanswered (athenaeum#4154), not answered in place.
        assert parse_pending_questions(wiki / "_pending_questions.md") == []
        archive = (wiki / "_pending_questions_archive.md").read_text(encoding="utf-8")
        assert "**Retired**: withdrawn: every pair names a retired page" in archive


class TestCoordinateDismiss:
    def test_dismiss_closes_the_item_without_writing_a_coordinate(self, tmp_path: Path) -> None:
        with RunLock(tmp_path) as lock:
            path_a, path_b, _ia, _ib, _pair, pq = _seed_underdetermined_coordinate_item(
                _store(tmp_path), lock
            )
            before_a, before_b = path_a.read_bytes(), path_b.read_bytes()
            written = write_decision_answer(
                _store(tmp_path),
                decision_id=pq.id,
                decision_type="coordinate",
                verdict="dismiss",
                note="both pages are out of scope",
                answerer={"id": "op", "kind": "human"},
                evidence={"strength": "unverified", "ref": "operator ruling"},
            )
            assert "op" in written.read_text()
            report = apply_decision_answers(_store(tmp_path), lock=lock)
        assert [o.applied for o in report.outcomes] == [True]
        assert path_a.read_bytes() == before_a and path_b.read_bytes() == before_b
        item = next(q for q in parse_pending_questions(tmp_path / "wiki" / "_pending_questions.md"))
        assert item.answered
        assert "dismissed (out of scope)" in "\n".join(item.answer_lines)

    def test_dismiss_of_an_unknown_item_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "wiki").mkdir()
        (tmp_path / "wiki" / "_pending_questions.md").write_text("")
        with pytest.raises(CoordinateAnswerRefused):
            write_decision_answer(
                _store(tmp_path),
                decision_id="nope",
                decision_type="coordinate",
                verdict="dismiss",
            )

    def test_json_payload_still_validated(self, tmp_path: Path) -> None:
        with RunLock(tmp_path) as lock:
            *_rest, pq = _seed_underdetermined_coordinate_item(_store(tmp_path), lock)
        with pytest.raises(CoordinateAnswerRefused):
            write_decision_answer(
                _store(tmp_path),
                decision_id=pq.id,
                decision_type="coordinate",
                verdict=json.dumps({"answers": []}),
            )


class TestCoordinateDismissCli:
    def test_cli_dismiss_records_answerer_and_closes_the_item(self, tmp_path: Path) -> None:
        from tests.test_decisions_answer_coordinate_cli import _run as run_cli
        from tests.test_decisions_answer_coordinate_cli import _seed_coordinate_item

        (tmp_path / "wiki").mkdir()
        (tmp_path / "raw").mkdir()
        decision_id = _seed_coordinate_item(tmp_path / "wiki")
        rc, _out, err = run_cli(
            [
                "decisions", "answer", "--path", str(tmp_path), "--id", decision_id,
                "--type", "coordinate", "--answerer-id", "op", "--answerer-kind", "human",
                "--answer", json.dumps({"verdict": "dismiss", "note": "out of scope"}),
            ]
        )
        assert rc == 0, err
        written = list((tmp_path / "raw" / "answers").glob("*.md"))
        assert len(written) == 1
        text = written[0].read_text()
        assert "dismiss" in text and "op" in text
        # no page was touched
        assert (tmp_path / "wiki" / "page-a.md").read_text() == "---\nname: Page A\n---\nbody\n"


def _git_root(tmp_path: Path, src: Path) -> Path:
    root = tmp_path.parent / (tmp_path.name + "-kr")
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    for f in src.glob("*.md"):
        (wiki / f.name).write_text(f.read_text())
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "seed")
    return root


class TestReviewFollowUps:
    def test_non_bmp_reason_survives_parse_and_encode(self) -> None:
        text = _page("u1", "N")
        retired = retire_text(text, "out of scope \U0001f600", "t")
        meta, _ = parse_frontmatter(retired)
        assert meta["retired_reason"] == "out of scope \U0001f600"
        meta["retired_reason"].encode("utf-8")  # type: ignore[union-attr]
        assert restore_text(retired) == text

    def test_mixed_coordinate_batch_is_left_pending_and_reported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], open_test_store
    ) -> None:
        from tests.test_coordinate_answer_loop import _seed_two_pair_coordinate_batch

        seed = tmp_path / "seed" / "wiki"
        with RunLock(tmp_path) as lock:
            _seed_two_pair_coordinate_batch(open_test_store.for_directory(seed).store, lock)
        root = _git_root(tmp_path, seed)
        args = ("--path", str(root), "--cache-dir", str(root.parent / "cache"))
        assert _run("--uids", "page-1a", "--mode", "tombstone", "--reason", "r", *args) == 2
        assert "LEFT PENDING" in capsys.readouterr().out
        retire = ("--uids", "page-1a", "--mode", "tombstone", "--reason", "r", "--apply")
        assert _run(*retire, *args) == 0
        pending = parse_pending_questions(root / "wiki" / "_pending_questions.md")
        assert pending and not any(q.answered for q in pending)

    def test_restoring_a_canonical_also_restores_independently_retired_tombstones(
        self, kroot: Path
    ) -> None:
        wiki = kroot / "wiki"
        before = _snapshot(wiki)
        args = ("--path", str(kroot), "--cache-dir", str(kroot.parent / "cache"))
        assert _run("--uids", "t000", "--mode", "tombstone", "--reason", "r", "--apply", *args) == 0
        assert _run("--uids", "c001", "--mode", "tombstone", "--reason", "r", "--apply", *args) == 0
        assert _run("--restore", "--uids", "c001", "--apply", *args) == 0
        assert _snapshot(wiki) == before
