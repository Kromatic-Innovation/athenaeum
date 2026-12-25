# SPDX-License-Identifier: Apache-2.0
"""Fold tombstones keep only the redirect stub; archives keep no draft body (athenaeum#3619).

Covers: a new fold writes the source body to the shared undo area and leaves the stub;
unfold restores it within the window and refuses past it; a failed undo copy refuses the
fold; the three storage-medium kinds; archived merge blocks lose their draft body and keep
the decision; ``fold-migrate`` (dry run, apply guards, restore); and that fold-lint,
recall and the collision scan treat a stub-only tombstone as they treat one with a body.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import fold_bodies, fold_migrate
from athenaeum.config import resolve_cache_dir
from athenaeum.fold_graph_lint import scan_fold_graph
from athenaeum.models import is_tombstone, parse_frontmatter
from athenaeum.name_collisions import scan_name_collisions
from athenaeum.pending_merges import (
    _apply_fold_into_existing,
    _archive_stale_merge_block,
    ingest_resolved_merges,
    parse_pending_merges,
    resolve_merge,
    strip_draft_bodies,
    write_pending_merge,
)
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.unfold import unfold_page
from tests.conftest import init_git_repo
from tests.store_support import queue_store

BODY_A = "THE-BODY-OF-PAGE-A unique prose that only page a holds.\n"
BODY_B = "THE-BODY-OF-PAGE-B unique prose that only page b holds.\n"


@pytest.fixture(autouse=True)
def _owner() -> Any:
    with acting_as(RequestContext.system("cli")):
        yield


def _page(path: Path, name: str, body: str) -> None:
    path.write_text(f"---\nname: {name}\ntype: concept\n---\n{body}", encoding="utf-8")


def _undo_entry(meta: dict[str, Any]) -> Path:
    return resolve_cache_dir(None) / "undo" / f"{meta['fold_body_undo']}.undo"


def _open(root: Path) -> Any:
    """The store over *root*, opened as its own configuration says (athenaeum#3919)."""
    from athenaeum import storage

    return storage.open_facade(storage.load_config(root), root)


def _store(tmp_path: Path, kind: str, *, open_store: bool = True) -> tuple[Any, Path, Path]:
    """A knowledge root of one of the three medium kinds; returns ``(store, root, wiki)``.

    ``open_store=False`` leaves no store open (``store`` is ``None``), for a test that drives a
    CLI entry point and asserts what it opens itself.
    """
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    if kind == "synced":
        (root / "athenaeum.yaml").write_text("storage:\n  history: none\n", encoding="utf-8")
    _page(wiki / "canonical.md", "Canonical", "old canonical\n")
    _page(wiki / "src-a.md", "Src A", BODY_A)
    _page(wiki / "src-b.md", "Src B", BODY_B)
    if kind == "git":
        init_git_repo(root)
    return (_open(root) if open_store else None), root, wiki


def _fold(
    store: Any, root: Path, wiki: Path, *, cache: Path | None = None, queue_with: Any = None
) -> dict[str, Any]:
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Canonical",
        sources=[str(wiki / "src-a.md"), str(wiki / "src-b.md")],
        rationale="same thing",
        draft_merged_body="MERGED\n",
        confidence=0.9,
        write_kind="fold-into-existing",
        store=queue_with or store,
    )
    pm = parse_pending_merges(merges)[0]
    return _apply_fold_into_existing(
        pm,
        target_path=wiki / "canonical.md",
        target_slug="canonical",
        store=store,
        repo_root=root,
        cache_dir=cache,
        search_backend=None,
        embedding_model=None,
    )


# -- AC1: a new fold keeps only the stub; the body is in the undo area ----------------------


