# SPDX-License-Identifier: Apache-2.0
"""Pairwise clustering and the ingest count do work proportional to what changed (athenaeum#3399).

* the wiki-dedupe clusterer compares only pairs that involve a changed page, and
  the clusters it forms are identical to a full pass (asserted by counting cosine
  calls, not by timing);
* ``new_or_changed`` does not count raw files no compile consumes;
* an explicit ``--cache-dir`` reaches the wiki-dedup phase.
"""

from __future__ import annotations

import hashlib
import itertools
import subprocess
from pathlib import Path
from typing import Any

import pytest

import athenaeum.clusters as clusters_mod
import athenaeum.librarian as lib
from athenaeum import wiki_dedupe
from athenaeum.clusters import PairReuse, cluster_auto_memory_files
from athenaeum.wiki_dedupe import discover_wiki_dedupe_candidates, find_wiki_page_clusters

N_PAGES = 5000
CHANGED = [3, 77, 1234, 2500, 4999]


class FamilyProvider:
    """Stub embedder: a page "famN vK ..." embeds to a vector fixed by its family N,
    nudged by K, so pages of one family are near-duplicates."""

    def __init__(self, jitter: float = 0.0) -> None:
        self.texts: list[str] = []
        self.jitter = jitter

    def __call__(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        out = []
        for text in texts:
            fam, member = text.split()[:2]
            base = hashlib.sha256(fam.encode()).digest()
            nudge = (int(member[1:]) % 7) * self.jitter
            out.append(
                [b / 255.0 + 0.05 + (nudge if k % 2 else 0.0) for k, b in enumerate(base[:8])]
            )
        return out


def _write(wiki: Path, i: int, body: str) -> None:
    (wiki / f"page-{i:05d}.md").write_text(
        f"---\nname: Page {i}\ndescription: d{i}\ntype: concept\n---\n\n{body}\n",
        encoding="utf-8",
    )


def _default_body(i: int) -> str:
    return f"fam{i % 1000} v{i} filler text for page {i}"


class CosineSpy:
    """Replaces ``clusters.cosine``; counts every call and, when ``record`` is set,
    keeps the vectors of each (left off for the 12.5M-call cold pass)."""

    def __init__(self, real: Any = None) -> None:
        self.calls: list[tuple[tuple[float, ...], tuple[float, ...]]] = []
        self.count = 0
        self.record = True
        self.real = real

    def __call__(self, a: Any, b: Any) -> float:
        self.count += 1
        if self.record:
            self.calls.append((tuple(a), tuple(b)))
        if self.real is not None:
            return float(self.real(a, b))
        return 1.0 if a == b else 0.0


def test_five_changed_pages_on_a_5000_page_store_compare_only_pairs_with_a_changed_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(N_PAGES):
        _write(wiki, i, _default_body(i))
    cache = tmp_path / "cache"
    provider = FamilyProvider()
    spy = CosineSpy()
    monkeypatch.setattr(clusters_mod, "cosine", spy)

    # Stand in for the run that came before: the page vectors cached, and the pair
    # results a full pass would have stored (a clique per family; computing them
    # for real is 12.5M cosine calls, which the small tests below cover instead).
    files = discover_wiki_dedupe_candidates(wiki)
    assert len(files) == N_PAGES
    keys: dict[str, str] = {}
    wiki_dedupe._resolve_wiki_embeddings(
        files, embedding_provider=provider, cache_dir=cache, out_keys=keys
    )
    assert len(provider.texts) == N_PAGES
    families: dict[int, list[str]] = {}
    for i in range(N_PAGES):
        families.setdefault(i % 1000, []).append(str(wiki / f"page-{i:05d}.md"))
    edges = {
        (a, b): 1.0 for members in families.values() for a, b in itertools.combinations(members, 2)
    }
    wiki_dedupe._store_pair_reuse(cache, wiki_dedupe._embed_scope(files), keys, 0.99, edges)

    def run(out: dict[str, list[float]] | None = None) -> list[Any]:
        return find_wiki_page_clusters(
            wiki,
            threshold=0.99,
            embedding_provider=provider,
            cache_dir=cache,
            out_embeddings=out,
        )

    # A run with nothing changed does no embedding and no pair comparison.
    provider.texts.clear()
    warm = run()
    assert provider.texts == [] and spy.count == 0
    assert len(warm) == 1000 and all(len(c.member_paths) == 5 for c in warm)

    # Five pages gain new text (each a brand-new family): only they are embedded,
    # and every comparison has one of them on one side.
    for i in CHANGED:
        _write(wiki, i, f"new{i} v{i} rewritten")
    provider.texts.clear()
    vectors: dict[str, list[float]] = {}
    after = run(vectors)
    touched = {tuple(vectors[str(wiki / f"page-{i:05d}.md")]) for i in CHANGED}
    assert sorted(provider.texts) == sorted(f"new{i} v{i} rewritten" for i in CHANGED)
    assert spy.calls, "changed pages must still be compared"
    assert all(a in touched or b in touched for a, b in spy.calls)
    assert len(spy.calls) <= len(CHANGED) * N_PAGES
    # The five rewritten pages left their families, which shrank by one.
    assert sum(len(c.member_paths) for c in after) == N_PAGES - len(CHANGED)


# ---------------------------------------------------------------------------
# equivalence: incremental == full, as pages change
# ---------------------------------------------------------------------------


def _shape(clusters: list[Any]) -> list[Any]:
    return sorted(
        (c.cluster_id, tuple(c.member_paths), c.centroid_score, c.min_pairwise_score, c.rationale)
        for c in clusters
    )


def test_incremental_clusters_equal_full_clusters_across_edits(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    n = 90
    for i in range(n):
        _write(wiki, i, f"fam{i % 15} v{i} text")
    cache = tmp_path / "cache"
    provider = FamilyProvider(jitter=0.004)

    def both(threshold: float = 0.995) -> tuple[list[Any], list[Any]]:
        inc = find_wiki_page_clusters(
            wiki, threshold=threshold, embedding_provider=provider, cache_dir=cache
        )
        full = find_wiki_page_clusters(wiki, threshold=threshold, embedding_provider=provider)
        return inc, full

    inc, full = both()
    assert any(len(c.member_paths) >= 3 for c in full)
    assert _shape(inc) == _shape(full)

    steps = [
        lambda: _write(wiki, 4, "fam9 v4 moved family"),  # leaves one family, joins another
        lambda: _write(wiki, 200, "fam2 v200 brand new page"),  # new page
        lambda: (wiki / "page-00010.md").unlink(),  # deleted page
        lambda: _write(wiki, 20, "fam5 v20 edited"),  # edited page, same family
    ]
    for step in steps:
        step()
        inc, full = both()
        assert _shape(inc) == _shape(full)

    # A different threshold invalidates what was stored; the answer is still the full one.
    inc, full = both(threshold=0.9)
    assert _shape(inc) == _shape(full)
    inc, full = both(threshold=0.995)
    assert _shape(inc) == _shape(full)


def test_changed_threshold_discards_stored_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(20):
        _write(wiki, i, f"fam{i % 4} v{i} text")
    cache = tmp_path / "cache"
    provider = FamilyProvider(jitter=0.004)
    find_wiki_page_clusters(wiki, threshold=0.995, embedding_provider=provider, cache_dir=cache)
    from athenaeum import clusters

    real = clusters.cosine
    spy = CosineSpy(real)
    monkeypatch.setattr(clusters, "cosine", spy)
    find_wiki_page_clusters(wiki, threshold=0.5, embedding_provider=provider, cache_dir=cache)
    assert spy.count >= 20 * 19 // 2


def test_fallback_embeddings_are_never_reused(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(6):
        _write(wiki, i, f"fam{i % 2} v{i} text")
    cache = tmp_path / "cache"
    find_wiki_page_clusters(
        wiki, threshold=0.9, embedding_provider=lambda texts: None, cache_dir=cache
    )
    import sqlite3

    conn = sqlite3.connect(cache / wiki_dedupe.WIKI_EMBED_CACHE_NAME)
    try:
        assert conn.execute("SELECT count(*) FROM pair_scan_v1").fetchone()[0] == 0
    finally:
        conn.close()


def test_dry_run_style_call_without_cache_dir_writes_nothing(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(4):
        _write(wiki, i, f"fam0 v{i} text")
    find_wiki_page_clusters(wiki, threshold=0.9, embedding_provider=FamilyProvider())
    assert not (tmp_path / "cache").exists()


def test_pair_reuse_with_all_pages_changed_equals_a_full_pass() -> None:
    from athenaeum.models import AutoMemoryFile

    files = [
        AutoMemoryFile(
            path=Path(f"/w/p{i}.md"),
            origin_scope="wiki",
            memory_type="concept",
            name=f"p{i}",
            description="",
            _content="x",
        )
        for i in range(12)
    ]
    emb = {str(f.path): [1.0, float(i % 3), 0.5] for i, f in enumerate(files)}
    plain = cluster_auto_memory_files(
        files, extra_roots=[Path("/w")], embeddings=emb, threshold=0.9
    )
    reuse = PairReuse()
    again = cluster_auto_memory_files(
        files, extra_roots=[Path("/w")], embeddings=emb, threshold=0.9, pair_reuse=reuse
    )
    assert plain == again
    assert reuse.comparisons == 12 * 11 // 2


# ---------------------------------------------------------------------------
# ingest: new_or_changed counts compile intake only; --cache-dir is honoured
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _seed(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    schema = root / "wiki" / "_schema"
    schema.mkdir(parents=True)
    (schema / "types.md").write_text("# Types\n\n| Type |\n|------|\n| person |\n")
    (schema / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
    (schema / "access-levels.md").write_text("# Access\n\n| Level |\n|-------|\n| internal |\n")
    (root / "raw" / "sessions").mkdir(parents=True)
    (root / "raw" / "sessions" / ".gitkeep").write_text("")
    (root / "raw" / "answers").mkdir(parents=True)
    (root / "raw" / "tool-logs").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(
        "search_backend: fts5\nlibrarian:\n  non_intake_sources:\n    - tool-logs\n",
        encoding="utf-8",
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


@pytest.fixture
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from unittest.mock import MagicMock

    import anthropic as anthropic_mod

    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: MagicMock())
    monkeypatch.setattr(lib, "_stamp_unbucketed_auto_memory", lambda *a, **k: None)
    monkeypatch.setattr(lib, "_stamp_unclassified_claim_kinds", lambda *a, **k: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    return cache


def _ingest(root: Path, cache: Path | None, **kw: Any) -> lib.IngestResult:
    return lib.ingest(
        raw_root=root / "raw",
        wiki_root=root / "wiki",
        knowledge_root=root,
        cache_dir=cache,
        **kw,
    )


def test_answers_and_non_intake_files_do_not_count_as_new_or_changed(
    tmp_path: Path, _env: Path
) -> None:
    root = _seed(tmp_path)
    for i in range(3):
        (root / "raw" / "answers" / f"2026010{i}T000000Z-slug{i}.md").write_text(
            "---\ndecision_id: d\n---\n\nanswer\n", encoding="utf-8"
        )
    (root / "raw" / "tool-logs" / "run.md").write_text("log\n", encoding="utf-8")
    (root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").write_text(
        "---\nuid: u1\ntype: person\nname: Ada Quill\ntags: [active]\naccess: internal\n---\n\n"
        "Notes about Ada Quill.\n",
        encoding="utf-8",
    )

    preview = _ingest(root, _env, dry_run=True)
    assert preview.new_or_changed == 1  # the session note only

    first = _ingest(root, _env)
    assert first.new_or_changed == 1 and first.compiled == 1
    second = _ingest(root, _env)
    assert second.new_or_changed == 0 and second.noop is True

    # A new answers file is still not intake.
    (root / "raw" / "answers" / "20260109T000000Z-late.md").write_text("x\n", encoding="utf-8")
    assert _ingest(root, _env).new_or_changed == 0


def test_explicit_cache_dir_reaches_the_wiki_dedup_phase(
    tmp_path: Path, _env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _seed(tmp_path)
    (root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").write_text(
        "---\nuid: u1\ntype: person\nname: Ada Quill\ntags: [active]\naccess: internal\n---\n\n"
        "Notes about Ada Quill.\n",
        encoding="utf-8",
    )
    seen: list[Path | None] = []

    def fake(*args: Any, **kwargs: Any) -> list[Any]:
        seen.append(kwargs.get("cache_dir"))
        return []

    monkeypatch.setattr(wiki_dedupe, "propose_wiki_page_merges", fake)
    explicit = tmp_path / "explicit-cache"
    _ingest(root, explicit)
    assert seen == [explicit]
