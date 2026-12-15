# SPDX-License-Identifier: Apache-2.0
"""A store stands where the path did, in the pending-merges, merge and dedupe modules.

Store-reference rename, family F3 (athenaeum#3901, plan athenaeum#3275). Each test calls a
converted function with the ``store`` fixture and with the path it replaced, and asserts
the same result. The legacy keyword (``wiki_root=`` / ``knowledge_root=``) is covered too.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum import clusters, dedupe, entity_rename, merge, recompare, wiki_dedupe
from athenaeum import pending_merges as pm
from athenaeum._cmd_merges import _resolve_page_by_uid, _resolve_wiki_page
from athenaeum.cluster_comparator import run_cluster_comparator
from athenaeum.models import AutoMemoryFile
from athenaeum.storage.runlock import RunLock
from tests.test_cluster_comparator_no_batching import _fake_client


def _am(scope_dir: Path, filename: str, body: str, content_reader: Any) -> AutoMemoryFile:
    path = _write(scope_dir / filename, f"---\nname: {filename}\ntype: feedback\n---\n{body}\n")
    return AutoMemoryFile(
        path=path,
        origin_scope="scope-x",
        memory_type="feedback",
        name=filename,
        reader=content_reader,
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _person(wiki: Path, uid: str, name: str, apollo: str = "") -> Path:
    extra = f"apollo_id: {apollo}\n" if apollo else ""
    return _write(
        wiki / f"{uid}-{name.lower().replace(' ', '-')}.md",
        f"---\nuid: {uid}\ntype: person\nname: {name}\n{extra}---\nBody of {name}.\n",
    )


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    path = tmp_path / "wiki"
    path.mkdir()
    return path


def test_cmd_merges_page_lookups(store: Any, wiki: Path) -> None:
    page = _person(wiki, "aaaa1111", "Alice Smith")
    assert _resolve_wiki_page(store, "aaaa1111-alice-smith") == page
    assert _resolve_wiki_page(store, "aaaa1111-alice-smith") == _resolve_wiki_page(
        wiki, "aaaa1111-alice-smith"
    )
    assert _resolve_page_by_uid(store, "aaaa1111") == _resolve_page_by_uid(wiki, "aaaa1111")
    assert _resolve_page_by_uid(store, "aaaa1111") == [page]


def test_cluster_resolvers(store: Any, tmp_path: Path) -> None:
    for fn in (
        clusters.resolve_cluster_output_path,
        clusters.resolve_cluster_threshold,
        clusters.resolve_rotation_retention,
    ):
        assert fn(store) == fn(tmp_path) == fn(knowledge_root=tmp_path)


def test_dedupe_find_and_merge_dry_run(store: Any, wiki: Path) -> None:
    _person(wiki, "aaaa1111", "Alice Smith", apollo="apo-1")
    _person(wiki, "aaaa2222", "Alice S.", apollo="apo-1")
    by_store = dedupe.find_duplicate_persons(store)
    by_path = dedupe.find_duplicate_persons(wiki)
    by_keyword = dedupe.find_duplicate_persons(wiki_root=wiki)
    assert by_store == by_path == by_keyword
    assert len(by_store) == 1
    assert dedupe._load_persons(store, None) == dedupe._load_persons(wiki, None)
    report_store = dedupe.merge_duplicate_persons(by_store, False, store)
    report_path = dedupe.merge_duplicate_persons(by_path, False, wiki)
    assert report_store.merged == report_path.merged == 1
    pair = by_store[0]
    # Nothing was written by a dry run.
    assert Path(pair.absorbed_path).exists()


def test_dedupe_merge_applies_through_a_store(store: Any, wiki: Path) -> None:
    canonical = _person(wiki, "aaaa1111", "Alice Smith", apollo="apo-1")
    absorbed = _person(wiki, "aaaa2222", "Alice S.", apollo="apo-1")
    [pair] = dedupe.find_duplicate_persons(store)
    report = dedupe.merge_duplicate_persons([pair], True, store)
    assert report.merged == 1
    # The canonical survives and carries the absorbed page's name; the absorbed page is
    # no longer a live person page (it is removed or left as a tombstone).
    assert canonical.exists()
    assert "Alice S." in canonical.read_text(encoding="utf-8")
    if absorbed.exists():
        assert "folded" in absorbed.read_text(encoding="utf-8")


def test_dedupe_merge_in_a_subdirectory_sweeps_references(store: Any, wiki: Path) -> None:
    """A canonical on a subdirectory of the wiki still gets its reference sweep."""
    sub = wiki / "people"
    canonical = _person(sub, "aaaa1111", "Alice Smith", apollo="apo-1")
    absorbed = _person(sub, "aaaa2222", "Alice S.", apollo="apo-1")
    linker = _write(
        sub / "linker.md", "---\nname: Linker\ntype: concept\n---\nsee [[aaaa2222-alice-s]]\n"
    )
    pair = dedupe.DuplicatePair(
        canonical_uid="aaaa1111",
        absorbed_uid="aaaa2222",
        match_signal="apollo_id",
        canonical_path=str(canonical),
        absorbed_path=str(absorbed),
    )
    report = dedupe.merge_duplicate_persons([pair], True, store)
    assert report.merged == 1
    assert report.references_rewritten == 1
    assert "aaaa1111" in linker.read_text(encoding="utf-8")
    assert canonical.exists()


def test_entity_rename_through_a_store(store: Any, wiki: Path) -> None:
    _person(wiki, "aaaa1111", "Alice Smith")
    assert entity_rename.resolve_rename_target(store, "aaaa1111") == (
        entity_rename.resolve_rename_target(wiki, "aaaa1111")
    )
    assert entity_rename.default_rename_provenance_path(store) == (
        entity_rename.default_rename_provenance_path(wiki)
    )
    assert entity_rename.default_rename_provenance_path(wiki_root=wiki) == (
        entity_rename.default_rename_provenance_path(store)
    )
    preview = entity_rename.build_rename_preview(store, "aaaa1111", "Alice Jones")
    assert preview == entity_rename.build_rename_preview(wiki, "aaaa1111", "Alice Jones")
    assert entity_rename.read_rename_provenance(store) == []
    result = entity_rename.apply_rename(store, preview, by="tester", reason="test")
    assert result.new_name == "Alice Jones"
    records = entity_rename.read_rename_provenance(store)
    assert records == entity_rename.read_rename_provenance(wiki)
    assert records and records[-1]["uid"] == "aaaa1111"
    before = len(entity_rename.read_rename_provenance(store))
    assert entity_rename.record_rename_provenance(
        store, uid="aaaa1111", old_name="a", new_name="b", by="tester"
    )
    assert len(entity_rename.read_rename_provenance(store)) == before + 1


def test_pending_merges_lookups(store: Any, wiki: Path) -> None:
    target = _write(wiki / "canonical.md", "---\nname: Canonical\ntype: concept\n---\nx\n")
    src = _write(wiki / "src.md", "---\nname: Src\ntype: concept\n---\ny\n")
    assert pm.resolve_source_path("src.md", store=store) == pm.resolve_source_path(
        "src.md", wiki_root=wiki
    )
    assert pm.source_content_digest(["src.md"], store=store) == pm.source_content_digest(
        ["src.md"], wiki_root=wiki
    )
    assert pm.find_fold_target_collisions(
        "Canonical", store, canonical_path=target, other_paths=[src]
    ) == pm.find_fold_target_collisions("Canonical", wiki, canonical_path=target, other_paths=[src])
    trailer = pm._archive_trailer(
        ["src.md"], store=store, disposition="Retired", ts="2026-01-01", detail="d"
    )
    assert trailer == pm._archive_trailer(
        ["src.md"], wiki_root=wiki, disposition="Retired", ts="2026-01-01", detail="d"
    )
    assert pm._find_git_repo(store) == pm._find_git_repo(wiki)
    assert pm._list_files(wiki, recursive=False) == sorted([target, src])


def test_pending_merges_rewrite_and_resolve(store: Any, wiki: Path) -> None:
    _write(wiki / "linker.md", "---\nname: Linker\ntype: concept\n---\nsee [[old-slug]]\n")
    _write(wiki / "canon.md", "---\nname: Canon\ntype: concept\n---\nz\n")
    assert pm._rewrite_inbound_wikilinks(store, ["old-slug"], "canon") == 1
    assert "[[canon]]" in (wiki / "linker.md").read_text(encoding="utf-8")
    merges = wiki / "_pending_merges.md"
    a = _write(wiki / "a.md", "---\nname: A\ntype: concept\n---\na\n")
    b = _write(wiki / "b.md", "---\nname: B\ntype: concept\n---\nb\n")
    pm.write_pending_merge(
        merges,
        merge_target_name="ab",
        sources=[str(a), str(b)],
        rationale="r",
        draft_merged_body="ab body",
        confidence=0.9,
    )
    merge_id = pm.parse_pending_merges(merges)[0].id
    listed = pm.list_pending_merges(merges, knowledge_root=store)
    assert listed == pm.list_pending_merges(merges, store=store)
    assert listed == pm.list_pending_merges(merges, knowledge_root=wiki.parent)
    result = pm.resolve_merge(merges, merge_id, "reject", store=store)
    assert result["ok"] is True, result


def test_recompare_through_a_store(store: Any, wiki: Path) -> None:
    _write(wiki / "a.md", "---\nname: A\ntype: concept\n---\na\n")
    assert recompare.resolve_source_path("a.md", store) == recompare.resolve_source_path(
        "a.md", wiki
    )
    by_store = recompare.recompare_pending_merges(store)
    by_path = recompare.recompare_pending_merges(wiki)
    by_keyword = recompare.recompare_pending_merges(wiki_root=wiki)
    assert by_store == by_path == by_keyword


def test_wiki_dedupe_through_a_store(store: Any, wiki: Path) -> None:
    body = "A distinct paragraph about the venture and its customers.\n" * 3
    _write(wiki / "venture-a.md", f"---\nname: Venture A\ntype: concept\n---\n{body}")
    _write(wiki / "venture-b.md", f"---\nname: Venture B\ntype: concept\n---\n{body}")
    reader = store.content_reader()
    by_store = wiki_dedupe.discover_wiki_dedupe_candidates(wiki, reader=reader)
    assert len(by_store) == 2

    def embed(texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    clusters_store = wiki_dedupe.find_wiki_page_clusters(
        store, threshold=0.9, embedding_provider=embed  # type: ignore[arg-type]
    )
    clusters_path = wiki_dedupe.find_wiki_page_clusters(
        wiki, threshold=0.9, embedding_provider=embed  # type: ignore[arg-type]
    )
    assert [c.member_paths for c in clusters_store] == [c.member_paths for c in clusters_path]
    assert [sorted(Path(p).name for p in c.member_paths) for c in clusters_store] == [
        ["venture-a.md", "venture-b.md"]
    ]
    assert wiki_dedupe._split_rejected_pairs([], by_store, store, config=None) == []
    assert wiki_dedupe.propose_wiki_page_merges(store, dry_run=True) == (
        wiki_dedupe.propose_wiki_page_merges(wiki.parent, dry_run=True)
    )


def test_find_wiki_page_clusters_passes_the_callers_config_to_the_reader(
    store: Any, wiki: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The content reader is built with the caller's *config*, as it was before the rename."""
    seen: list[Any] = []
    real = wiki_dedupe.content_reader_for

    def spy(root: Any, config: Any = None) -> Any:
        seen.append(config)
        return real(root, config)

    monkeypatch.setattr(wiki_dedupe, "content_reader_for", spy)
    config = {"librarian": {"wiki_dedupe_min_body_chars": 1}}
    wiki_dedupe.find_wiki_page_clusters(store, threshold=0.9, config=config)
    assert seen == [config]