@pytest.mark.parametrize("kind", ["git", "synced", "plain"])
def test_new_fold_leaves_only_the_stub_and_the_body_is_in_the_undo_area(
    tmp_path: Path, kind: str
) -> None:
    # The same behaviour on every medium: a git store, a synced folder (history declared
    # none) and a plain directory. Nothing here asks which one it is.
    store, root, wiki = _store(tmp_path, kind)
    result = _fold(store, root, wiki)
    assert result["ok"] is True, result
    for name, body in (("src-a.md", BODY_A), ("src-b.md", BODY_B)):
        meta, tree_body = parse_frontmatter((wiki / name).read_text(encoding="utf-8"))
        assert meta["status"] == "folded"
        assert meta["folded_into"] == "canonical"
        assert meta["embedded"] is False
        assert tree_body == ""
        assert body.strip() not in (wiki / name).read_text(encoding="utf-8")
        assert body.encode() in _undo_entry(meta).read_bytes()
        # No in-tree copy of the body anywhere (the medium's own history aside).
        marker = body.split()[0].encode()
        for other in root.rglob("*"):
            if other.is_file() and ".git" not in other.parts:
                assert marker not in other.read_bytes(), other


def test_unfold_restores_the_body_from_the_undo_area_via_resolve_merge(tmp_path: Path) -> None:
    store, root, wiki = _store(tmp_path, "git")
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Canonical",
        sources=[str(wiki / "src-a.md")],
        rationale="same",
        draft_merged_body="MERGED\n",
        confidence=0.9,
        write_kind="fold-into-existing",
        store=store,
    )
    pm_id = parse_pending_merges(merges)[0].id
    assert resolve_merge(merges, pm_id, "approve", store=store)["ok"]
    meta, body = parse_frontmatter((wiki / "src-a.md").read_text(encoding="utf-8"))
    assert body == "" and is_tombstone(meta)

    result = unfold_page(wiki / "src-a.md", store=store)

    assert result.action == "direct"
    restored_meta, restored_body = parse_frontmatter((wiki / "src-a.md").read_text("utf-8"))
    assert not is_tombstone(restored_meta)
    assert "fold_body_undo" not in restored_meta
    assert restored_body == BODY_A


def test_unfold_past_the_window_refuses_and_never_restores_an_empty_page(tmp_path: Path) -> None:
    store, root, wiki = _store(tmp_path, "git")
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Canonical",
        sources=[str(wiki / "src-a.md")],
        rationale="same",
        draft_merged_body="MERGED\n",
        confidence=0.9,
        write_kind="fold-into-existing",
        store=store,
    )
    pm_id = parse_pending_merges(merges)[0].id
    assert resolve_merge(merges, pm_id, "approve", store=store)["ok"]
    meta, _ = parse_frontmatter((wiki / "src-a.md").read_text(encoding="utf-8"))
    before = (wiki / "src-a.md").read_text(encoding="utf-8")
    _undo_entry(meta).unlink()  # aged out of the window and purged

    with pytest.raises(fold_bodies.FoldBodyAgedOut) as err:
        unfold_page(wiki / "src-a.md", store=store)

    message = str(err.value)
    assert "undo window is 7 day" in message
    assert "storage medium" in message
    assert (wiki / "src-a.md").read_text(encoding="utf-8") == before  # nothing changed


def test_unfold_cli_reports_an_aged_out_body_as_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum._cmd_merges import _cmd_unfold

    store, root, wiki = _store(tmp_path, "git")
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Canonical",
        sources=[str(wiki / "src-a.md")],
        rationale="same",
        draft_merged_body="MERGED\n",
        confidence=0.9,
        write_kind="fold-into-existing",
        store=store,
    )
    pm_id = parse_pending_merges(merges)[0].id
    assert resolve_merge(merges, pm_id, "approve", store=store)["ok"]
    meta, _ = parse_frontmatter((wiki / "src-a.md").read_text(encoding="utf-8"))
    _undo_entry(meta).unlink()
    args = argparse.Namespace(page="src-a", path=root, json=True, apply=True)
    assert _cmd_unfold(args) == 2
    assert "undo window" in json.loads(capsys.readouterr().out)["error"]


