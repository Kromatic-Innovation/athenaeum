# SPDX-License-Identifier: Apache-2.0
"""Merge proposers honour prior human rulings (issue athenaeum#2077).

Covers the qualified-name scan (athenaeum#1577) and the wiki-dedupe pair
loop. Rulings are produced through the real ``write_pending_merge`` ->
``resolve_merge`` -> ``ingest_resolved_merges`` path, so the archive format
under test is the one production writes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum.decisions import list_pending_decisions
from athenaeum.merge_resolution import resolve_merge
from athenaeum.name_structure import propose_qualified_name_merges
from athenaeum.pending_merges import (
    ingest_resolved_merges,
    list_pending_merges,
    parse_pending_merges,
    write_pending_merge,
)
from athenaeum.prior_rulings import load_prior_rulings, match_rulings
from tests.store_support import queue_store


def _page(wiki: Path, filename: str, name: str, body: str = "Some facts.") -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    path = wiki / filename
    path.write_text(f"---\nname: {name}\ntype: project\n---\n{body}\n", encoding="utf-8")
    return path


def _rule(
    store: Any,
    wiki: Path,
    bare: Path,
    qualified: Path,
    decision: str,
    *,
    answered_at: str,
    base_name: str = "ORCA",
    archive: bool = True,
    auto_applied: bool = False,
) -> None:
    """Queue then resolve a proposal for (bare, qualified), as production does."""
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name=bare.stem,
        display_name=base_name,
        sources=[str(bare), str(qualified)],
        rationale="athenaeum#1577 qualified-name scan: fixture",
        draft_merged_body=bare.read_text(encoding="utf-8"),
        confidence=0.5,
        store=store,
    )
    pm = list_pending_merges(merges)[-1]
    if decision in ("approve", "attach-as-subpage"):
        # Resolve without enacting the fold/attach: the fixture only needs
        # the recorded decision (what the suppression mechanism reads), so
        # rewrite the block rather than run the real write-kind dispatch —
        # same posture "approve" already took here before issue athenaeum#2539
        # added this third verdict.
        from athenaeum.merge_resolution import _rewrite_block_resolved
        from athenaeum.pending_merges import split_merge_blocks

        text = merges.read_text(encoding="utf-8")
        blocks = split_merge_blocks(text)
        out = []
        for b in blocks:
            if f'Merge: "{bare.stem}"' in b:
                b = _rewrite_block_resolved(
                    b, decision, "ok", auto_applied=auto_applied, answered_at=answered_at
                )
            out.append(b)
        merges.write_text("# Pending Merges\n\n" + "\n\n---\n\n".join(out) + "\n", encoding="utf-8")
    else:
        result = resolve_merge(
            merges,
            pm["id"],
            "reject",
            note="not the same thing",
            store=store,
            answered_at=answered_at,
        )
        assert result["ok"], result
    if archive:
        ingest_resolved_merges(merges, store=store)


@pytest.fixture
def wiki(tmp_path: Path, store: Any) -> Path:
    root = tmp_path / "wiki"
    _page(root, "orca.md", "ORCA")
    _page(root, "orca-coaching.md", "ORCA (Coaching Awesomeness)")
    return root


def _open_ids(wiki: Path) -> list[str]:
    return (
        [m["id"] for m in list_pending_merges(wiki / "_pending_merges.md") if not m.get("resolved")]
        if (wiki / "_pending_merges.md").exists()
        else []
    )


def _advance_clock(monkeypatch: pytest.MonkeyPatch, days: float) -> None:
    """Make ``prior_rulings`` see *days* more elapsed than the wall clock."""
    import athenaeum.prior_rulings as pr

    real = pr.datetime

    class _Later(real):  # type: ignore[misc, valid-type]
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(days=days)

    monkeypatch.setattr(pr, "datetime", _Later)


NOW = datetime(2026, 10, 16, tzinfo=timezone.utc)
RECENT = "2026-10-15T09:00:00Z"
OLD = "2026-01-01T09:00:00Z"


class TestRejectedPairNotReproposed:
    def test_baseline_without_ruling_is_queued(self, wiki: Path, store: Any) -> None:
        counts = propose_qualified_name_merges(store)
        assert counts["queued"] == 1 and counts["ruled_out"] == 0

    def test_proposal_rationale_names_attach_as_subpage_as_an_option(
        self, wiki: Path, store: Any
    ) -> None:
        """Issue athenaeum#2539 AC5: a proposal name_structure raises says,
        in its context, that attaching is an option -- not only merge/reject."""
        propose_qualified_name_merges(store)
        (rationale,) = [
            m["rationale"]
            for m in list_pending_merges(wiki / "_pending_merges.md")
            if not m.get("resolved")
        ]
        assert "attach-as-subpage" in rationale

    def test_archived_human_rejection_suppresses_forever_by_default(
        self, wiki: Path, store: Any
    ) -> None:
        _rule(store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=OLD)
        counts = propose_qualified_name_merges(store)
        assert counts == {"splits": 1, "queued": 0, "unfoldable": 0, "ruled_out": 1}
        assert _open_ids(wiki) == []

    def test_unarchived_resolved_block_also_counts(self, wiki: Path, store: Any) -> None:
        _rule(
            store,
            wiki,
            wiki / "orca.md",
            wiki / "orca-coaching.md",
            "reject",
            answered_at=RECENT,
            archive=False,
        )
        assert propose_qualified_name_merges(store)["ruled_out"] == 1

    def test_dry_run_writes_nothing_and_leaves_the_ruling_in_force(
        self, wiki: Path, store: Any
    ) -> None:
        _rule(
            store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=RECENT
        )
        merges = wiki / "_pending_merges.md"
        before = merges.read_bytes()

        dry = propose_qualified_name_merges(store, dry_run=True)

        assert dry["splits"] == 1 and dry["queued"] == 0
        assert merges.read_bytes() == before
        assert _open_ids(wiki) == []
        # A later real run is still governed by the ruling: the dry run neither
        # queued the pair nor consumed anything.
        real = propose_qualified_name_merges(store)
        assert real == {"splits": 1, "queued": 0, "unfoldable": 0, "ruled_out": 1}

    def test_dry_run_on_an_unruled_pair_queues_nothing(self, wiki: Path, store: Any) -> None:
        # No ruling exists, so the only thing standing between this pair and
        # a queued block is the ``dry_run`` guard itself (athenaeum#2101).
        merges = wiki / "_pending_merges.md"
        assert not merges.exists()

        dry = propose_qualified_name_merges(store, dry_run=True)

        assert dry == {"splits": 1, "queued": 0, "unfoldable": 0, "ruled_out": 0}
        assert not merges.exists()
        assert _open_ids(wiki) == []
        # The same pair IS queued by a real run, so the dry run was the
        # difference, not an unqueueable fixture.
        assert propose_qualified_name_merges(store)["queued"] == 1


class TestCooldown:
    def test_reproposed_after_cooldown_with_earlier_rejection_named(
        self, wiki: Path, store: Any
    ) -> None:
        _rule(store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=OLD)
        # 2026-01-01 is far older than 30 days from the real clock.
        cfg = {"librarian": {"rejected_merge_cooldown_days": 30}}
        counts = propose_qualified_name_merges(store, config=cfg)
        assert counts["queued"] == 1 and counts["ruled_out"] == 0
        (block,) = _open_ids(wiki)
        rationale = next(
            m["rationale"]
            for m in list_pending_merges(wiki / "_pending_merges.md")
            if m["id"] == block
        )
        assert "previously rejected by a human on 2026-01-01" in rationale
        assert "not the same thing" in rationale

    def test_inside_cooldown_still_suppressed(self, wiki: Path, store: Any) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _rule(store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=today)
        cfg = {"librarian": {"rejected_merge_cooldown_days": 30}}
        assert propose_qualified_name_merges(store, config=cfg)["ruled_out"] == 1

    @pytest.mark.parametrize("bad", [-1, True, "7", 1.5, None])
    def test_invalid_knob_means_forever(self, bad: object) -> None:
        from athenaeum.merge_settings import resolve_rejected_merge_cooldown_days

        assert (
            resolve_rejected_merge_cooldown_days(
                {"librarian": {"rejected_merge_cooldown_days": bad}}
            )
            == 0
        )

    def test_match_rulings_expiry_uses_now(self, wiki: Path, store: Any) -> None:
        _rule(
            store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=RECENT
        )
        rulings = load_prior_rulings(store)
        srcs = [str(wiki / "orca.md"), str(wiki / "orca-coaching.md")]
        assert match_rulings(rulings, srcs, cooldown_days=7, now=NOW).in_force is not None
        later = datetime(2026, 11, 30, tzinfo=timezone.utc)
        m = match_rulings(rulings, srcs, cooldown_days=7, now=later)
        assert m.in_force is None and m.expired is not None


class TestApprovedPairNotReproposed:
    @pytest.mark.parametrize("auto", [False, True])
    def test_approved_pair_ignores_cooldown(self, wiki: Path, store: Any, auto: bool) -> None:
        _rule(
            store,
            wiki,
            wiki / "orca.md",
            wiki / "orca-coaching.md",
            "approve",
            answered_at=OLD,
            auto_applied=auto,
        )
        cfg = {"librarian": {"rejected_merge_cooldown_days": 1}}
        counts = propose_qualified_name_merges(store, config=cfg)
        assert counts["queued"] == 0 and counts["ruled_out"] == 1


class TestAttachAsSubpageNotReproposed:
    """Issue athenaeum#2539 AC6: a pair resolved ``attach-as-subpage`` is not
    proposed again by the qualified-name scan or by wiki dedupe, matching
    how an approve/reject is already honoured by both proposers."""

    def test_second_name_structure_scan_raises_no_new_proposal(
        self, wiki: Path, store: Any
    ) -> None:
        _rule(
            store,
            wiki,
            wiki / "orca.md",
            wiki / "orca-coaching.md",
            "attach-as-subpage",
            answered_at=OLD,
        )
        # Issue athenaeum#2539: like an approve, an attach never decays --
        # a short cooldown must not resurrect the pair either.
        cfg = {"librarian": {"rejected_merge_cooldown_days": 1}}
        counts = propose_qualified_name_merges(store, config=cfg)
        assert counts["queued"] == 0 and counts["ruled_out"] == 1
        assert _open_ids(wiki) == []

    def test_wiki_dedupe_also_skips_before_any_comparison(self, tmp_path: Path, store: Any) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.test_wiki_dedupe import (
            _BODY_A,
            _BODY_B,
            _COMPARATOR_CONFIG,
            _content_payload,
            _fake_embed,
            _fake_llm_client,
            _write_page,
        )

        root = tmp_path
        wiki = root / "wiki"
        a = _write_page(wiki, "venture-a.md", body=_BODY_A)
        b = _write_page(wiki, "venture-b.md", body=_BODY_B)
        _rule(store, wiki, a, b, "attach-as-subpage", answered_at=RECENT, base_name="venture-a")

        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(root)
        with lock:
            results = propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        assert results == []
        client.messages.create.assert_not_called()


class TestBasePageVariant:
    def test_same_qualified_page_against_a_duplicate_base_is_the_same_ruling(
        self, wiki: Path, store: Any
    ) -> None:
        _page(wiki, "orca-dup.md", "ORCA")  # second page of the same base name
        _rule(
            store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=RECENT
        )
        counts = propose_qualified_name_merges(store)
        # (orca, coaching) exact + (orca-dup, coaching) variant: both ruled out.
        assert counts["splits"] == 2
        assert counts["queued"] == 0 and counts["ruled_out"] == 2

    def test_variant_does_not_reach_a_different_base_name(self, wiki: Path, store: Any) -> None:
        _page(wiki, "reach.md", "REACH")
        _page(wiki, "reach-q.md", "REACH (Scope)")
        _rule(
            store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=RECENT
        )
        counts = propose_qualified_name_merges(store)
        assert counts["queued"] == 1 and counts["ruled_out"] == 1

    def test_expired_variant_is_proposed_and_names_the_rejection(
        self, wiki: Path, store: Any
    ) -> None:
        _page(wiki, "orca-dup.md", "ORCA")
        _rule(store, wiki, wiki / "orca.md", wiki / "orca-coaching.md", "reject", answered_at=OLD)
        cfg = {"librarian": {"rejected_merge_cooldown_days": 30}}
        assert propose_qualified_name_merges(store, config=cfg)["queued"] == 2
        texts = [
            m["rationale"]
            for m in list_pending_merges(wiki / "_pending_merges.md")
            if not m.get("resolved")
        ]
        assert texts and all("previously rejected by a human" in t for t in texts)


class TestProvenance:
    def test_retired_blocks_are_archive_rulings_not_human_ones(
        self, wiki: Path, store: Any
    ) -> None:
        """Issue athenaeum#2514 AC2 supersedes this case's original
        assertion (``load_prior_rulings(store) == []``). A retired block IS a
        ruling now -- the queue-hygiene sweep's, not a human's -- so what
        this guards is that it is never MISREAD as a human decision."""
        archive = wiki / "_pending_merges_archive.md"
        write_pending_merge(
            wiki / "_pending_merges.md", store=queue_store(wiki / "_pending_merges.md"),
            merge_target_name="orca",
            sources=[str(wiki / "orca.md"), str(wiki / "orca-coaching.md")],
            rationale="r",
            draft_merged_body="b",
            confidence=0.5,
        )
        text = (wiki / "_pending_merges.md").read_text(encoding="utf-8")
        archive.write_text(
            text.replace("# Pending Merges", "# Archived Merges")
            + "\n**Retired**: 2026-10-15T00:00:00Z — stale\n",
            encoding="utf-8",
        )
        (wiki / "_pending_merges.md").unlink()
        (ruling,) = load_prior_rulings(store)
        assert ruling.decision == "archived"
        assert ruling.note == "stale"
        assert "archived as stale on 2026-10-15" in ruling.describe()
        assert "by a human" not in ruling.describe()

    def test_open_proposal_is_not_a_ruling(self, wiki: Path, store: Any) -> None:
        propose_qualified_name_merges(store)
        assert load_prior_rulings(store) == []


class TestWikiDedupeHonoursRulings:
    def test_rejected_pair_is_skipped_before_any_comparison(
        self, tmp_path: Path, store: Any
    ) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.test_wiki_dedupe import (
            _BODY_A,
            _BODY_B,
            _COMPARATOR_CONFIG,
            _content_payload,
            _fake_embed,
            _fake_llm_client,
            _write_page,
        )

        root = tmp_path
        wiki = root / "wiki"
        a = _write_page(wiki, "venture-a.md", body=_BODY_A)
        b = _write_page(wiki, "venture-b.md", body=_BODY_B)
        _rule(store, wiki, a, b, "reject", answered_at=RECENT, base_name="venture-a")

        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(root)
        with lock:
            results = propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=_COMPARATOR_CONFIG,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        assert results == []
        client.messages.create.assert_not_called()

    def test_pair_is_compared_again_once_cooldown_lapses(self, tmp_path: Path, store: Any) -> None:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.test_wiki_dedupe import (
            _BODY_A,
            _BODY_B,
            _content_payload,
            _fake_embed,
            _fake_llm_client,
            _write_page,
        )

        root = tmp_path
        wiki = root / "wiki"
        a = _write_page(wiki, "venture-a.md", body=_BODY_A)
        b = _write_page(wiki, "venture-b.md", body=_BODY_B)
        _rule(store, wiki, a, b, "reject", answered_at=OLD, base_name="venture-a")
        cfg = {"librarian": {"rejected_merge_cooldown_days": 30}}

        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(root)
        with lock:
            results = propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=cfg,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        # Issue athenaeum#2107: the human's rejection also stamped
        # ``merge_rejected_with`` on the pages; once the cooldown lapsed that
        # stamp must not settle the pair at Gate 1, so Gate 2 runs.
        assert "merge_rejected_with" in a.read_text(encoding="utf-8")
        assert [r["verdict"] for r in results] == ["duplicate"]
        client.messages.create.assert_called()

        # Issue athenaeum#2094 AC2/AC3: the lapsed rejection is named in what
        # a human adjudicates (earlier merge id + the human's note), not
        # dropped -- fails if the proposer discards ``.expired``. Formerly
        # asserted here via the wiki-dedupe attribution row; issue
        # athenaeum#2468 removed that ledger (nothing outside its own tests
        # read it). ``TestQueuedDuplicateNamesEarlierRuling`` below covers the
        # same propagation through the surfaces that remain:
        # ``_pending_merges.md`` rationale (auto-apply on) and
        # ``_pending_questions.md`` (auto-apply off).


class TestRejectedPairFilterCost:
    """athenaeum#4399: the clusterer's rejected-pair filter reads the merge
    archive once, stops at the pass's time limit, and is never reached by a
    pass that has no lock to record a verdict with."""

    CONFIG = {"librarian": {"rejected_merge_cooldown_days": 30}}
    #: Inside that cooldown on whatever day the suite runs.
    BINDING = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _embed(texts: list[str]) -> list[list[float]]:
        """One direction per ``topic-N`` word, so each topic is one cluster."""
        vectors = []
        for text in texts:
            vector = [0.0] * 8
            vector[int(text.split("topic-", 1)[1][0])] = 1.0
            vectors.append(vector)
        return vectors

    def _topics(self, store: Any, root: Path, answered: list[str]) -> list[list[Path]]:
        """One topic per date: three alike pages, the first two ruled apart then."""
        from tests.test_wiki_dedupe import _write_page

        wiki = root / "wiki"
        topics = []
        for n, when in enumerate(answered):
            pages = [
                _write_page(
                    wiki,
                    f"venture-{n}{letter}.md",
                    name=f"Venture {n}{letter}",
                    body=f"About topic-{n}, as seen from side {letter}. " * 3,
                )
                for letter in "abc"
            ]
            _rule(store, wiki, *pages[:2], "reject", answered_at=when, base_name=f"Venture {n}a")
            topics.append(pages)
        return topics

    def _pass(self, store: Any, root: Path, *, client: Any = None, **kw: Any) -> list[dict]:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges

        kw = {"config": self.CONFIG, "threshold": 0.8, "embedding_provider": self._embed, **kw}
        with RunLock(root) as lock:
            return propose_wiki_page_merges(
                store, list_pending=list_pending_decisions, client=client, lock=lock, **kw
            )

    @staticmethod
    def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
        from athenaeum import pending_merges

        parsed: list[str] = []
        real = pending_merges.parse_pending_merges

        def counting(path: Any, *args: Any, **kw: Any) -> Any:
            parsed.append(Path(path).name)
            return real(path, *args, **kw)

        monkeypatch.setattr(pending_merges, "parse_pending_merges", counting)
        return parsed

    @pytest.mark.parametrize("topics", [1, 5])
    def test_the_archive_is_read_once_whatever_the_number_of_rejected_pairs(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch, topics: int
    ) -> None:
        self._topics(store, tmp_path, [self.BINDING] * topics)
        parsed = self._count_parses(monkeypatch)

        self._pass(store, tmp_path)

        # One load of the rulings: the open proposals, then both files of answers.
        assert parsed == [
            "_pending_merges.md",
            "_pending_merges.md",
            "_pending_merges_archive.md",
        ]

    def test_a_multi_source_fold_check_reads_the_archive_once(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.prior_rulings import all_pairs_rejection_lapsed

        (a, b, c) = self._topics(store, tmp_path, [OLD])[0]
        wiki = tmp_path / "wiki"
        _rule(store, wiki, b, c, "reject", answered_at=OLD, base_name="Venture 0b")
        _rule(store, wiki, a, c, "reject", answered_at=OLD, base_name="Venture 0a")
        parsed = self._count_parses(monkeypatch)

        names = [a.name, b.name, c.name]
        assert all_pairs_rejection_lapsed(store, names, cooldown_days=30)
        assert parsed.count("_pending_merges_archive.md") == 1

    def test_binding_and_lapsed_rejections_in_one_pass(self, tmp_path: Path, store: Any) -> None:
        self._topics(store, tmp_path, [self.BINDING, OLD])
        from tests.test_wiki_dedupe import _content_payload, _fake_llm_client

        results = self._pass(
            store, tmp_path, client=_fake_llm_client(_content_payload("equivalent"))
        )

        compared = {tuple(sorted(Path(p).stem for p in r["sources"])) for r in results}
        # Topic 0 is still ruled apart: the second page left the cluster, so only
        # the first and third are compared. Topic 1 has lapsed: all three pairs are.
        assert compared == {
            ("venture-0a", "venture-0c"),
            ("venture-1a", "venture-1b"),
            ("venture-1a", "venture-1c"),
            ("venture-1b", "venture-1c"),
        }

    def test_the_time_limit_passing_in_the_filter_ends_the_phase(
        self,
        tmp_path: Path,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from athenaeum import prior_rulings, wiki_dedupe
        from tests.test_wiki_dedupe import _content_payload, _fake_llm_client

        self._topics(store, tmp_path, [self.BINDING, self.BINDING, self.BINDING])
        monkeypatch.setattr(wiki_dedupe, "_EMBED_BATCH_PAGES", 1)
        now = {"at": 0.0}
        monkeypatch.setattr(wiki_dedupe.time, "monotonic", lambda: now["at"])
        ruled: list[str] = []
        real = prior_rulings.rejection_still_binds

        def slow(store: Any, name_a: str, name_b: str, **kw: Any) -> bool:
            ruled.append(name_a)
            now["at"] += 100.0
            return real(store, name_a, name_b, **kw)

        monkeypatch.setattr(prior_rulings, "rejection_still_binds", slow)
        client = _fake_llm_client(_content_payload("equivalent"))
        stop: dict[str, Any] = {}

        with caplog.at_level("WARNING"):
            results = self._pass(store, tmp_path, client=client, deadline=150.0, out_stop=stop)

        assert len(ruled) == 2, "the limit passed on the second pair; the third was not asked"
        assert results == []
        client.messages.create.assert_not_called()
        assert stop == {"reason": wiki_dedupe.STOP_REASON_DEADLINE, "pairs_examined": 0}
        assert "2 of 3 cluster(s) checked for rejected pairs" in caplog.text

    def test_no_lock_skips_before_any_page_is_embedded_or_grouped(
        self,
        tmp_path: Path,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from athenaeum import wiki_dedupe

        self._topics(store, tmp_path, [self.BINDING])
        parsed = self._count_parses(monkeypatch)
        reached: list[str] = []
        for stage in ("discover_wiki_dedupe_candidates", "cluster_auto_memory_files"):
            monkeypatch.setattr(
                wiki_dedupe, stage, lambda *a, _stage=stage, **kw: reached.append(_stage) or []
            )

        with caplog.at_level("WARNING"):
            results = wiki_dedupe.propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=self.CONFIG,
                threshold=0.8,
                embedding_provider=lambda texts: reached.append("embed") or self._embed(texts),
                lock=None,
                dry_run=False,
            )

        assert results == []
        assert reached == []
        assert parsed == []
        assert "comparator pass skipped — no RunLock held" in caplog.text

    def test_a_dry_run_without_a_lock_still_groups_and_reports(
        self, tmp_path: Path, store: Any
    ) -> None:
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.test_wiki_dedupe import _content_payload, _fake_llm_client

        self._topics(store, tmp_path, [self.BINDING])
        stop: dict[str, Any] = {}

        results = propose_wiki_page_merges(
            store,
            list_pending=list_pending_decisions,
            config=self.CONFIG,
            threshold=0.8,
            embedding_provider=self._embed,
            client=_fake_llm_client(_content_payload("equivalent")),
            dry_run=True,
            out_stop=stop,
        )

        assert [sorted(Path(p).stem for p in r["sources"]) for r in results] == [
            ["venture-0a", "venture-0c"]
        ]
        assert stop["reason"] == "completed"
        assert stop["pairs_examined"] == 1


class TestQueuedDuplicateNamesEarlierRuling:
    """Issue athenaeum#2101: what a human adjudicates names the lapsed
    rejection, not only the attribution row -- the ``_pending_merges.md``
    block with auto-apply on, the ``_pending_questions.md`` item with it off
    (the live default).

    The rejection's own ``merge_rejected_with`` stamp stays on the pages
    (athenaeum#2107): the pair loop hides it from Gate 1 once the cooldown
    has lapsed, so these tests exercise the production path unstripped.
    """

    def _run(self, tmp_path: Path, store: Any, *, auto_apply: bool) -> Path:
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.test_wiki_dedupe import (
            _BODY_A,
            _BODY_B,
            _content_payload,
            _fake_embed,
            _fake_llm_client,
            _write_page,
        )

        root = tmp_path
        wiki = root / "wiki"
        a = _write_page(wiki, "venture-a.md", body=_BODY_A)
        b = _write_page(wiki, "venture-b.md", body=_BODY_B)
        _rule(store, wiki, a, b, "reject", answered_at=OLD, base_name="venture-a")
        # The rejection's own stamp stays on disk (issue athenaeum#2107).
        assert "merge_rejected_with" in a.read_text(encoding="utf-8")
        cfg = {
            "librarian": {
                "rejected_merge_cooldown_days": 30,
                "verdict_ledger_enabled": True,
                "reversible_verdict_auto_apply_enabled": auto_apply,
            }
        }
        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(root)
        with lock:
            results = propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=cfg,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        assert [r["verdict"] for r in results] == ["duplicate"]
        return wiki

    @staticmethod
    def _assert_names_ruling(text: str) -> None:
        assert "Earlier ruling on this pair (" in text
        assert "previously rejected by a human on 2026-01-01" in text
        assert "not the same thing" in text
        assert "the rejection cooldown has since lapsed." in text

    def test_auto_apply_on_block_rationale_names_the_lapsed_rejection(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki = self._run(tmp_path, store, auto_apply=True)
        # athenaeum#3790: with no git history the auto-apply is no longer refused
        # (``no_git_repo``); it folds the pair with undo copies, so the block is resolved.
        blocks = parse_pending_merges(wiki / "_pending_merges.md")
        assert [b.resolved for b in blocks] == [True]
        rationales = [b.rationale for b in blocks]
        assert "athenaeum#716 reversible-verdict auto-apply" in rationales[0]
        self._assert_names_ruling(rationales[0])

    def test_auto_apply_off_question_item_names_the_lapsed_rejection(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki = self._run(tmp_path, store, auto_apply=False)
        assert not (wiki / "_pending_merges.md").read_text(encoding="utf-8").count("Rationale")
        questions = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "Approve folding" in questions
        self._assert_names_ruling(questions)


class TestAutoApplyActuallyFoldsOnceCooldownLapses:
    """Issue athenaeum#2546 review finding (Seer, PR athenaeum#2638): the
    fold-apply preflight that refuses two merge_rejected_with-linked pages
    (added by athenaeum#2546 itself) must not re-litigate, against STALE
    on-disk frontmatter, a question the comparator has ALREADY freshly
    re-decided once the athenaeum#2077 cooldown lapsed. Without
    cooldown-awareness threaded into resolve_merge/
    _apply_fold_into_existing, the reversible-verdict fold-on-duplicate
    auto-apply (athenaeum.auto_apply) silently degraded from "folds
    immediately" to "queues forever" for exactly this case —
    TestQueuedDuplicateNamesEarlierRuling's own tests did not catch it
    because they assert only the proposal's RATIONALE text, which is
    written before the (then-failing) approve attempt.
    """

    def test_fold_on_duplicate_auto_apply_actually_tombstones_once_lapsed(
        self, tmp_path: Path, store: Any
    ) -> None:
        from athenaeum.models import is_tombstone, parse_frontmatter
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.conftest import init_git_repo
        from tests.test_wiki_dedupe import (
            _BODY_A,
            _BODY_B,
            _content_payload,
            _fake_embed,
            _fake_llm_client,
            _write_page,
        )

        root = tmp_path
        wiki = root / "wiki"
        a = _write_page(wiki, "venture-a.md", body=_BODY_A)
        b = _write_page(wiki, "venture-b.md", body=_BODY_B)
        _rule(store, wiki, a, b, "reject", answered_at=OLD, base_name="venture-a")
        init_git_repo(wiki)
        cfg = {
            "librarian": {
                "rejected_merge_cooldown_days": 30,
                "verdict_ledger_enabled": True,
                "reversible_verdict_auto_apply_enabled": True,
            }
        }
        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(root)
        with lock:
            results = propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=cfg,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        assert [r["action"] for r in results] == ["fold-auto-applied"], results

        a_meta, _ = parse_frontmatter(a.read_text(encoding="utf-8"))
        b_meta, _ = parse_frontmatter(b.read_text(encoding="utf-8"))
        assert is_tombstone(a_meta) != is_tombstone(b_meta), (
            "expected exactly one side tombstoned by the completed fold"
        )

    def test_zero_cooldown_keeps_the_refusal_strict(self, tmp_path: Path, store: Any) -> None:
        """The default (``rejected_merge_cooldown_days`` unset/0) must stay
        exactly as strict as before this fix -- cooldown-awareness is an
        opt-in, never a silent widening of what auto-apply can override."""
        from athenaeum.models import is_tombstone, parse_frontmatter
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.conftest import init_git_repo
        from tests.test_wiki_dedupe import (
            _BODY_A,
            _BODY_B,
            _content_payload,
            _fake_embed,
            _fake_llm_client,
            _write_page,
        )

        root = tmp_path
        wiki = root / "wiki"
        a = _write_page(wiki, "venture-a.md", body=_BODY_A)
        b = _write_page(wiki, "venture-b.md", body=_BODY_B)
        _rule(store, wiki, a, b, "reject", answered_at=OLD, base_name="venture-a")
        init_git_repo(wiki)
        # No rejected_merge_cooldown_days -- resolves to 0 (never expires),
        # so the pair loop never lifts the stamp and Gate 1 still settles
        # it as "distinct" without ever reaching the fold-apply preflight
        # at all. This is the pre-existing (unrelated to this fix) strict
        # default, kept as a sanity check that the fix is opt-in.
        cfg = {
            "librarian": {
                "verdict_ledger_enabled": True,
                "reversible_verdict_auto_apply_enabled": True,
            }
        }
        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(root)
        with lock:
            results = propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=cfg,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        assert results == []
        client.messages.create.assert_not_called()
        a_meta, _ = parse_frontmatter(a.read_text(encoding="utf-8"))
        b_meta, _ = parse_frontmatter(b.read_text(encoding="utf-8"))
        assert not is_tombstone(a_meta)
        assert not is_tombstone(b_meta)


class TestStampDoesNotOutliveCooldown:
    """Issue athenaeum#2107: the ``merge_rejected_with`` stamp a rejection
    leaves on the pages must follow the cooldown, not outlive it."""

    @staticmethod
    def _run(
        tmp_path: Path,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        *,
        cooldown: int,
        days: float,
        seed=None,
    ):
        from athenaeum.storage.runlock import RunLock
        from athenaeum.wiki_dedupe import propose_wiki_page_merges
        from tests.test_wiki_dedupe import (
            _BODY_A,
            _BODY_B,
            _content_payload,
            _fake_embed,
            _fake_llm_client,
            _write_page,
        )

        root = tmp_path
        wiki = root / "wiki"
        a = _write_page(wiki, "venture-a.md", body=_BODY_A)
        b = _write_page(wiki, "venture-b.md", body=_BODY_B)
        # Rejected through the real ``resolve_merge`` path, stamped "now".
        _rule(
            store,
            wiki,
            a,
            b,
            "reject",
            answered_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            base_name="venture-a",
        )
        if seed is not None:
            seed(store, root, a, b)
        _advance_clock(monkeypatch, days)
        cfg = {"librarian": {"rejected_merge_cooldown_days": cooldown}}
        client = _fake_llm_client(_content_payload("equivalent"))
        lock = RunLock(root)
        with lock:
            results = propose_wiki_page_merges(
                store,
                list_pending=list_pending_decisions,
                config=cfg,
                threshold=0.8,
                embedding_provider=_fake_embed,
                client=client,
                lock=lock,
            )
        return results, client

    def test_lapsed_rejection_reaches_gate_2(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        results, client = self._run(tmp_path, store, monkeypatch, cooldown=30, days=31)
        assert [r["verdict"] for r in results] == ["duplicate"]
        client.messages.create.assert_called()

    def test_memoized_gate_1_distinct_does_not_pin_a_lapsed_pair(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``distinct`` the stamp already earned in the verdict ledger
        (e.g. from another comparator caller) is re-decided after the lapse."""
        from athenaeum.comparator import page_from_path, record_comparison
        from athenaeum.storage.runlock import RunLock

        def seed(store: Any, root: Path, a: Path, b: Path) -> None:
            lock = RunLock(root)
            with lock:
                rec = record_comparison(
                    store,
                    page_from_path(a),
                    page_from_path(b),
                    client=None,
                    lock=lock,
                )
            assert rec["verdict"] == "distinct"

        results, client = self._run(tmp_path, store, monkeypatch, cooldown=30, days=31, seed=seed)
        assert [r["verdict"] for r in results] == ["duplicate"]
        client.messages.create.assert_called()

    def test_rejection_still_in_force_makes_no_llm_call(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        results, client = self._run(tmp_path, store, monkeypatch, cooldown=30, days=5)
        assert results == []
        client.messages.create.assert_not_called()

    def test_zero_cooldown_never_lapses(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        results, client = self._run(tmp_path, store, monkeypatch, cooldown=0, days=3650)
        assert results == []
        client.messages.create.assert_not_called()

    def test_gate_1_still_settles_a_stamped_pair_distinct(self) -> None:
        """Gate 1 is unchanged: handed the stamped pages, no LLM call."""
        from unittest.mock import MagicMock

        from athenaeum.comparator import compare_pages, page_from_text

        def txt(n: str, o: str) -> str:
            return f"---\nname: {n}\ntype: project\nmerge_rejected_with:\n- {o}\n---\nfacts\n"

        client = MagicMock()
        out = compare_pages(
            page_from_text("a", txt("venture-a", "venture-b")),
            page_from_text("b", txt("venture-b", "venture-a")),
            client=client,
        )
        assert out.verdict == "distinct"
        assert out.separator == ["declared-merge-rejection"]
        client.messages.create.assert_not_called()

    def test_lift_only_drops_the_counterpart(self) -> None:
        from athenaeum.comparator import page_from_text
        from athenaeum.wiki_dedupe import _lift_lapsed_rejection

        a = page_from_text(
            "a", "---\nname: Venture A\nmerge_rejected_with:\n- venture-b\n- venture-c\n---\nx\n"
        )
        b = page_from_text("b", "---\nname: Venture B\nmerge_rejected_with:\n- venture-a\n---\ny\n")
        la, lb = _lift_lapsed_rejection(a, b)
        assert la.meta["merge_rejected_with"] == ["venture-c"]
        assert "merge_rejected_with" not in lb.meta
        assert la.text == a.text and lb.text == b.text
