# SPDX-License-Identifier: Apache-2.0
"""``access: personal`` reachability by exact name (issue athenaeum#1967).

AC1 traced the omission this issue reported to the RANKING layer, not to
any PII/``recallable`` filter (see
``athenaeum.search.find_personal_page_by_exact_name``'s docstring). The
operator's ruling (occam:disposition, 2026-10-05) settles AC3 against that
finding regardless of mechanism: an ``access: personal`` page must be
reachable BY NAME in default recall, CLI and MCP, even when ranking buried
it.

Fixtures here are entirely invented (names, uids, content) — never the
operator's live corpus, per this issue's own public-repo constraint.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from athenaeum.models import parse_frontmatter, render_frontmatter, stamp_tombstone
from athenaeum.recall_service import recall_search
from athenaeum.search import FTS5Backend, find_personal_page_by_exact_name

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

# Invented name used as the exact-match query throughout — never a real
# person's name.
_TARGET_NAME = "Avery Thistlewood"
_CONTROL_NAME = "Marguerite Oakhollow"


def _noise_pages(wiki: Path, *, around: str, count: int = 6) -> None:
    """Write pages that out-rank ``around`` under ordinary BM25 ranking.

    Each noise page repeats the query terms heavily across the
    heavily-weighted ``name``/``tags``/``aliases`` columns so it reliably
    beats a page that only carries the terms once, in its own ``name:``
    field — the burial this issue's rescue mechanism exists to survive.
    """
    terms = around.lower().split()
    for i in range(count):
        repeated = " ".join(terms * 4)
        (wiki / f"noise-{i}.md").write_text(
            f"---\n"
            f"name: Noise Page {i} {repeated}\n"
            f"type: note\n"
            f"tags:\n  - {terms[0]}\n  - {terms[-1]}\n"
            f"aliases:\n  - {repeated}\n"
            f"---\n\n"
            f"Routine unrelated content, padding padding padding, page {i}.\n"
        )


def _personal_page(wiki: Path, filename: str, name: str, *, extra_tags: str = "") -> None:
    (wiki / filename).write_text(
        f"---\n"
        f"name: {name}\n"
        f"type: person\n"
        f"access: personal\n"
        f"tags:\n  - confidential\n{extra_tags}"
        f"---\n\n"
        f"A short invented bio for this fixture person.\n"
    )


def _confidential_page(wiki: Path, filename: str, name: str) -> None:
    (wiki / filename).write_text(
        f"---\n"
        f"name: {name}\n"
        f"type: person\n"
        f"access: confidential\n"
        f"tags:\n  - confidential\n"
        f"---\n\n"
        f"A short invented bio for this fixture person.\n"
    )


class TestAC1RootCauseIsRankingNotAFilter:
    """Pins AC1's finding: no PII/recallable filter touches the query — the
    FTS5 backend's own query path adds no predicate beyond the type filter."""

    def test_fts5_query_has_no_access_predicate(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        hits = FTS5Backend().query(_TARGET_NAME, cache, n=10)
        assert any(h[0] == "target.md" for h in hits), (
            "owner caller must see an access: personal page through the "
            "backend's own query path with no filter involved"
        )


class TestAC3ReachableByNameForOwner:
    def test_buried_personal_page_is_rescued_for_owner(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        _noise_pages(wiki, around=_TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        # Control: prove the burial is real, not assumed. A page with the
        # SAME name but access: confidential (a level the ruling did NOT
        # name) must stay buried — confirming the noise setup genuinely
        # crowds the top_k, and that this issue's fix does not widen
        # reachability for any access level other than `personal`.
        from athenaeum import storage

        # Its own store, beside the first (athenaeum#3919): the control wiki is a wiki.
        control_root = tmp_path.with_name(tmp_path.name + "-control")
        control_store = storage.open_facade(
            {"storage": {"history": "none"}}, control_root, create=True
        )
        wiki_control = control_root / "wiki"
        wiki_control.mkdir()
        cache_control = tmp_path.with_name(tmp_path.name + "-cache-control")
        _confidential_page(wiki_control, "target.md", _TARGET_NAME)
        _noise_pages(wiki_control, around=_TARGET_NAME)
        FTS5Backend().build_index(control_store, cache_control)
        control_hits = FTS5Backend().query(_TARGET_NAME, cache_control, n=3)
        assert not any(h[0] == "target.md" for h in control_hits), (
            "test setup invariant: the confidential control page must be "
            "genuinely buried past top_k=3 by the noise pages, or this test "
            "proves nothing"
        )

        result = recall_search(
            store,
            _TARGET_NAME,
            3,
            search_backend="fts5",
            cache_dir=cache,
        )
        assert "target.md" in result

    def test_confidential_access_is_not_widened(self, tmp_path: Path, store: StorageFacade) -> None:
        """The ruling names `access: personal` only — confidential pages
        buried by ranking stay buried for the owner, exactly as before this
        issue."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _confidential_page(wiki, "target.md", _TARGET_NAME)
        _noise_pages(wiki, around=_TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        result = recall_search(
            store,
            _TARGET_NAME,
            3,
            search_backend="fts5",
            cache_dir=cache,
        )
        assert _TARGET_NAME not in result


    def test_rescue_respects_an_explicit_type_filter(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        """A caller who explicitly narrowed by `type=` must not have the
        rescue silently violate that filter."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        _noise_pages(wiki, around=_TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        result = recall_search(
            store,
            _TARGET_NAME,
            3,
            search_backend="fts5",
            cache_dir=cache,
            type_filter="project",
        )
        assert "target.md" not in result


class TestFindPersonalPageByExactNameUnit:
    """Direct unit coverage of the helper itself (cheap SQL lookup, fresh
    on-disk re-check, access-level scoping)."""

    def test_exact_match_only(self, tmp_path: Path, store: StorageFacade) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        assert find_personal_page_by_exact_name(_TARGET_NAME, cache, store) == (
            "target.md",
            _TARGET_NAME,
            "person",
        )
        assert find_personal_page_by_exact_name("Avery", cache, store) is None
        assert find_personal_page_by_exact_name("", cache, store) is None

    def test_case_insensitive(self, tmp_path: Path, store: StorageFacade) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        assert find_personal_page_by_exact_name(_TARGET_NAME.upper(), cache, store) is not None

    def test_non_personal_access_returns_none(self, tmp_path: Path, store: StorageFacade) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _confidential_page(wiki, "target.md", _TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        assert find_personal_page_by_exact_name(_TARGET_NAME, cache, store) is None

    def test_stale_index_does_not_resurrect_a_fold_tombstone(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        """Issue athenaeum#716: a folded page must be invisible to recall
        UNCONDITIONALLY, including through this rescue.

        The hole this closes is a real interaction between two changes, not a
        hypothetical: a fold tombstones its source WITHOUT rebuilding the FTS5
        index, so the tombstoned page still has a live row here — and this
        helper's result is PREPENDED by its callers ahead of every backend
        hit, bypassing the index-build exclusion that normally keeps a
        tombstone out of recall. The access-level re-check above already
        proves the Layer-C pass runs; this proves it covers the
        page-level ``embedded: false`` override too.
        """
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        FTS5Backend().build_index(store, cache)

        # Positive control: reachable while live, so the assertion below is
        # about the tombstone and not about a broken fixture.
        assert find_personal_page_by_exact_name(_TARGET_NAME, cache, store) is not None

        # Fold it, leaving the index deliberately STALE (no rebuild) — the
        # exact state the corpus is in between a fold and the next reindex.
        page = wiki / "target.md"
        text = page.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(text)
        page.write_text(
            render_frontmatter(stamp_tombstone(meta, "canonical-slug")) + body,
            encoding="utf-8",
        )

        assert find_personal_page_by_exact_name(_TARGET_NAME, cache, store) is None

    def test_no_index_degrades_to_none(self, tmp_path: Path, store: StorageFacade) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        cache = tmp_path / "cache"  # never built
        assert find_personal_page_by_exact_name(_TARGET_NAME, cache, store) is None

    def test_stale_index_does_not_resurrect_a_changed_access_level(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        """Layer-C discipline: the SQL hit is a candidate, re-verified
        against FRESH on-disk frontmatter — a page the index still lists
        but which no longer carries `access: personal` on disk must not be
        rescued."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        FTS5Backend().build_index(store, cache)
        # Flip access on disk WITHOUT rebuilding the index.
        _confidential_page(wiki, "target.md", _TARGET_NAME)

        assert find_personal_page_by_exact_name(_TARGET_NAME, cache, store) is None


def _knowledge_store(root: Path) -> StorageFacade:
    """A store over *root*, the knowledge root a CLI test points ``--path`` at (athenaeum#3919)."""
    from athenaeum import storage

    return storage.open_facade({"storage": {"history": "none"}}, root, create=True)


class TestCliRecallSurface:
    """Same two behaviors (AC2/AC3), driven through the CLI entry point —
    the ruling explicitly names both CLI and MCP."""

    def _cli_args(
        self,
        *,
        query: str,
        path: Path,
        cache_dir: Path,
        top_k: int = 5,
    ) -> argparse.Namespace:
        return argparse.Namespace(
            query=query,
            top_k=top_k,
            path=path,
            cache_dir=cache_dir,
            backend="fts5",
            with_pii=False,
            usage_class=[],
            as_of=None,
            type_filter=[],
        )

    def test_cli_rescues_buried_personal_page_for_owner(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_query import cmd_recall

        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        # Outside the knowledge root: a machine-local kind may not live inside a store
        # location (athenaeum#3486).
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        _personal_page(wiki, "target.md", _TARGET_NAME)
        _noise_pages(wiki, around=_TARGET_NAME)
        FTS5Backend().build_index(_knowledge_store(knowledge_root), cache)

        rc = cmd_recall(
            self._cli_args(
                query=_TARGET_NAME, path=knowledge_root, cache_dir=cache, top_k=3
            )
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "target.md" in out