def test_a_failed_undo_copy_refuses_the_fold_and_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, root, wiki = _store(tmp_path, "git")
    before = {p.name: p.read_text(encoding="utf-8") for p in wiki.glob("*.md")}

    def broken(*_a: Any, **_k: Any) -> str:
        raise OSError("undo area is read-only")

    monkeypatch.setattr(fold_bodies, "put_undo", broken)
    result = _fold(store, root, wiki)

    assert result["ok"] is False
    assert result["error_code"] == "fold_undo_unwritable"
    after = {p.name: p.read_text(encoding="utf-8") for p in wiki.glob("*.md")}
    assert {k: v for k, v in after.items() if k != "_pending_merges.md"} == {
        k: v for k, v in before.items() if k != "_pending_merges.md"
    }


def test_a_bare_wiki_store_refuses_the_fold_and_touches_nothing(tmp_path: Path) -> None:
    """athenaeum#3919: the undo copies go to the given store's undo area, the store being
    the knowledge root. A store over a bare wiki folder (a wiki path resolved while no
    store owned it) has none, so the fold is refused before anything is written."""
    from athenaeum import storage

    _, root, wiki = _store(tmp_path, "plain", open_store=False)
    bare = storage.resolve_store_arg(wiki, "wiki_root").store
    assert bare.directory("wiki") == bare.directory() == wiki
    before = {p.name: p.read_text(encoding="utf-8") for p in wiki.glob("*.md")}

    # the queue is written through the root's store: a bare wiki store has no queue of it
    result = _fold(bare, root, wiki, queue_with=_open(root))

    assert result["ok"] is False
    assert result["error_code"] == "fold_undo_unwritable"
    assert "bare wiki folder" in result["message"]
    after = {p.name: p.read_text(encoding="utf-8") for p in wiki.glob("*.md")}
    assert {k: v for k, v in after.items() if k != "_pending_merges.md"} == {
        k: v for k, v in before.items() if k != "_pending_merges.md"
    }


# -- AC2: an archived merge block carries no draft body --------------------------------------


def _proposal(store: Any, wiki: Path, body: str = "DRAFT-BODY-PROPOSAL\n") -> tuple[Path, str]:
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Canonical",
        sources=[str(wiki / "src-a.md"), str(wiki / "src-b.md")],
        rationale="same thing",
        draft_merged_body=body,
        confidence=0.9,
        write_kind="fold-into-existing",
        store=store,
    )
    return merges, parse_pending_merges(merges)[0].id


def test_a_rejected_merge_archives_without_its_draft_body(tmp_path: Path) -> None:
    store, root, wiki = _store(tmp_path, "git")
    merges, pm_id = _proposal(store, wiki)
    assert resolve_merge(merges, pm_id, "reject", "not the same", store=store)["ok"]
    assert ingest_resolved_merges(merges, store=store) == 1
    archive = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert "DRAFT-BODY-PROPOSAL" not in archive
    assert "**Draft**:" not in archive
    # The decision record is unchanged.
    for kept in (
        'Merge: "Canonical"',
        "**Rationale**: same thing",
        "**Sources**:",
        "**Confidence**: 0.90",
        "**Decision**: reject",
        "**Note**: not the same",
    ):
        assert kept in archive, kept
    archived = parse_pending_merges(wiki / "_pending_merges_archive.md")[0]
    assert archived.decision == "reject"
    assert archived.note == "not the same"
    assert archived.draft_merged_body == ""


def test_a_stale_merge_block_archives_without_its_draft_body(tmp_path: Path) -> None:
    store, root, wiki = _store(tmp_path, "git")
    merges, _ = _proposal(store, wiki)
    block = parse_pending_merges(merges)[0].raw_block
    _archive_stale_merge_block(
        merges,
        block,
        store=store,
        remaining_blocks=[],
        reason="source tombstoned",
    )
    archive = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert "DRAFT-BODY-PROPOSAL" not in archive
    assert "source tombstoned" in archive


