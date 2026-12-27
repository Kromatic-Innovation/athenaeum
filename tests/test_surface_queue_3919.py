"""athenaeum#3919: queue writers on a declared second surface stay on it.

Each case seeds the same pages in ``wiki/`` and in ``shared/``. A call that drops
``location=`` on the way down reads or writes ``wiki/`` and fails here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.cli import main
from athenaeum.config_core import StorageConfigError
from tests.conftest import init_git_repo

_SETTINGS = (
    "storage:\n  adapters:\n    shared:\n      backing_store: markdown\n"
    "      surface_root: shared\n"
)


def _kb(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "kb"
    wiki, shared = root / "wiki", root / "shared"
    wiki.mkdir(parents=True)
    shared.mkdir()
    (root / "athenaeum.yaml").write_text(_SETTINGS, encoding="utf-8")
    return root, wiki, shared


def _page(
    folder: Path, stem: str, *, name: str, body: str = "Same body.\n", extra: str = ""
) -> Path:
    path = folder / f"{stem}.md"
    path.write_text(
        f"---\nname: {name}\ntype: concept\n{extra}---\n{body}", encoding="utf-8"
    )
    return path


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in sorted(folder.rglob("*.md"))
    }


def test_revalidate_keeps_a_completed_merge_satisfied_on_a_surface(tmp_path: Path) -> None:
    from athenaeum.pending_merges import render_block, revalidate_pending_merges

    root, wiki, shared = _kb(tmp_path)
    _page(shared, "acme-corp", name="Acme Corp")
    sources = [
        _page(
            shared,
            stem,
            name=stem,
            extra="deprecated: true\nstatus: merged\nfolded_into: acme-corp\n",
        )
        for stem in ("acme-a", "acme-b")
    ]
    queue = shared / "_pending_merges.md"
    queue.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="acme-corp",
            sources=[str(p) for p in sources],
            rationale="same company",
            draft_merged_body="draft",
            confidence=0.99,
            created_at="2026-06-20",
        )
        + "\n",
        encoding="utf-8",
    )
    init_git_repo(root)
    before = _snapshot(wiki)

    result = revalidate_pending_merges(
        queue, store=storage.facade_for(root), location="shared", apply=True
    )

    assert [s.folded_into for s in result.satisfied] == ["acme-corp"]
    assert result.retired == []
    assert _snapshot(wiki) == before


def test_auto_apply_folds_on_its_surface_only(tmp_path: Path) -> None:
    from athenaeum.auto_apply import AUTO_FOLD_EXECUTED_ACTION, enact_verdict_effect
    from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome, page_from_path
    from athenaeum.storage import RunLock
    from athenaeum.verdicts import append_verdict, build_verdict_entry
    from tests.test_auto_apply import _AUTO_APPLY_CONFIG, _basis

    root, wiki, shared = _kb(tmp_path)
    for folder in (wiki, shared):
        _page(folder, "alpha", name="Alpha")
        _page(folder, "beta", name="Beta")
    init_git_repo(root)
    store = storage.facade_for(root)
    entry = build_verdict_entry(
        "alpha", "beta", "duplicate", basis=_basis(), decided_by="comparator"
    )
    with RunLock(wiki) as lock:
        append_verdict(store, entry, lock=lock, location="shared")
    a, b = shared / "alpha.md", shared / "beta.md"
    before = _snapshot(wiki)

    effect = enact_verdict_effect(
        page_from_path(a),
        page_from_path(b),
        CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={}),
        store=store,
        location="shared",
        path_a=a,
        path_b=b,
        config=_AUTO_APPLY_CONFIG,
    )

    assert effect.action == AUTO_FOLD_EXECUTED_ACTION, effect.details
    assert _snapshot(wiki) == before


def test_name_collisions_fold_on_their_surface_only(tmp_path: Path) -> None:
    from athenaeum.name_collisions import resolve_name_collisions

    root, wiki, shared = _kb(tmp_path)
    for folder in (wiki, shared):
        _page(folder, "11111111-acme", name="Acme", extra="uid: '11111111'\n")
        _page(folder, "22222222-acme", name="Acme", extra="uid: '22222222'\n")
    init_git_repo(root)
    before, before_shared = _snapshot(wiki), _snapshot(shared)

    counts = resolve_name_collisions(
        storage.facade_for(root), auto_merge=True, dry_run=False, location="shared"
    )

    assert _snapshot(shared) != before_shared, counts
    assert _snapshot(wiki) == before


def test_name_structure_queues_on_its_surface_only(tmp_path: Path) -> None:
    from athenaeum.name_structure import propose_qualified_name_merges

    root, wiki, shared = _kb(tmp_path)
    for folder in (wiki, shared):
        _page(folder, "parent01-acme", name="Acme", body="x" * 100, extra="uid: parent01\n")
        _page(
            folder,
            "child001-acme-pricing",
            name="Acme (Pricing)",
            body="y" * 100,
            extra="uid: child001\n",
        )
    init_git_repo(root)
    before = _snapshot(wiki)

    counts = propose_qualified_name_merges(storage.facade_for(root), location="shared")

    assert (shared / "_pending_merges.md").exists(), counts
    assert _snapshot(wiki) == before


def test_answered_fold_question_folds_on_its_surface_only(tmp_path: Path) -> None:
    from athenaeum._cmd_pending import _resolve_fold_question
    from athenaeum.answers import parse_pending_questions
    from tests.test_fold_question_answers import _fold_block

    root, wiki, shared = _kb(tmp_path)
    for folder in (wiki, shared):
        _page(folder, "canonical-page", name="Canonical Page")
        _page(folder, "other-page", name="Other Page")
    questions = shared / "_pending_questions.md"
    questions.write_text("# Pending Questions\n\n" + _fold_block(), encoding="utf-8")
    init_git_repo(root)
    (question,) = parse_pending_questions(questions)
    before = _snapshot(wiki)

    outcome, detail = _resolve_fold_question(
        question, storage.facade_for(root), config=None, location="shared"
    )

    assert outcome == "folded", detail
    assert _snapshot(wiki) == before


@pytest.mark.usefixtures("cron_host")
@pytest.mark.parametrize(
    "argv",
    [
        ["status"],
        ["storage", "status"],
        ["storage", "lint-pii"],
        ["doctor"],
        ["decisions", "recompare"],
        ["decisions", "revalidate"],
        ["reindex"],
        ["reindex", "--as-of", "2026-01-01"],
    ],
    ids=" ".join,
)
def test_command_reads_the_storage_settings(
    argv: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n    x:\n      backing_store: bogus\n      surface_root: x\n",
        encoding="utf-8",
    )
    try:
        rc = main([*argv, "--path", str(root)])
    except StorageConfigError as exc:  # raised out of main, as for any command
        assert "bogus" in str(exc)
        return
    out = capsys.readouterr()
    assert rc != 0
    assert "bogus" in out.out + out.err
    assert "git init" not in out.out + out.err


@pytest.mark.parametrize(
    "argv",
    [["status"], ["storage", "status"], ["storage", "lint-pii"], ["reindex"]],
    ids=" ".join,
)
def test_a_failing_repository_is_a_message(
    argv: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    (root / ".git").mkdir()

    assert main([*argv, "--path", str(root)]) == 1
    assert "a git operation on the knowledge repository failed" in capsys.readouterr().err


def test_lint_pii_reports_a_refused_raw_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum import _cmd_storage

    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    real = _cmd_storage.scan_corpus_pii

    def refuse_raw(store: object, **kwargs: object) -> object:
        if kwargs.get("namespace") == "raw":
            raise storage.AccessDenied("read", "raw", "read refused")
        return real(store, **kwargs)

    monkeypatch.setattr(_cmd_storage, "scan_corpus_pii", refuse_raw)

    assert main(["storage", "lint-pii", "--path", str(root)]) == 1
    assert "could not read the corpus" in capsys.readouterr().err


@pytest.mark.parametrize(("store_of", "error"), [("none", TypeError), ("other", ValueError)])
def test_write_pending_merge_refuses_a_queue_of_another_store(
    store_of: str, error: type[Exception], tmp_path: Path
) -> None:
    from athenaeum.pending_merges import write_pending_merge

    root, wiki, _shared = _kb(tmp_path / "a")
    other, _, _ = _kb(tmp_path / "b")
    queue = wiki / "_pending_merges.md"

    with pytest.raises(error, match="write_pending_merge|is not in location"):
        write_pending_merge(
            queue,
            merge_target_name="x",
            sources=[str(wiki / "a.md"), str(wiki / "b.md")],
            rationale="r",
            draft_merged_body="d",
            confidence=1.0,
            store=None if store_of == "none" else storage.facade_for(other),
        )

    assert not queue.exists()


def test_backfill_dry_run_says_apply_would_refuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _wiki, _shared = _kb(tmp_path)
    projects = root / "transcripts"
    projects.mkdir()
    (root / "raw" / "auto-memory").mkdir(parents=True)

    main(
        ["repair", "--backfill-sources", "--knowledge-root", str(root),
         "--projects-root", str(projects)]
    )

    assert "--apply would refuse" in capsys.readouterr().err


def test_revalidate_on_a_wiki_that_leaves_the_root_is_a_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, elsewhere = tmp_path / "kb", tmp_path / "elsewhere"
    root.mkdir()
    elsewhere.mkdir()
    (root / "wiki").symlink_to(elsewhere)

    assert main(["decisions", "revalidate", "--path", str(root)]) == 1
    assert "does not belong to the store" in capsys.readouterr().err


def test_pii_readers_read_the_named_surface(tmp_path: Path) -> None:
    from athenaeum.pii import scan_corpus_pii, scan_excluded_by_name

    root, _wiki, shared = _kb(tmp_path)
    _page(shared, "only-here", name="Only Here", body="write to someone@example.com\n")
    (shared / "audit.log.md").write_text("x\n", encoding="utf-8")
    store = storage.facade_for(root)

    found = scan_corpus_pii(store, location="shared")
    skipped = scan_excluded_by_name(store, ["audit.log.md"], location="shared")

    assert [f.path.name for f in found] == ["only-here.md"]
    assert [p.name for p in skipped] == ["audit.log.md"]


def test_write_pending_merge_classifies_against_its_surface(tmp_path: Path) -> None:
    from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

    root, _wiki, shared = _kb(tmp_path)
    for stem in ("acme", "acme-old"):
        _page(shared, stem, name=stem)
    queue = shared / "_pending_merges.md"

    write_pending_merge(
        queue,
        merge_target_name="acme",
        sources=[str(shared / "acme.md"), str(shared / "acme-old.md")],
        rationale="r",
        draft_merged_body="d",
        confidence=1.0,
        store=storage.facade_for(root),
        location="shared",
    )

    (proposal,) = parse_pending_merges(queue)
    assert proposal.write_kind == "fold-into-existing"


def test_propose_fold_on_a_wiki_linked_out_of_the_root_is_one_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, out = tmp_path / "kb", tmp_path / "elsewhere"
    root.mkdir()
    out.mkdir()
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n", encoding="utf-8")
    (root / "wiki").symlink_to(out)
    for uid in ("11111111", "22222222"):
        (out / f"{uid}-acme.md").write_text(
            f"---\nuid: {uid}\ntype: concept\nname: Acme\n---\nSame body.\n", encoding="utf-8"
        )
    argv = ["decisions", "propose-fold", "--into", "11111111-acme"]
    argv += ["--source", "22222222-acme", "--apply", "--path", str(root)]

    assert main(argv) == 2

    assert "does not belong to the store" in capsys.readouterr().err
    assert not (out / "_pending_merges.md").exists()
