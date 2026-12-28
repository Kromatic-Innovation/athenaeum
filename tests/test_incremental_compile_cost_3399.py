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
import itertools
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import athenaeum.clusters as clusters_mod
import athenaeum.librarian as lib
from athenaeum import wiki_dedupe
from athenaeum.clusters import (
    EMBEDDER_CHROMADB_DEFAULT,
    EMBEDDER_FALLBACK_HASHING,
    PairReuse,
    cluster_auto_memory_files,
)
from athenaeum.decisions import list_pending_decisions
from athenaeum.storage import facade_for
from athenaeum.storage.runlock import RunLock
from athenaeum.wiki_dedupe import (
    WIKI_EMBED_CACHE_NAME,
    _page_embed_key,
    _resolve_wiki_embeddings,
    discover_wiki_dedupe_candidates,
    find_wiki_page_clusters,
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
        self, big_wiki: Path, content_reader, open_test_store
    ) -> None:
        """Lead 1 (verified): with no cache, two runs each embed all pages."""
        files = discover_wiki_dedupe_candidates(
            open_test_store.for_directory(big_wiki).store, reader=content_reader
        )
        assert len(files) == N_PAGES
        provider = CountingProvider()
        _resolve_wiki_embeddings(files, embedding_provider=provider)
        _resolve_wiki_embeddings(files, embedding_provider=provider)
        assert len(provider.texts) == 2 * N_PAGES

    def test_second_run_embeds_nothing_and_five_changes_embed_five(
        self, big_wiki: Path, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        cache = tmp_path / "cache"
        files = discover_wiki_dedupe_candidates(
            open_test_store.for_directory(big_wiki).store, reader=content_reader
        )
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
            files = discover_wiki_dedupe_candidates(
                open_test_store.for_directory(big_wiki).store, reader=content_reader
            )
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

    def test_embedder_change_re_embeds(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(5):
            _write_page(wiki, i)
        files = discover_wiki_dedupe_candidates(
            open_test_store.for_directory(wiki).store, reader=content_reader
        )
        provider = CountingProvider()
        cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store root
        _resolve_wiki_embeddings(
            files, embedding_provider=provider, cache_dir=cache, embedder_id="m1"
        )
        provider.texts.clear()
        _resolve_wiki_embeddings(
            files, embedding_provider=provider, cache_dir=cache, embedder_id="m2"
        )
        assert len(provider.texts) == 5

    def test_pages_that_no_longer_exist_are_evicted(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(6):
            _write_page(wiki, i)
        cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store root
        provider = CountingProvider()
        _embed(
            discover_wiki_dedupe_candidates(
                open_test_store.for_directory(wiki).store, reader=content_reader
            ),
            provider,
            cache,
        )
        (wiki / "page-00002.md").unlink()
        (wiki / "page-00004.md").unlink()
        _embed(
            discover_wiki_dedupe_candidates(
                open_test_store.for_directory(wiki).store, reader=content_reader
            ),
            provider,
            cache,
        )
        with sqlite3.connect(cache / WIKI_EMBED_CACHE_NAME) as conn:
            paths = sorted(Path(r[0]).name for r in conn.execute("SELECT path FROM page_vec_v2"))
        assert paths == ["page-00000.md", "page-00001.md", "page-00003.md", "page-00005.md"]

    def test_fallback_vectors_are_never_cached(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(4):
            _write_page(wiki, i)
        files = discover_wiki_dedupe_candidates(
            open_test_store.for_directory(wiki).store, reader=content_reader
        )
        cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store root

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

    def test_no_cache_dir_means_no_cache_file(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_page(wiki, 0)
        _resolve_wiki_embeddings(
            discover_wiki_dedupe_candidates(
                open_test_store.for_directory(wiki).store, reader=content_reader
            ),
            embedding_provider=CountingProvider(),
        )
        assert not list(tmp_path.rglob(WIKI_EMBED_CACHE_NAME))

    def test_corrupt_cache_degrades_to_embedding_everything(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(3):
            _write_page(wiki, i)
        cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store root
        cache.mkdir()
        (cache / WIKI_EMBED_CACHE_NAME).write_bytes(b"not a sqlite database at all")
        provider = CountingProvider()
        vectors, sources = _embed(
            discover_wiki_dedupe_candidates(
                open_test_store.for_directory(wiki).store, reader=content_reader
            ),
            provider,
            cache,
        )
        assert len(vectors) == 3 and len(provider.texts) == 3
        assert set(sources.values()) == {EMBEDDER_CHROMADB_DEFAULT}

    def test_corrupt_cache_is_moved_aside_and_rebuilt(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(3):
            _write_page(wiki, i)
        cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store root
        cache.mkdir()
        (cache / WIKI_EMBED_CACHE_NAME).write_bytes(b"not a sqlite database at all")
        files = discover_wiki_dedupe_candidates(
            open_test_store.for_directory(wiki).store, reader=content_reader
        )
        provider = CountingProvider()
        _embed(files, provider, cache)
        assert len(provider.texts) == 3
        assert (cache / (WIKI_EMBED_CACHE_NAME + ".corrupt")).is_file()
        # The fresh file works: the next run embeds nothing.
        provider.texts.clear()
        _embed(files, provider, cache)
        assert provider.texts == []

    def test_two_roots_sharing_a_cache_dir_do_not_evict_each_other(
        self, tmp_path: Path, content_reader, open_test_store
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
            _embed(
                discover_wiki_dedupe_candidates(
                    open_test_store.for_directory(wiki).store, reader=content_reader
                ),
                provider,
                cache,
            )
        assert len(provider.texts) == 8
        provider.texts.clear()
        # Alternating runs must be served entirely from cache.
        for wiki in (*roots, *roots):
            _embed(
                discover_wiki_dedupe_candidates(
                    open_test_store.for_directory(wiki).store, reader=content_reader
                ),
                provider,
                cache,
            )
        assert provider.texts == []
        # Eviction stays inside the current root's scope.
        (roots[0] / "page-00000.md").unlink()
        _embed(
            discover_wiki_dedupe_candidates(
                open_test_store.for_directory(roots[0]).store, reader=content_reader
            ),
            provider,
            cache,
        )
        with sqlite3.connect(cache / WIKI_EMBED_CACHE_NAME) as conn:
            counts = dict(conn.execute("SELECT root, COUNT(*) FROM page_vec_v2 GROUP BY root"))
        assert sorted(counts.values()) == [3, 4]

    def test_dry_run_does_not_create_the_cache(self, tmp_path: Path, open_test_store) -> None:
        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        for i in range(3):
            _write_page(wiki, i)
        cache = tmp_path / "cache"
        provider = CountingProvider()
        cfg = {"librarian": {}}
        wiki_dedupe.propose_wiki_page_merges(
            open_test_store(root),
            list_pending=list_pending_decisions,
            config=cfg,
            embedding_provider=provider,
            dry_run=True,
            cache_dir=cache,
        )
        assert provider.texts, "the pass must have run and embedded"
        assert not cache.exists()
        with RunLock(root) as lock:  # a real pass without a lock embeds nothing
            wiki_dedupe.propose_wiki_page_merges(
                open_test_store(root),
                list_pending=list_pending_decisions,
                config=cfg,
                embedding_provider=provider,
                dry_run=False,
                lock=lock,
                cache_dir=cache,
            )
        assert (cache / WIKI_EMBED_CACHE_NAME).is_file()

    def test_chunking_change_re_embeds(
        self, tmp_path: Path, monkeypatch, content_reader, open_test_store
    ) -> None:
        """A change to the chunking parameter invalidates every entry, end to end
        (the key test above pins the hash; this pins that the resolver uses it)."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(5):
            _write_page(wiki, i)
        files = discover_wiki_dedupe_candidates(
            open_test_store.for_directory(wiki).store, reader=content_reader
        )
        provider = CountingProvider()
        cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store root
        _embed(files, provider, cache)
        assert len(provider.texts) == 5
        provider.texts.clear()
        _embed(files, provider, cache)
        assert provider.texts == []
        monkeypatch.setattr(wiki_dedupe, "_CHUNK_CHARS", wiki_dedupe._CHUNK_CHARS // 2)
        _embed(files, provider, cache)
        assert len(provider.texts) == 5

    def test_dry_run_leaves_an_existing_cache_untouched(
        self, tmp_path: Path, open_test_store
    ) -> None:
        """A dry run neither reads, writes nor evicts an already-populated cache,
        even when pages were edited or removed since it was filled."""
        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        for i in range(4):
            _write_page(wiki, i)
        cache = tmp_path / "cache"
        provider = CountingProvider()
        cfg = {"librarian": {}}
        with RunLock(root) as lock:  # a real pass without a lock embeds nothing
            wiki_dedupe.propose_wiki_page_merges(
                open_test_store(root),
                list_pending=list_pending_decisions,
                config=cfg,
                embedding_provider=provider,
                dry_run=False,
                lock=lock,
                cache_dir=cache,
            )
        db = cache / WIKI_EMBED_CACHE_NAME
        assert db.is_file()
        before = db.read_bytes()

        _write_page(wiki, 0, body="edited after the cache was filled")
        (wiki / "page-00003.md").unlink()
        provider.texts.clear()
        wiki_dedupe.propose_wiki_page_merges(
            open_test_store(root),
            list_pending=list_pending_decisions,
            config=cfg,
            embedding_provider=provider,
            dry_run=True,
            cache_dir=cache,
        )
        assert provider.texts, "the dry run must have embedded, not read the cache"
        assert db.read_bytes() == before
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM page_vec_v2").fetchone()[0] == 4

    def test_clusters_identical_with_and_without_cache(
        self, tmp_path: Path, open_test_store
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        for i in range(8):
            _write_page(wiki, i, body=f"shared body {i % 3}")
        provider = CountingProvider()
        plain = wiki_dedupe.find_wiki_page_clusters(
            open_test_store.for_directory(wiki).store, threshold=0.9, embedding_provider=provider
        )
        cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store: athenaeum#3486
        cold = wiki_dedupe.find_wiki_page_clusters(
            open_test_store.for_directory(wiki).store,
            threshold=0.9,
            embedding_provider=provider,
            cache_dir=cache,
        )
        warm = wiki_dedupe.find_wiki_page_clusters(
            open_test_store.for_directory(wiki).store,
            threshold=0.9,
            embedding_provider=provider,
            cache_dir=cache,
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
        facade_for(root),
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
    monkeypatch.setattr(lib, "_run_auto_memory_phase", lambda ctx: 75)
    result = _ingest(root, _env)
    assert result.exit_code == 75
    durations = result.summary()["phase_durations"]
    assert "auto_memory" in durations and "preconditions" in durations
    assert "finalize" not in durations  # never reached


def test_timed_phase_mirrors_into_out_run_stats() -> None:
    ctx = MagicMock()
    ctx.phase_durations = {}
    ctx.out_run_stats = {}
    lib._timed_phase(ctx, "a", lambda _c: None)
    assert set(ctx.out_run_stats["phase_durations"]) == {"a"}


# ---------------------------------------------------------------------------
# pairwise clustering, new_or_changed and --cache-dir (second pass)
# ---------------------------------------------------------------------------

PAIR_N_PAGES = 5000
PAIR_CHANGED = [3, 77, 1234, 2500, 4999]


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


def _pair_write(wiki: Path, i: int, body: str) -> None:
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(PAIR_N_PAGES):
        _pair_write(wiki, i, _default_body(i))
    cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store: athenaeum#3486
    provider = FamilyProvider()
    spy = CosineSpy()
    monkeypatch.setattr(clusters_mod, "cosine", spy)

    # Stand in for the run that came before: the page vectors cached, and the pair
    # results a full pass would have stored (a clique per family; computing them
    # for real is 12.5M cosine calls, which the small tests below cover instead).
    files = discover_wiki_dedupe_candidates(
        open_test_store.for_directory(wiki).store, reader=content_reader
    )
    assert len(files) == PAIR_N_PAGES
    keys: dict[str, str] = {}
    wiki_dedupe._resolve_wiki_embeddings(
        files, embedding_provider=provider, cache_dir=cache, out_keys=keys
    )
    assert len(provider.texts) == PAIR_N_PAGES
    families: dict[int, list[str]] = {}
    for i in range(PAIR_N_PAGES):
        families.setdefault(i % 1000, []).append(str(wiki / f"page-{i:05d}.md"))
    edges = {
        (a, b): 1.0 for members in families.values() for a, b in itertools.combinations(members, 2)
    }
    wiki_dedupe._store_pair_reuse(cache, wiki_dedupe._embed_scope(files), keys, 0.99, edges)

    def run(out: dict[str, list[float]] | None = None) -> list[Any]:
        return find_wiki_page_clusters(
            open_test_store.for_directory(wiki).store,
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
    for i in PAIR_CHANGED:
        _pair_write(wiki, i, f"new{i} v{i} rewritten")
    provider.texts.clear()
    vectors: dict[str, list[float]] = {}
    after = run(vectors)
    touched = {tuple(vectors[str(wiki / f"page-{i:05d}.md")]) for i in PAIR_CHANGED}
    assert sorted(provider.texts) == sorted(f"new{i} v{i} rewritten" for i in PAIR_CHANGED)
    assert spy.calls, "changed pages must still be compared"
    assert all(a in touched or b in touched for a, b in spy.calls)
    assert len(spy.calls) <= len(PAIR_CHANGED) * PAIR_N_PAGES
    # The five rewritten pages left their families, which shrank by one.
    assert sum(len(c.member_paths) for c in after) == PAIR_N_PAGES - len(PAIR_CHANGED)


# ---------------------------------------------------------------------------
# equivalence: incremental == full, as pages change
# ---------------------------------------------------------------------------


def _pair_shape(clusters: list[Any]) -> list[Any]:
    return sorted(
        (c.cluster_id, tuple(c.member_paths), c.centroid_score, c.min_pairwise_score, c.rationale)
        for c in clusters
    )


def test_incremental_clusters_equal_full_clusters_across_edits(
    tmp_path: Path, open_test_store
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    n = 90
    for i in range(n):
        _pair_write(wiki, i, f"fam{i % 15} v{i} text")
    cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store: athenaeum#3486
    provider = FamilyProvider(jitter=0.004)

    def both(threshold: float = 0.995) -> tuple[list[Any], list[Any]]:
        inc = find_wiki_page_clusters(
            open_test_store.for_directory(wiki).store,
            threshold=threshold,
            embedding_provider=provider,
            cache_dir=cache,
        )
        full = find_wiki_page_clusters(
            open_test_store.for_directory(wiki).store,
            threshold=threshold,
            embedding_provider=provider,
        )
        return inc, full

    inc, full = both()
    assert any(len(c.member_paths) >= 3 for c in full)
    assert _pair_shape(inc) == _pair_shape(full)

    steps = [
        lambda: _pair_write(wiki, 4, "fam9 v4 moved family"),  # leaves one family, joins another
        lambda: _pair_write(wiki, 200, "fam2 v200 brand new page"),  # new page
        lambda: (wiki / "page-00010.md").unlink(),  # deleted page
        lambda: _pair_write(wiki, 20, "fam5 v20 edited"),  # edited page, same family
    ]
    for step in steps:
        step()
        inc, full = both()
        assert _pair_shape(inc) == _pair_shape(full)

    # A different threshold invalidates what was stored; the answer is still the full one.
    inc, full = both(threshold=0.9)
    assert _pair_shape(inc) == _pair_shape(full)
    inc, full = both(threshold=0.995)
    assert _pair_shape(inc) == _pair_shape(full)


def test_changed_threshold_discards_stored_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(20):
        _pair_write(wiki, i, f"fam{i % 4} v{i} text")
    cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store: athenaeum#3486
    provider = FamilyProvider(jitter=0.004)
    find_wiki_page_clusters(
        open_test_store.for_directory(wiki).store,
        threshold=0.995,
        embedding_provider=provider,
        cache_dir=cache,
    )
    from athenaeum import clusters

    real = clusters.cosine
    spy = CosineSpy(real)
    monkeypatch.setattr(clusters, "cosine", spy)
    find_wiki_page_clusters(
        open_test_store.for_directory(wiki).store,
        threshold=0.5,
        embedding_provider=provider,
        cache_dir=cache,
    )
    assert spy.count >= 20 * 19 // 2


def test_fallback_embeddings_are_never_reused(tmp_path: Path, open_test_store) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(6):
        _pair_write(wiki, i, f"fam{i % 2} v{i} text")
    cache = tmp_path.with_name(tmp_path.name + "-cache")  # outside the store: athenaeum#3486
    find_wiki_page_clusters(
        open_test_store.for_directory(wiki).store,
        threshold=0.9,
        embedding_provider=lambda texts: None,
        cache_dir=cache,
    )
    import sqlite3

    conn = sqlite3.connect(cache / wiki_dedupe.WIKI_EMBED_CACHE_NAME)
    try:
        assert conn.execute("SELECT count(*) FROM pair_scan_v1").fetchone()[0] == 0
    finally:
        conn.close()


def test_dry_run_style_call_without_cache_dir_writes_nothing(
    tmp_path: Path, open_test_store
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for i in range(4):
        _pair_write(wiki, i, f"fam0 v{i} text")
    find_wiki_page_clusters(
        open_test_store.for_directory(wiki).store,
        threshold=0.9,
        embedding_provider=FamilyProvider(),
    )
    assert not (tmp_path / "cache").exists()


def test_pair_reuse_with_all_pages_changed_equals_a_full_pass(content_reader) -> None:
    from athenaeum.models import AutoMemoryFile

    files = [
        AutoMemoryFile(
            path=Path(f"/w/p{i}.md"),
            origin_scope="wiki",
            memory_type="concept",
            name=f"p{i}",
            description="",
            _content="x",
            reader=content_reader,
        )
        for i in range(12)
    ]
    emb = {str(f.path): [1.0, float(i % 3), 0.5] for i, f in enumerate(files)}
    plain = cluster_auto_memory_files(
        files, indexed_roots=[Path("/w")], embeddings=emb, threshold=0.9
    )
    reuse = PairReuse()
    again = cluster_auto_memory_files(
        files, indexed_roots=[Path("/w")], embeddings=emb, threshold=0.9, pair_reuse=reuse
    )
    assert plain == again
    assert reuse.comparisons == 12 * 11 // 2


# ---------------------------------------------------------------------------
# ingest: new_or_changed counts compile intake only; --cache-dir is honoured
# ---------------------------------------------------------------------------


def _pair_git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _pair_seed(tmp_path: Path) -> Path:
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
    _pair_git(root, "init", "-q", "-b", "main")
    _pair_git(root, "config", "user.email", "t@example.com")
    _pair_git(root, "config", "user.name", "Test")
    _pair_git(root, "add", "-A")
    _pair_git(root, "commit", "-q", "-m", "seed")
    return root


@pytest.fixture
def _pair_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    import anthropic as anthropic_mod

    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: MagicMock())
    monkeypatch.setattr(lib, "_stamp_unbucketed_auto_memory", lambda *a, **k: None)
    monkeypatch.setattr(lib, "_stamp_unclassified_claim_kinds", lambda *a, **k: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    return cache


def _pair_ingest(root: Path, cache: Path | None, **kw: Any) -> lib.IngestResult:
    return lib.ingest(
        facade_for(root),
        cache_dir=cache,
        **kw,
    )


def test_answers_and_non_intake_files_do_not_count_as_new_or_changed(
    tmp_path: Path, _pair_env: Path
) -> None:
    root = _pair_seed(tmp_path)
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

    preview = _pair_ingest(root, _pair_env, dry_run=True)
    assert preview.new_or_changed == 1  # the session note only

    first = _pair_ingest(root, _pair_env)
    assert first.new_or_changed == 1 and first.compiled == 1
    second = _pair_ingest(root, _pair_env)
    assert second.new_or_changed == 0 and second.noop is True

    # A new answers file is still not intake.
    (root / "raw" / "answers" / "20260109T000000Z-late.md").write_text("x\n", encoding="utf-8")
    assert _pair_ingest(root, _pair_env).new_or_changed == 0


def test_explicit_cache_dir_reaches_the_wiki_dedup_phase(
    tmp_path: Path, _pair_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _pair_seed(tmp_path)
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
    _pair_ingest(root, explicit)
    assert seen == [explicit]
