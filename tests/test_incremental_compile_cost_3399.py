# SPDX-License-Identifier: Apache-2.0
"""An incremental compile does work proportional to what changed (athenaeum#3399).

Three properties, each asserted by counting calls on an injected stub rather than
by timing:

* the wiki-dedupe pass embeds a page once, then serves it from the machine-local
  cache until its text (or the embedder, or the chunking) changes;
* the cache never holds fallback vectors and evicts pages that are gone;
* every librarian phase reports wall and CPU seconds, and the ingest summary
  line carries them.
"""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import athenaeum.librarian as lib
from athenaeum import wiki_dedupe
from athenaeum.clusters import EMBEDDER_CHROMADB_DEFAULT, EMBEDDER_FALLBACK_HASHING
from athenaeum.wiki_dedupe import (
    WIKI_EMBED_CACHE_NAME,
    _page_embed_key,
    _resolve_wiki_embeddings,
    discover_wiki_dedupe_candidates,
)

N_PAGES = 5000


class CountingProvider:
    """Deterministic stub embedder that records every text it is handed."""

    def __init__(self) -> None:
        self.calls = 0
        self.texts: list[str] = []

    def __call__(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        self.texts.extend(texts)
        out = []
        for text in texts:
            digest = hashlib.sha256(text.encode()).digest()
            out.append([b / 255.0 + 0.01 for b in digest[:8]])
        return out


def _write_page(wiki: Path, i: int, body: str | None = None) -> Path:
    path = wiki / f"page-{i:05d}.md"
    text = body if body is not None else f"Distinct body number {i} about subject {i}."
    path.write_text(
        f"---\nname: Page {i}\ndescription: d{i}\ntype: concept\n---\n\n{text}\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture(scope="module")
def big_wiki(tmp_path_factory: pytest.TempPathFactory) -> Path:
    wiki = tmp_path_factory.mktemp("big") / "wiki"
    wiki.mkdir()
    for i in range(N_PAGES):
        _write_page(wiki, i)
    return wiki


def _embed(files, provider, cache_dir, **kw):
    return _resolve_wiki_embeddings(
        files, embedding_provider=provider, cache_dir=cache_dir, embedder_id="stub-v1", **kw
    )


class TestWikiEmbeddingCache:
    def test_uncached_pass_embeds_every_page_every_run(
        self, big_wiki: Path, content_reader
    ) -> None:
        """Lead 1 (verified): with no cache, two runs each embed all pages."""
        files = discover_wiki_dedupe_candidates(big_wiki, reader=content_reader)
        assert len(files) == N_PAGES
        provider = CountingProvider()
        _resolve_wiki_embeddings(files, embedding_provider=provider)
        _resolve_wiki_embeddings(files, embedding_provider=provider)
        assert len(provider.texts) == 2 * N_PAGES

    def test_second_run_embeds_nothing_and_five_changes_embed_five(
        self, big_wiki: Path, tmp_path: Path, content_reader
    ) -> None:
        cache = tmp_path / "cache"
        files = discover_wiki_dedupe_candidates(big_wiki, reader=content_reader)
        provider = CountingProvider()

        first, first_sources = _embed(files, provider, cache)
        assert len(provider.texts) == N_PAGES
        assert (cache / WIKI_EMBED_CACHE_NAME).is_file()

        provider.texts.clear()
        provider.calls = 0
        second, second_sources = _embed(files, provider, cache)
        assert provider.texts == [] and provider.calls == 0
        assert second == first  # bit-identical, so identical clusters
        assert set(second_sources.values()) == {EMBEDDER_CHROMADB_DEFAULT}
        assert second_sources == first_sources

        # Five pages change; every other page must stay out of the provider.
        changed = [3, 77, 1234, 2500, 4999]
        for i in changed:
            _write_page(big_wiki, i, body=f"Rewritten body {i} with new content.")
        try:
            files = discover_wiki_dedupe_candidates(big_wiki, reader=content_reader)
            third, _ = _embed(files, provider, cache)
        finally:
            for i in changed:
                _write_page(big_wiki, i)
        assert sorted(provider.texts) == sorted(
            f"Rewritten body {i} with new content." for i in changed
        )
        untouched = next(p for p in third if p.endswith("page-00000.md"))
        assert third[untouched] == first[untouched]

    def test_embedder_identity_and_chunking_are_part_of_the_key(self) -> None:
        base = _page_embed_key("text", "emb-a", 900)
        assert base == _page_embed_key("text", "emb-a", 900)
        assert base != _page_embed_key("text", "emb-b", 900)
        assert base != _page_embed_key("text", "emb-a", 450)
        assert base != _page_embed_key("text!", "emb-a", 900)

    def test_embedder_change_re_embeds(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(5):
            _write_page(wiki, i)
        files = discover_wiki_dedupe_candidates(wiki, reader=content_reader)
        provider = CountingProvider()
        cache = tmp_path / "cache"
        _resolve_wiki_embeddings(
            files, embedding_provider=provider, cache_dir=cache, embedder_id="m1"
        )
        provider.texts.clear()
        _resolve_wiki_embeddings(
            files, embedding_provider=provider, cache_dir=cache, embedder_id="m2"
        )
        assert len(provider.texts) == 5

    def test_pages_that_no_longer_exist_are_evicted(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(6):
            _write_page(wiki, i)
        cache = tmp_path / "cache"
        provider = CountingProvider()
        _embed(discover_wiki_dedupe_candidates(wiki, reader=content_reader), provider, cache)
        (wiki / "page-00002.md").unlink()
        (wiki / "page-00004.md").unlink()
        _embed(discover_wiki_dedupe_candidates(wiki, reader=content_reader), provider, cache)
        with sqlite3.connect(cache / WIKI_EMBED_CACHE_NAME) as conn:
            paths = sorted(Path(r[0]).name for r in conn.execute("SELECT path FROM page_vec_v2"))
        assert paths == ["page-00000.md", "page-00001.md", "page-00003.md", "page-00005.md"]

    def test_fallback_vectors_are_never_cached(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(4):
            _write_page(wiki, i)
        files = discover_wiki_dedupe_candidates(wiki, reader=content_reader)
        cache = tmp_path / "cache"

        def down(_texts: list[str]) -> None:
            return None

        vectors, sources = _embed(files, down, cache)
        assert set(sources.values()) == {EMBEDDER_FALLBACK_HASHING}
        assert len(vectors) == 4
        with sqlite3.connect(cache / WIKI_EMBED_CACHE_NAME) as conn:
            assert conn.execute("SELECT COUNT(*) FROM page_vec_v2").fetchone()[0] == 0

        # A later run with a working embedder is not served hashing vectors.
        provider = CountingProvider()
        _, sources = _embed(files, provider, cache)
        assert set(sources.values()) == {EMBEDDER_CHROMADB_DEFAULT}
        assert len(provider.texts) == 4

    def test_no_cache_dir_means_no_cache_file(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_page(wiki, 0)
        _resolve_wiki_embeddings(
            discover_wiki_dedupe_candidates(wiki, reader=content_reader),
            embedding_provider=CountingProvider(),
        )
        assert not list(tmp_path.rglob(WIKI_EMBED_CACHE_NAME))

    def test_corrupt_cache_degrades_to_embedding_everything(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(3):
            _write_page(wiki, i)
        cache = tmp_path / "cache"
        cache.mkdir()
        (cache / WIKI_EMBED_CACHE_NAME).write_bytes(b"not a sqlite database at all")
        provider = CountingProvider()
        vectors, sources = _embed(
            discover_wiki_dedupe_candidates(wiki, reader=content_reader), provider, cache
        )
        assert len(vectors) == 3 and len(provider.texts) == 3
        assert set(sources.values()) == {EMBEDDER_CHROMADB_DEFAULT}

    def test_corrupt_cache_is_moved_aside_and_rebuilt(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(3):
            _write_page(wiki, i)
        cache = tmp_path / "cache"
        cache.mkdir()
        (cache / WIKI_EMBED_CACHE_NAME).write_bytes(b"not a sqlite database at all")
        files = discover_wiki_dedupe_candidates(wiki, reader=content_reader)
        provider = CountingProvider()
        _embed(files, provider, cache)
        assert len(provider.texts) == 3
        assert (cache / (WIKI_EMBED_CACHE_NAME + ".corrupt")).is_file()
        # The fresh file works: the next run embeds nothing.
        provider.texts.clear()
        _embed(files, provider, cache)
        assert provider.texts == []

    def test_two_roots_sharing_a_cache_dir_do_not_evict_each_other(
        self, tmp_path: Path, content_reader
    ) -> None:
        cache = tmp_path / "cache"
        roots = []
        for name in ("a", "b"):
            wiki = tmp_path / name / "wiki"
            wiki.mkdir(parents=True)
            for i in range(4):
                _write_page(wiki, i, body=f"root {name} page {i}")
            roots.append(wiki)
        provider = CountingProvider()
        for wiki in roots:
            _embed(discover_wiki_dedupe_candidates(wiki, reader=content_reader), provider, cache)
        assert len(provider.texts) == 8
        provider.texts.clear()
        # Alternating runs must be served entirely from cache.
        for wiki in (*roots, *roots):
            _embed(discover_wiki_dedupe_candidates(wiki, reader=content_reader), provider, cache)
        assert provider.texts == []
        # Eviction stays inside the current root's scope.
        (roots[0] / "page-00000.md").unlink()
        _embed(discover_wiki_dedupe_candidates(roots[0], reader=content_reader), provider, cache)
        with sqlite3.connect(cache / WIKI_EMBED_CACHE_NAME) as conn:
            counts = dict(conn.execute("SELECT root, COUNT(*) FROM page_vec_v2 GROUP BY root"))
        assert sorted(counts.values()) == [3, 4]

    def test_dry_run_does_not_create_the_cache(self, tmp_path: Path) -> None:
        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        for i in range(3):
            _write_page(wiki, i)
        cache = tmp_path / "cache"
        provider = CountingProvider()
        cfg = {"librarian": {"comparator_enabled": True}}
        wiki_dedupe.propose_wiki_page_merges(
            root, config=cfg, embedding_provider=provider, dry_run=True, cache_dir=cache
        )
        assert provider.texts, "the pass must have run and embedded"
        assert not cache.exists()
        wiki_dedupe.propose_wiki_page_merges(
            root, config=cfg, embedding_provider=provider, dry_run=False, cache_dir=cache
        )
        assert (cache / WIKI_EMBED_CACHE_NAME).is_file()

    def test_chunking_change_re_embeds(self, tmp_path: Path, monkeypatch, content_reader) -> None:
        """A change to the chunking parameter invalidates every entry, end to end
        (the key test above pins the hash; this pins that the resolver uses it)."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(5):
            _write_page(wiki, i)
        files = discover_wiki_dedupe_candidates(wiki, reader=content_reader)
        provider = CountingProvider()
        cache = tmp_path / "cache"
        _embed(files, provider, cache)
        assert len(provider.texts) == 5
        provider.texts.clear()
        _embed(files, provider, cache)
        assert provider.texts == []
        monkeypatch.setattr(wiki_dedupe, "_CHUNK_CHARS", wiki_dedupe._CHUNK_CHARS // 2)
        _embed(files, provider, cache)
        assert len(provider.texts) == 5

    def test_dry_run_leaves_an_existing_cache_untouched(self, tmp_path: Path) -> None:
        """A dry run neither reads, writes nor evicts an already-populated cache,
        even when pages were edited or removed since it was filled."""
        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        for i in range(4):
            _write_page(wiki, i)
        cache = tmp_path / "cache"
        provider = CountingProvider()
        cfg = {"librarian": {"comparator_enabled": True}}
        wiki_dedupe.propose_wiki_page_merges(
            root, config=cfg, embedding_provider=provider, dry_run=False, cache_dir=cache
        )
        db = cache / WIKI_EMBED_CACHE_NAME
        assert db.is_file()
        before = db.read_bytes()

        _write_page(wiki, 0, body="edited after the cache was filled")
        (wiki / "page-00003.md").unlink()
        provider.texts.clear()
        wiki_dedupe.propose_wiki_page_merges(
            root, config=cfg, embedding_provider=provider, dry_run=True, cache_dir=cache
        )
        assert provider.texts, "the dry run must have embedded, not read the cache"
        assert db.read_bytes() == before
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM page_vec_v2").fetchone()[0] == 4

    def test_clusters_identical_with_and_without_cache(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(8):
            _write_page(wiki, i, body=f"shared body {i % 3}")
        provider = CountingProvider()
        plain = wiki_dedupe.find_wiki_page_clusters(
            wiki, threshold=0.9, embedding_provider=provider
        )
        cache = tmp_path / "cache"
        cold = wiki_dedupe.find_wiki_page_clusters(
            wiki, threshold=0.9, embedding_provider=provider, cache_dir=cache
        )
        warm = wiki_dedupe.find_wiki_page_clusters(
            wiki, threshold=0.9, embedding_provider=provider, cache_dir=cache
        )

        def shape(cs):
            return sorted(sorted(c.member_paths) for c in cs)

        assert shape(plain) == shape(cold) == shape(warm)


# ---------------------------------------------------------------------------
# phase durations (real ingest, Tier 0)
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
    (root / "athenaeum.yaml").write_text(
        "search_backend: fts5\nrecall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
        encoding="utf-8",
    )
    (root / "raw" / "auto-memory" / "scope").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


@pytest.fixture(autouse=False)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    import anthropic as anthropic_mod

    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: MagicMock())
    monkeypatch.setattr(lib, "_stamp_unbucketed_auto_memory", lambda *a, **k: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    # The claim-kind stamper would call the (mock) model; it is not under test.
    monkeypatch.setattr(lib, "_stamp_unclassified_claim_kinds", lambda *a, **k: None)
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    return cache


def _ingest(root: Path, cache: Path) -> lib.IngestResult:
    return lib.ingest(
        raw_root=root / "raw",
        wiki_root=root / "wiki",
        knowledge_root=root,
        cache_dir=cache,
    )


def test_ingest_summary_carries_phase_durations(tmp_path: Path, _env: Path) -> None:
    root = _seed(tmp_path)
    (root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").write_text(
        "---\nuid: u1\ntype: person\nname: Ada Quill\ntags: [active]\naccess: internal\n---\n\n"
        "Notes about Ada Quill.\n",
        encoding="utf-8",
    )
    result = _ingest(root, _env)
    durations = result.summary()["phase_durations"]
    assert isinstance(durations, dict)
    for phase in ("entity_tier", "auto_memory", "wiki_dedup"):
        assert phase in durations, sorted(durations)
        assert set(durations[phase]) == {"wall_s", "cpu_s"}
        assert durations[phase]["wall_s"] >= 0 and durations[phase]["cpu_s"] >= 0

    # A no-op ran no compile, so its summary line is unchanged.
    noop = _ingest(root, _env)
    assert noop.noop is True
    assert "phase_durations" not in noop.summary()


def test_timed_phase_records_even_when_the_phase_raises() -> None:
    ctx = MagicMock()
    ctx.phase_durations = {}

    def boom(_ctx: object) -> None:
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        lib._timed_phase(ctx, "boom", boom)
    assert set(ctx.phase_durations["boom"]) == {"wall_s", "cpu_s"}
    assert lib._timed_phase(ctx, "ok", lambda _c: 7) == 7


def test_phase_durations_reach_the_summary_when_the_run_stops_early(
    tmp_path: Path, _env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deadline-stopped run returns before finalize; its timings must survive."""
    root = _seed(tmp_path)
    (root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").write_text(
        "---\nuid: u1\ntype: person\nname: Ada Quill\ntags: [active]\naccess: internal\n---\n\n"
        "Notes about Ada Quill.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(lib, "_run_wiki_dedup_phase", lambda ctx: 75)
    result = _ingest(root, _env)
    assert result.exit_code == 75
    durations = result.summary()["phase_durations"]
    assert "wiki_dedup" in durations and "preconditions" in durations
    assert "entity_tier" not in durations  # never reached


def test_timed_phase_mirrors_into_out_run_stats() -> None:
    ctx = MagicMock()
    ctx.phase_durations = {}
    ctx.out_run_stats = {}
    lib._timed_phase(ctx, "a", lambda _c: None)
    assert set(ctx.out_run_stats["phase_durations"]) == {"a"}