def test_strip_draft_bodies_handles_nested_fences_and_leaves_an_unclosed_fence_whole() -> None:
    nested = (
        '## [2026-01-01] Merge: "x"\n- [x] ok\n**Draft**:\n```markdown\nbody\n````\ninner\n'
        "````\nmore\n```\n**Decision**: approve\n"
    )
    stripped, count = strip_draft_bodies(nested)
    assert count == 1
    assert "body" not in stripped and "inner" not in stripped
    assert stripped.endswith("**Decision**: approve\n")
    broken = (
        '## [2026-01-01] Merge: "x"\n**Draft**:\n```markdown\nnever closed\n**Decision**: approve\n'
    )
    assert strip_draft_bodies(broken) == (broken, 0)


def test_pending_question_archive_blocks_carry_no_draft_field() -> None:
    # Checked against the writer (answers._render_archive_block): the block is the
    # question as asked plus the answer; a question has no `**Draft**:` field.
    import inspect

    from athenaeum import answers

    assert "**Draft**" not in inspect.getsource(answers._render_archive_block)


# -- AC3: the migration -----------------------------------------------------------------------


def _legacy(tmp_path: Path, *, open_store: bool = True) -> tuple[Any, Path, Path]:
    """A store with a legacy with-body tombstone and an archive block with a draft."""
    store, root, wiki = _store(tmp_path, "git", open_store=open_store)
    (wiki / "old-fold.md").write_text(
        "---\nname: Old Fold\ntype: concept\nstatus: folded\nfolded_into: canonical\n"
        "embedded: false\n---\nLEGACY-TOMBSTONE-BODY\n",
        encoding="utf-8",
    )
    merges, _ = _proposal(
        store or queue_store(wiki / "_pending_merges.md"), wiki, "LEGACY-DRAFT-BODY\n"
    )
    block = parse_pending_merges(merges)[0].raw_block
    (wiki / "_pending_merges_archive.md").write_text(
        "# Archived Merges\n\n" + block + "\n\n**Decision**: approve\n**Archived**: 2026-01-01\n",
        encoding="utf-8",
    )
    return store, root, wiki


def test_dry_run_lists_every_change_with_counts_and_writes_nothing(tmp_path: Path) -> None:
    store, root, wiki = _legacy(tmp_path)
    snapshot = {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()}
    plan = fold_migrate.plan_migration(store)
    assert plan.tombstones == ["old-fold.md"]
    assert len(plan.archive_blocks) == 1 and "Canonical" in plan.archive_blocks[0]
    assert plan.fingerprint
    assert {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()} == snapshot
    assert not (resolve_cache_dir(None) / "undo").exists() or not any(
        (resolve_cache_dir(None) / "undo").iterdir()
    )


def test_apply_refuses_without_a_dry_run_fingerprint_and_with_a_stale_one(tmp_path: Path) -> None:
    store, root, wiki = _legacy(tmp_path)
    with pytest.raises(fold_migrate.MigrationRefused, match="dry run"):
        fold_migrate.apply_migration(store, fingerprint=None)
    plan = fold_migrate.plan_migration(store)
    with pytest.raises(fold_migrate.MigrationRefused, match="dry run"):
        fold_migrate.apply_migration(store, fingerprint="0" * 32)
    (wiki / "old-fold.md").write_text(
        (wiki / "old-fold.md").read_text(encoding="utf-8") + "edited since\n", encoding="utf-8"
    )
    with pytest.raises(fold_migrate.MigrationRefused, match="changed since"):
        fold_migrate.apply_migration(store, fingerprint=plan.fingerprint)
    assert "LEGACY-TOMBSTONE-BODY" in (wiki / "old-fold.md").read_text(encoding="utf-8")


def test_apply_refuses_when_the_undo_area_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, root, wiki = _legacy(tmp_path)
    plan = fold_migrate.plan_migration(store)
    snapshot = {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()}

    def broken(*_a: Any, **_k: Any) -> str:
        raise OSError("no space left")

    monkeypatch.setattr(fold_bodies, "put_undo", broken)
    with pytest.raises(fold_migrate.MigrationRefused, match="undo area cannot be written"):
        fold_migrate.apply_migration(store, fingerprint=plan.fingerprint)
    assert {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()} == snapshot