def test_cluster_comparator_through_a_store(store: Any, wiki: Path, content_reader: Any) -> None:
    members = [
        _am(wiki, "member-a.md", "claim A", content_reader),
        _am(wiki, "member-b.md", "claim B", content_reader),
    ]
    client = _fake_client()
    with RunLock(wiki.parent) as lock:
        by_store = run_cluster_comparator(
            members, client, config={"librarian": {}}, store=store, lock=lock
        )
        by_path = run_cluster_comparator(
            members, client, config={"librarian": {}}, wiki_root=wiki, lock=lock
        )
    assert by_store.pair_count == by_path.pair_count == 1
    assert len(by_store.outcomes) == 1
    # The pair is settled once; the second call, by keyword, finds it already on the ledger.
    assert {frozenset((a, b)) for a, b, _o in by_store.outcomes} == {
        frozenset({"member-a", "member-b"})
    }
    assert by_path.outcomes == []
    assert client.messages.create.call_count >= 1


def test_merge_through_a_store(store: Any, tmp_path: Path) -> None:
    assert merge._off_corpus_erasure_class_slugs(None, store) == set()
    assert merge._off_corpus_erasure_class_slugs(None, knowledge_root=tmp_path) == set()
    assert merge.merge_clusters_to_wiki(store, auto_memory_files=[], dry_run=True) == (
        merge.merge_clusters_to_wiki(tmp_path, auto_memory_files=[], dry_run=True)
    )