def test_apply_copies_each_body_to_the_undo_area_then_strips_and_restore_reads_it_back(
    tmp_path: Path,
) -> None:
    store, root, wiki = _legacy(tmp_path)
    original_stub = (wiki / "old-fold.md").read_bytes()
    original_archive = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
    plan = fold_migrate.plan_migration(store)

    report = fold_migrate.apply_migration(store, fingerprint=plan.fingerprint)

    assert (report.tombstones_stripped, report.archive_blocks_stripped) == (1, 1)
    meta, body = parse_frontmatter((wiki / "old-fold.md").read_text(encoding="utf-8"))
    assert body == "" and meta["status"] == "folded" and meta["folded_into"] == "canonical"
    assert b"LEGACY-TOMBSTONE-BODY" in _undo_entry(meta).read_bytes()
    archive = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert "LEGACY-DRAFT-BODY" not in archive and "**Draft stripped**: undo " in archive
    assert "**Decision**: approve" in archive
    # Idempotent: nothing left to do.
    assert fold_migrate.plan_migration(store).total == 0

    restored = fold_migrate.restore_migration(store)

    assert (restored.tombstones_restored, restored.archive_blocks_restored) == (1, 1)
    assert (wiki / "old-fold.md").read_bytes() == original_stub
    assert "LEGACY-DRAFT-BODY" in (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert "**Draft stripped**" not in (wiki / "_pending_merges_archive.md").read_text("utf-8")
    assert original_archive.split("**Decision**")[0].strip() in (
        wiki / "_pending_merges_archive.md"
    ).read_text(encoding="utf-8")


def test_restore_past_the_window_reports_what_aged_out(tmp_path: Path) -> None:
    store, root, wiki = _legacy(tmp_path)
    fold_migrate.apply_migration(store, fingerprint=fold_migrate.plan_migration(store).fingerprint)
    for entry in (resolve_cache_dir(None) / "undo").glob("*.undo"):
        entry.unlink()
    report = fold_migrate.restore_migration(store)
    assert report.tombstones_restored == 0
    assert len(report.aged_out) == 2
    assert "LEGACY-TOMBSTONE-BODY" not in (wiki / "old-fold.md").read_text(encoding="utf-8")


def test_migrated_stub_unfolds_through_the_undo_area(tmp_path: Path) -> None:
    store, root, wiki = _legacy(tmp_path)
    fold_migrate.apply_migration(store, fingerprint=fold_migrate.plan_migration(store).fingerprint)
    meta, body = parse_frontmatter((wiki / "old-fold.md").read_text(encoding="utf-8"))
    assert fold_bodies.is_body_stripped(meta, body)
    fold_bodies.restore_page(store, str(meta["fold_body_undo"]), None)
    assert "LEGACY-TOMBSTONE-BODY" in (wiki / "old-fold.md").read_text(encoding="utf-8")


def test_fold_migrate_command_dry_run_then_apply_then_restore(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum._cmd_fold_migrate import EXIT_REFUSED, cmd_fold_migrate

    store, root, wiki = _legacy(tmp_path)

    def run(**kw: Any) -> tuple[int, dict[str, Any]]:
        ns = argparse.Namespace(
            path=root, json=True, apply=False, restore=False, fingerprint=None, dry_run=False
        )
        for k, v in kw.items():
            setattr(ns, k, v)
        code = cmd_fold_migrate(ns)
        return code, json.loads(capsys.readouterr().out)

    code, plan = run(dry_run=True)
    assert code == 0 and plan["tombstone_count"] == 1 and plan["archive_block_count"] == 1
    assert run(apply=True)[0] == EXIT_REFUSED
    code, applied = run(apply=True, fingerprint=plan["fingerprint"])
    assert code == 0 and applied["tombstones_stripped"] == 1
    code, restored = run(restore=True)
    assert code == 0 and restored["tombstones_restored"] == 1


def test_fold_migrate_is_a_registered_top_level_command() -> None:
    from athenaeum import cli

    assert cli._SUBCOMMAND_LOADERS["fold-migrate"] == (
        "athenaeum._cmd_fold_migrate",
        "add_fold_migrate_subparser",
    )
    assert "fold-migrate" in {n for _h, names in cli._COMMAND_GROUPS for n in names}


# -- AC4: fold-lint, recall and the collision scan behave the same on a stub -------------------


def _two_wikis(tmp_path: Path) -> tuple[tuple[Any, Path], tuple[Any, Path]]:
    """The same wiki twice, each with its store: its tombstone with a body, and as a stub."""
    wikis = []
    for label, body in (("with-body", "TOMBSTONE-SECRET-WORD lives here.\n"), ("stub", "")):
        wiki = tmp_path / label / "wiki"
        wiki.mkdir(parents=True)
        _page(wiki / "canonical.md", "Canonical", "the canonical page\n")
        (wiki / "gone.md").write_text(
            "---\nname: Canonical\ntype: concept\nstatus: folded\nfolded_into: canonical\n"
            f"embedded: false\n---\n{body}",
            encoding="utf-8",
        )
        wikis.append((_open(tmp_path / label), wiki))
    return wikis[0], wikis[1]


def test_fold_lint_reports_the_same_for_a_stub_and_a_tombstone_with_a_body(tmp_path: Path) -> None:
    (with_body_store, with_body), (stub_store, stub) = _two_wikis(tmp_path)
    a, b = scan_fold_graph(with_body_store), scan_fold_graph(stub_store)
    assert (a.pages_scanned, a.tombstones, a.ok) == (b.pages_scanned, b.tombstones, b.ok)
    assert a.ok and a.tombstones == 1
    # And a violation is reported identically (the live canonical is missing).
    for wiki in (with_body, stub):
        (wiki / "canonical.md").unlink()
    assert [(v.kind, v.members) for v in scan_fold_graph(with_body_store).violations] == [
        (v.kind, v.members) for v in scan_fold_graph(stub_store).violations
    ]
    assert scan_fold_graph(stub_store).violations


def test_recall_index_excludes_a_stub_exactly_as_it_excludes_a_tombstone_with_a_body(
    tmp_path: Path,
) -> None:
    from athenaeum.search import FTS5Backend, query_fts5_index

    outcomes = []
    for store, wiki in _two_wikis(tmp_path):
        cache = tmp_path / "cache" / wiki.parent.name  # outside every store location
        count = FTS5Backend().build_index(store, cache)
        outcomes.append(
            (
                count,
                query_fts5_index("TOMBSTONE-SECRET-WORD", cache),
                query_fts5_index("gone", cache),
            )
        )
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] == 1 and not outcomes[0][1]


def test_collision_scan_skips_a_stub_exactly_as_it_skips_a_tombstone_with_a_body(
    tmp_path: Path,
) -> None:
    # The tombstone shares its (name, type) with the canonical; neither shape competes.
    (with_body_store, _), (stub_store, _) = _two_wikis(tmp_path)
    assert scan_name_collisions(with_body_store) == scan_name_collisions(stub_store) == []


def test_entity_index_and_embed_predicate_ignore_the_body_of_a_tombstone(tmp_path: Path) -> None:
    from athenaeum.storage import page_is_embedded

    for _store_unused, wiki in _two_wikis(tmp_path):
        meta, _ = parse_frontmatter((wiki / "gone.md").read_text(encoding="utf-8"))
        assert is_tombstone(meta)
        assert page_is_embedded(meta, None, None) is False


def test_restore_keeps_a_frontmatter_repair_made_after_the_migration(tmp_path: Path) -> None:
    """Only the body comes back: a re-pointed ``folded_into`` is not reverted."""
    store, root, wiki = _legacy(tmp_path)
    fold_migrate.apply_migration(store, fingerprint=fold_migrate.plan_migration(store).fingerprint)
    stub = wiki / "old-fold.md"
    stub.write_text(
        stub.read_text(encoding="utf-8").replace("folded_into: canonical", "folded_into: repaired"),
        encoding="utf-8",
    )

    report = fold_migrate.restore_migration(store)

    assert report.tombstones_restored == 1
    meta, body = parse_frontmatter(stub.read_text(encoding="utf-8"))
    assert meta["folded_into"] == "repaired" and meta["status"] == "folded"
    assert "fold_body_undo" not in meta and "fold_body_migrated" not in meta
    assert "LEGACY-TOMBSTONE-BODY" in body


def test_an_interrupted_archive_restore_puts_back_what_the_archive_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure after the snapshot is written never loses blocks archived since."""
    store, root, wiki = _legacy(tmp_path)
    fold_migrate.apply_migration(store, fingerprint=fold_migrate.plan_migration(store).fingerprint)
    archive = wiki / "_pending_merges_archive.md"
    archive.write_text(
        archive.read_text(encoding="utf-8") + "\n\n---\n\nLATER-ARCHIVED-BLOCK\n", encoding="utf-8"
    )
    before = archive.read_bytes()

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("interrupted")

    monkeypatch.setattr(fold_migrate, "_merge_restored_archive", boom)
    with pytest.raises(RuntimeError, match="interrupted"):
        fold_migrate.restore_migration(store)
    assert archive.read_bytes() == before


def test_fold_migrate_apply_and_restore_refuse_while_the_run_lock_is_held(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum._cli_shared import EXIT_LOCK_HELD
    from athenaeum._cmd_fold_migrate import cmd_fold_migrate
    from athenaeum.storage import RunLock

    store, root, wiki = _legacy(tmp_path)
    snapshot = {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()}
    fingerprint = fold_migrate.plan_migration(store).fingerprint
    held = RunLock(root, wait=0)
    held.acquire()
    try:
        for kw in ({"apply": True, "fingerprint": fingerprint}, {"restore": True}):
            ns = argparse.Namespace(
                path=root,
                json=True,
                apply=False,
                restore=False,
                fingerprint=None,
                dry_run=False,
                wait=0,
            )
            for k, v in kw.items():
                setattr(ns, k, v)
            assert cmd_fold_migrate(ns) == EXIT_LOCK_HELD
    finally:
        held.release()
    capsys.readouterr()
    assert {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()} == snapshot


_SURFACE_STUB = "---\nname: {n}\nstatus: folded\nfolded_into: kept.md\n---\nbody of {n}\n"


def test_surface_as_the_wiki_side_stays_that_surface_3918(tmp_path: Path) -> None:
    """A live store's ``excluded/`` surface given as the wiki root is the only thing read
    and written, across a round trip run twice (athenaeum#3918)."""
    from athenaeum import storage

    for d in ("wiki", "raw", "excluded"):
        (tmp_path / d).mkdir()
    surface = tmp_path / "excluded"
    main_page = tmp_path / "wiki" / "main.md"
    main_page.write_text(_SURFACE_STUB.format(n="main"), encoding="utf-8")
    (surface / "surf.md").write_text(_SURFACE_STUB.format(n="surf"), encoding="utf-8")
    before = main_page.read_bytes()
    with storage.acting_as(storage.Caller.system("cli")):
        live = storage.open_facade({"storage": {"history": "none"}}, tmp_path)
        for _ in range(2):
            plan = fold_migrate.plan_migration(live, location="excluded")
            assert plan.tombstones == ["surf.md"]
            report = fold_migrate.apply_migration(
                live, fingerprint=plan.fingerprint, location="excluded"
            )
            assert report.tombstones_stripped == 1
            assert main_page.read_bytes() == before
            assert "body of surf" not in (surface / "surf.md").read_text(encoding="utf-8")
            restored = fold_migrate.restore_migration(live, location="excluded")
            assert restored.tombstones_restored == 1
            assert "body of surf" in (surface / "surf.md").read_text(encoding="utf-8")
            assert main_page.read_bytes() == before