def test_compile_as_of_writes_to_a_scratch_directory_inside_the_store(
    store: Any, tmp_path: Path
) -> None:
    """``--out`` under the knowledge root is allowed (only the live wiki is refused)."""
    scope = "-Users-tester-Code-projectx"
    members_dir = tmp_path / "raw" / "auto-memory" / scope
    for name, extra in (("alpha", ""), ("bravo", "valid_until: 2024-12-31\n")):
        _write(
            members_dir / f"feedback_{name}.md",
            f"---\nname: {name}\ndescription: {name}\ntype: feedback\n{extra}---\n"
            f"{name.title()} guidance.\n",
        )
    _write(tmp_path / "athenaeum.yaml", "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n")
    _write(
        tmp_path / "raw" / "_librarian-clusters.jsonl",
        json.dumps(
            {
                "cluster_id": "projectx-0001",
                "member_paths": [f"{scope}/feedback_alpha.md", f"{scope}/feedback_bravo.md"],
                "centroid_score": 0.9,
            }
        )
        + "\n",
    )
    out_store = tmp_path / "out-store"
    out_path = tmp_path / "out-path"
    by_store = merge.compile_as_of(store, date(2024, 6, 1), out_store)
    by_path = merge.compile_as_of(tmp_path, date(2024, 6, 1), out_path)
    assert len(by_store) == len(by_path) == 1
    names = sorted(p.name for p in out_store.iterdir())
    assert names and names == sorted(p.name for p in out_path.iterdir())
    text = "\n".join(p.read_text(encoding="utf-8") for p in out_store.glob("auto-*.md"))
    assert "Alpha guidance" in text and "Bravo guidance" in text
    with pytest.raises(ValueError, match="live wiki"):
        merge.compile_as_of(store, date(2024, 6, 1), tmp_path / "wiki")


def _scoped_pair() -> tuple[Any, Any]:
    from tests.test_comparator import _page

    return _page("alpha", claimed_scope="org-a"), _page("beta", claimed_scope="org-b")


def test_record_comparison_and_ledger_outcome_through_a_store(
    store: Any, wiki: Path, tmp_path: Path
) -> None:
    from athenaeum.comparator import (
        VERDICT_DISTINCT,
        CompareOutcome,
        ledger_outcome,
        record_comparison,
    )
    from athenaeum.verdicts import lookup_pair, make_pair_key

    page_a, page_b = _scoped_pair()
    key = make_pair_key(page_a.id, page_b.id)
    with RunLock(tmp_path) as lock:
        first = record_comparison(store, page_a, page_b, client=None, lock=lock)
        again = record_comparison(wiki, page_a, page_b, client=None, lock=lock)
        by_keyword = record_comparison(None, page_a, page_b, client=None, lock=lock, wiki_root=wiki)
        ledger_outcome(
            None,
            page_a,
            page_b,
            CompareOutcome(verdict=VERDICT_DISTINCT, comparator_version="t"),
            lock=lock,
            wiki_root=wiki,
        )
    assert first["ok"] is True and first["skipped"] is None
    assert again["skipped"] == by_keyword["skipped"] == "fresh"
    entry = lookup_pair(wiki, key)
    assert entry is not None and entry.verdict == VERDICT_DISTINCT


def test_record_comparison_with_a_store_open_above_the_wiki(store: Any, tmp_path: Path) -> None:
    """A store open at ``<root>``, a wiki at ``<root>/knowledge/wiki`` that no namespace mounts."""
    from athenaeum.comparator import record_comparison
    from athenaeum.verdicts import lookup_pair, make_pair_key

    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    page_a, page_b = _scoped_pair()
    with RunLock(wiki) as lock:
        result = record_comparison(wiki, page_a, page_b, client=None, lock=lock)
    assert result["ok"] is True
    assert lookup_pair(wiki, make_pair_key(page_a.id, page_b.id)) is not None


def test_record_comparison_with_no_store_open(tmp_path: Path) -> None:
    from athenaeum.comparator import record_comparison
    from athenaeum.verdicts import lookup_pair, make_pair_key

    page_a, page_b = _scoped_pair()
    with RunLock(tmp_path) as lock:
        result = record_comparison(tmp_path, page_a, page_b, client=None, lock=lock)
    assert result["ok"] is True
    assert lookup_pair(tmp_path, make_pair_key(page_a.id, page_b.id)) is not None


def test_record_comparison_memoizes_in_a_surface_ledger(store: Any, tmp_path: Path) -> None:
    """A surface root of the open store reads and writes its own ledger, not ``<root>/wiki``'s."""
    from athenaeum.comparator import record_comparison
    from athenaeum.verdicts import lookup_pair, make_pair_key

    surface = tmp_path / "excluded"
    surface.mkdir(exist_ok=True)
    page_a, page_b = _scoped_pair()
    key = make_pair_key(page_a.id, page_b.id)
    with RunLock(surface) as lock:
        first = record_comparison(surface, page_a, page_b, client=None, lock=lock)
        second = record_comparison(surface, page_a, page_b, client=None, lock=lock)
    assert first["skipped"] is None
    assert second["skipped"] == "fresh"
    assert lookup_pair(surface, key) is not None
    assert lookup_pair(tmp_path / "wiki", key) is None
