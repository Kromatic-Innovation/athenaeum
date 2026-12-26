# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum decisions recompare`` (issue athenaeum#715).

One class per acceptance criterion, mirroring ``tests/test_comparator.py``'s
convention. Everything is offline: Gate 2 is a mocked client, and no test
touches a real knowledge store.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.comparator import (
    VERDICT_CONTRADICTION,
    VERDICT_DISTINCT,
    VERDICT_DUPLICATE,
    VERDICT_SPECIALIZATION,
    VERDICT_UNDERDETERMINED,
    page_from_text,
    record_comparison,
)
from athenaeum.pending_merges import render_block
from athenaeum.recompare import (
    MAX_PAIRS_PER_PROPOSAL,
    ROUTE_HUMAN,
    ROUTE_LEDGER,
    ProposalRecompare,
    aggregate_verdict,
    can_auto_apply,
    identify_pii_hazards,
    recompare_pending_merges,
    resolve_source_path,
)
from athenaeum.storage import StorageFacade, facade_for
from athenaeum.storage.runlock import RunLock


def _wiki_store(wiki: Path) -> StorageFacade:
    """The store of the knowledge root that holds *wiki* (athenaeum#3919)."""
    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _fake_client(payload_json: str) -> MagicMock:
    """Mirror :func:`tests.test_comparator._fake_client`'s Anthropic SDK shape."""
    client = MagicMock()
    client.messages.create.return_value.content = [MagicMock(text=payload_json)]
    return client


def _content_payload(relation: str) -> str:
    return json.dumps(
        {
            "content_relation": relation,
            "conflicting_passages": ["a says x", "b says y"] if relation == "conflicting" else [],
            "predicate_a": "what a answers",
            "predicate_b": "what b answers",
            "rationale": "test rationale",
        }
    )


def _write_page(
    wiki_root: Path,
    page_id: str,
    *,
    body: str = "some claim text",
    pii: bool | None = None,
    extra: str = "",
) -> Path:
    lines = ["---", f"name: {page_id}", 'recorded_at: "2026-01-01T00:00:00+00:00"']
    if pii is not None:
        lines.append(f"pii: {'true' if pii else 'false'}")
    if extra:
        lines.append(extra)
    lines += ["---", "", body, ""]
    path = wiki_root / f"{page_id}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _write_queue(wiki_root: Path, blocks: list[str]) -> Path:
    path = wiki_root / "_pending_merges.md"
    path.write_text("# Pending Merges\n\n---\n\n" + "\n".join(blocks), encoding="utf-8")
    return path


def _block(name: str, sources: list[Path], *, confidence: float = 0.80) -> str:
    return render_block(
        merge_target_name=name,
        sources=[str(p) for p in sources],
        rationale="test cluster",
        draft_merged_body="## From `wiki/a.md`\n\nstapled\n",
        confidence=confidence,
        created_at="2026-08-01",
    )


@pytest.fixture
def wiki_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Its own knowledge root, apart from ``tmp_path``: the tests keep their machine-local
    # caches under ``tmp_path``, and an open store refuses a cache inside its root.
    root = tmp_path_factory.mktemp("kr") / "wiki"
    root.mkdir()
    return root


class TestPiiHazardGuard:
    """athenaeum#715: the PII-hazard proposals must never be approved — not by
    this re-run, not by auto-apply, not by agent triage."""

    def test_frontmatter_pii_flag_is_identified_before_comparison(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a", pii=True)
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])
        client = _fake_client(_content_payload("equivalent"))

        result = recompare_pending_merges(_wiki_store(wiki_root), client=client)

        assert result.pii_hazard_ids == [result.proposals[0].proposal_id]
        assert result.proposals[0].route == ROUTE_HUMAN
        # Identified BEFORE the comparison: no LLM call was spent on it.
        assert client.messages.create.call_count == 0

    def test_inline_email_in_body_is_a_hazard(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a", body="reach them at person@example.com")
        b = _write_page(wiki_root, "b")
        reasons = identify_pii_hazards([a, b])
        assert any("inline email" in r for r in reasons)

    def test_inline_phone_in_body_is_a_hazard(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a", body="call +1 415 555 0199 to confirm")
        b = _write_page(wiki_root, "b")
        reasons = identify_pii_hazards([a, b])
        assert any("inline phone" in r for r in reasons)

    def test_clean_pair_is_not_a_hazard(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        assert identify_pii_hazards([a, b]) == []

    def test_allowlisted_email_is_not_a_hazard(self, wiki_root: Path) -> None:
        # Issue athenaeum#2006: an operator-adjudicated address must not flood the
        # hazard route just because it is email/phone-shaped.
        a = _write_page(wiki_root, "a", body="service account svc@example.com")
        b = _write_page(wiki_root, "b")
        reasons = identify_pii_hazards(
            [a, b], allowlist={"svc@example.com": "service account, not a person"}
        )
        assert reasons == []

    def test_non_allowlisted_email_still_a_hazard_alongside_allowlisted(
        self, wiki_root: Path
    ) -> None:
        # The allowlist narrows the finding, it does not blank it out wholesale.
        a = _write_page(
            wiki_root, "a", body="service account svc@example.com, contact alice@example.com"
        )
        b = _write_page(wiki_root, "b")
        reasons = identify_pii_hazards(
            [a, b], allowlist={"svc@example.com": "service account, not a person"}
        )
        assert any("1 inline email" in r for r in reasons)

    def test_pattern_allowlist_entry_is_not_a_hazard(self, wiki_root: Path) -> None:
        # Issue athenaeum#2042 (follow-up to athenaeum#2007): a domain-level
        # `pattern` entry must adjudicate a matching inline address exactly
        # like an exact-`value` entry does -- identify_pii_hazards() must not
        # silently drop pattern entries the way the pre-athenaeum#2042 code did.
        from athenaeum.pii import PiiAllowlistEntry

        a = _write_page(wiki_root, "a", body="reach the test fixture at tk@example.invalid")
        b = _write_page(wiki_root, "b")
        entries = [
            PiiAllowlistEntry(
                pattern=r"[a-z]+@example\.invalid",
                reason="synthetic placeholder domain, not a person",
            )
        ]

        reasons = identify_pii_hazards([a, b], allowlist=entries)

        assert reasons == []

    def test_pattern_allowlist_entry_narrows_but_does_not_blank_other_hazards(
        self, wiki_root: Path
    ) -> None:
        from athenaeum.pii import PiiAllowlistEntry

        a = _write_page(
            wiki_root,
            "a",
            body="placeholder tk@example.invalid, contact alice@example.com",
        )
        b = _write_page(wiki_root, "b")
        entries = [
            PiiAllowlistEntry(
                pattern=r"[a-z]+@example\.invalid",
                reason="synthetic placeholder domain, not a person",
            )
        ]

        reasons = identify_pii_hazards([a, b], allowlist=entries)

        assert any("1 inline email" in r for r in reasons)

    def test_recompare_pending_merges_consults_a_pattern_entry_in_the_yaml_allowlist(
        self, wiki_root: Path
    ) -> None:
        # End-to-end through recompare_pending_merges, mirroring
        # test_recompare_pending_merges_consults_the_wiki_root_allowlist but
        # with a `pattern` entry instead of an exact `value` one.
        a = _write_page(wiki_root, "a", body="placeholder contact tk@example.invalid")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])
        (wiki_root / "_pii-allowlist.yml").write_text(
            "- pattern: '[a-z]+@example\\.invalid'\n"
            "  reason: synthetic placeholder domain, not a person\n",
            encoding="utf-8",
        )
        client = _fake_client(_content_payload("equivalent"))

        result = recompare_pending_merges(_wiki_store(wiki_root), client=client)

        assert result.pii_hazard_ids == []
        assert result.proposals[0].route == ROUTE_LEDGER

    def test_recompare_pending_merges_consults_the_wiki_root_allowlist(
        self, wiki_root: Path
    ) -> None:
        # End-to-end through recompare_pending_merges: the allowlist is loaded
        # from wiki_root/_pii-allowlist.yml, the same conventional path
        # lint-pii/migrate-pii read, with no caller-supplied path.
        a = _write_page(wiki_root, "a", body="service account svc@example.com")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])
        (wiki_root / "_pii-allowlist.yml").write_text(
            "- value: svc@example.com\n  reason: service account, not a person\n",
            encoding="utf-8",
        )
        client = _fake_client(_content_payload("equivalent"))

        result = recompare_pending_merges(_wiki_store(wiki_root), client=client)

        assert result.pii_hazard_ids == []
        assert result.proposals[0].route == ROUTE_LEDGER

    def test_recompare_pending_merges_consults_the_sticky_not_pii_ledger(
        self, wiki_root: Path
    ) -> None:
        # Issue athenaeum#689 AC3/AC4: a sticky "not PII" verdict in the
        # athenaeum#712 ledger (no YAML allowlist entry at all) suppresses the hazard
        # route, exactly like test_recompare_pending_merges_consults_the_
        # wiki_root_allowlist above does for the YAML allowlist.
        from athenaeum.pii_classification_decision import CLASS_NOT_PII_TEST_ACCOUNT
        from athenaeum.pii_verdicts import record_not_pii

        a = _write_page(wiki_root, "a", body="service account svc@example.com")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        with RunLock(wiki_root.parent) as lock:
            record_not_pii(
                _wiki_store(wiki_root),
                page_id="auto-example-a",
                value="svc@example.com",
                verdict_class=CLASS_NOT_PII_TEST_ACCOUNT,
                decided_by="human:test",
                lock=lock,
            )

        client = _fake_client(_content_payload("equivalent"))
        result = recompare_pending_merges(_wiki_store(wiki_root), client=client)

        assert result.pii_hazard_ids == []
        assert result.proposals[0].route == ROUTE_LEDGER

    def test_a_duplicate_verdict_on_a_hazard_still_cannot_auto_apply(self) -> None:
        # The literal athenaeum#715 sentence: "If the re-run's verdict for either
        # is `duplicate`, it still routes to a human."
        hazard = ProposalRecompare(
            proposal_id="p1",
            merge_target_name="hazard",
            sources=["a.md", "b.md"],
            pii_hazard=True,
            pii_hazard_reasons=["a.md: pii: frontmatter flag"],
            pair_verdicts={"a|b": VERDICT_DUPLICATE},
            aggregate=VERDICT_DUPLICATE,
            route=ROUTE_HUMAN,
            stored_confidence=0.92,
        )
        assert can_auto_apply(hazard) is False

    def test_no_proposal_of_any_kind_can_auto_apply(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )
        assert all(not can_auto_apply(p) for p in result.proposals)


class TestNeverMutatesTheQueue:
    """athenaeum#715: "do not approve, reject, or archive any of them by hand."
    This command's --apply writes to the LEDGER only."""

    def test_dry_run_leaves_the_sidecar_byte_identical(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        path = _write_queue(wiki_root, [_block("clean", [a, b])])
        before = path.read_bytes()
        recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )
        assert path.read_bytes() == before

    def test_apply_leaves_the_sidecar_byte_identical(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        path = _write_queue(wiki_root, [_block("clean", [a, b])])
        before = path.read_bytes()
        lock = RunLock(wiki_root)
        with lock:
            recompare_pending_merges(
                _wiki_store(wiki_root),
                client=_fake_client(_content_payload("equivalent")),
                apply=True,
                lock=lock,
            )
        assert path.read_bytes() == before

    def test_dry_run_writes_no_ledger(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )
        assert not (wiki_root / "_verdicts").exists()

    def test_apply_without_a_lock_raises_rather_than_half_running(self, wiki_root: Path) -> None:
        _write_queue(wiki_root, [])
        with pytest.raises(ValueError, match="RunLock"):
            recompare_pending_merges(_wiki_store(wiki_root), client=None, apply=True)


class TestApplyWritesTheLedger:
    def test_apply_records_a_verdict_per_pair(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        lock = RunLock(wiki_root)
        with lock:
            result = recompare_pending_merges(
                _wiki_store(wiki_root),
                client=_fake_client(_content_payload("equivalent")),
                apply=True,
                lock=lock,
            )
        assert result.applied is True
        assert result.compared == 1
        assert (wiki_root / "_verdicts").is_dir()
        assert list(result.proposals[0].pair_verdicts.values()) == [VERDICT_DUPLICATE]

    def test_a_fresh_pair_is_not_recompared(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        lock = RunLock(wiki_root)
        with lock:
            recompare_pending_merges(
                _wiki_store(wiki_root),
                client=_fake_client(_content_payload("equivalent")),
                apply=True,
                lock=lock,
            )
            second = recompare_pending_merges(
                _wiki_store(wiki_root),
                client=_fake_client(_content_payload("equivalent")),
                apply=True,
                lock=lock,
            )
        assert second.skipped_fresh == 1
        assert second.compared == 0


class TestPairsLeftForTheWikiPass:
    """athenaeum#4226: ``--apply`` neither re-asks nor counts them as compared."""

    def _twice(self, wiki_root: Path, first: str, *, rewrite: bool, times: int = 1) -> tuple:
        a = _write_page(wiki_root, "a", extra="subject: locks")
        b = _write_page(wiki_root, "b", extra="subject: locks")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        client = _fake_client(first)
        with RunLock(wiki_root) as lock:
            for _ in range(times):
                recompare_pending_merges(
                    _wiki_store(wiki_root), client=client, apply=True, lock=lock
                )
            if rewrite:
                _write_page(wiki_root, "a", body="another claim", extra="subject: locks")
            calls = client.messages.create.call_count
            result = recompare_pending_merges(
                _wiki_store(wiki_root), client=client, apply=True, lock=lock
            )
        return result, client.messages.create.call_count - calls

    def test_a_rewritten_distinct_pair_waits(self, wiki_root: Path) -> None:
        result, calls = self._twice(wiki_root, _content_payload("compatible"), rewrite=True)
        assert (result.skipped_waiting, result.compared, calls) == (1, 0, 0)

    def test_the_second_try_of_an_unshown_conflict_waits(self, wiki_root: Path) -> None:
        result, calls = self._twice(wiki_root, _content_payload("conflicting"), rewrite=False)
        assert (result.skipped_waiting, result.compared, calls) == (1, 0, 0)


    def test_a_twice_unstated_pair_is_counted_apart(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a", extra="subject: locks")
        b = _write_page(wiki_root, "b", extra="subject: locks")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        client = _fake_client(
            json.dumps({"content_relation": "conflicting", "why_incompatible": ""})
        )
        pages = [page_from_text(p.stem, p.read_text(encoding="utf-8")) for p in (a, b)]
        with RunLock(wiki_root) as lock:
            for _ in range(2):
                record_comparison(_wiki_store(wiki_root), *pages, client=client, lock=lock)
            result = recompare_pending_merges(
                _wiki_store(wiki_root), client=client, apply=True, lock=lock
            )
        assert (result.skipped_unstated, result.compared) == (1, 0)
        assert client.messages.create.call_count == 2


class TestApplyHeartbeatsTheLock:
    """Issue athenaeum#1230: an --apply recompare over a backlog is an
    unbounded, per-pair LLM classify loop that already receives the caller's
    RunLock (for the verdict-ledger single-appender contract) but never
    refreshed it — the same latent gap as the ingest path. It must tick the
    lock's heartbeat as it advances through the unresolved-proposal loop.
    """

    def test_apply_calls_lock_heartbeat(
        self, wiki_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        lock = RunLock(wiki_root)
        with lock:
            calls = {"n": 0}
            real_heartbeat = lock.heartbeat

            def counting_heartbeat() -> None:
                calls["n"] += 1
                real_heartbeat()

            monkeypatch.setattr(lock, "heartbeat", counting_heartbeat)
            recompare_pending_merges(
                _wiki_store(wiki_root),
                client=_fake_client(_content_payload("equivalent")),
                apply=True,
                lock=lock,
            )
        assert calls["n"] >= 1

    def test_dry_run_does_not_require_or_touch_a_lock(self, wiki_root: Path) -> None:
        # apply=False never took a lock before athenaeum#1230 and must not start
        # requiring one now -- the heartbeat tick is gated on `apply`.
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )
        assert result.applied is False


class TestAggregateVerdict:
    """The documented, deterministic cluster reduction."""

    def test_any_contradiction_wins(self) -> None:
        assert (
            aggregate_verdict({"1": VERDICT_DUPLICATE, "2": VERDICT_CONTRADICTION})
            == VERDICT_CONTRADICTION
        )

    def test_underdetermined_beats_duplicate(self) -> None:
        assert (
            aggregate_verdict({"1": VERDICT_DUPLICATE, "2": VERDICT_UNDERDETERMINED})
            == VERDICT_UNDERDETERMINED
        )

    def test_all_duplicate_is_duplicate(self) -> None:
        assert (
            aggregate_verdict({"1": VERDICT_DUPLICATE, "2": VERDICT_DUPLICATE}) == VERDICT_DUPLICATE
        )

    def test_specialization_is_reported_not_folded(self) -> None:
        assert (
            aggregate_verdict({"1": VERDICT_DISTINCT, "2": VERDICT_SPECIALIZATION})
            == VERDICT_SPECIALIZATION
        )

    def test_all_distinct_is_distinct(self) -> None:
        assert aggregate_verdict({"1": VERDICT_DISTINCT, "2": VERDICT_DISTINCT}) == VERDICT_DISTINCT

    def test_no_decided_pair_is_none(self) -> None:
        assert aggregate_verdict({"1": None, "2": None}) is None

    def test_a_mixed_cluster_is_underdetermined_not_flattened(self) -> None:
        # athenaeum#658 D1's over-clustering failure: partly duplicative needs a
        # human to split it, not a verdict that flattens it.
        assert (
            aggregate_verdict({"1": VERDICT_DUPLICATE, "2": VERDICT_DISTINCT})
            == VERDICT_UNDERDETERMINED
        )

    def test_undecided_pairs_do_not_veto_a_decided_cluster(self) -> None:
        assert aggregate_verdict({"1": VERDICT_DUPLICATE, "2": None}) == VERDICT_DUPLICATE


class TestSourceResolution:
    def test_an_absolute_path_from_another_machine_falls_back_to_basename(
        self, wiki_root: Path
    ) -> None:
        _write_page(wiki_root, "a")
        # An absolute path recorded by whichever machine wrote the block --
        # deliberately NOT a real home-directory shape, so public-safe-lint
        # does not read the fixture as a leaked local path.
        resolved = resolve_source_path("/other-machine/knowledge/wiki/a.md", _wiki_store(wiki_root))
        assert resolved == wiki_root / "a.md"

    def test_a_missing_source_resolves_to_none(self, wiki_root: Path) -> None:
        assert resolve_source_path("/nowhere/gone.md", _wiki_store(wiki_root)) is None

    def test_a_missing_source_is_counted_not_guessed(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        _write_queue(wiki_root, [_block("half", [a, wiki_root / "gone.md"])])
        result = recompare_pending_merges(_wiki_store(wiki_root), client=None)
        assert result.skipped_missing_source == 1
        assert any("source not found" in n for n in result.proposals[0].notes)
        assert result.proposals[0].aggregate is None


class TestNoSilentTruncation:
    def test_pairs_past_the_cap_are_counted_in_notes(self, wiki_root: Path) -> None:
        pages = [_write_page(wiki_root, f"p{i}") for i in range(12)]
        _write_queue(wiki_root, [_block("big", pages)])
        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("compatible"))
        )
        total_pairs = 12 * 11 // 2
        assert total_pairs > MAX_PAIRS_PER_PROPOSAL
        assert len(result.proposals[0].pair_verdicts) == MAX_PAIRS_PER_PROPOSAL
        assert any("skipped over the" in n for n in result.proposals[0].notes)


class TestConfidenceIsReportedNeverUsed:
    """athenaeum#715: "Similarity is never a verdict input and never a confidence.\""""

    def test_stored_confidence_is_reported_alongside_the_verdict(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b], confidence=0.23)])
        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )
        assert result.proposals[0].stored_confidence == pytest.approx(0.23)

    def test_a_low_stored_confidence_does_not_change_the_verdict(self, wiki_root: Path) -> None:
        verdicts = []
        for idx, confidence in enumerate((0.01, 0.99)):
            root = wiki_root.parent / f"run{idx}" / "wiki"
            root.mkdir(parents=True)
            a = _write_page(root, "a")
            b = _write_page(root, "b")
            _write_queue(root, [_block("clean", [a, b], confidence=confidence)])
            result = recompare_pending_merges(
                _wiki_store(root), client=_fake_client(_content_payload("equivalent"))
            )
            verdicts.append(result.proposals[0].aggregate)
        assert verdicts[0] == verdicts[1] == VERDICT_DUPLICATE


class TestLimitAndRouting:
    def test_limit_truncates_the_run(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        c = _write_page(wiki_root, "c")
        _write_queue(wiki_root, [_block("one", [a, b]), _block("two", [b, c])])
        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("compatible")), limit=1
        )
        assert result.total == 1

    def test_a_clean_proposal_routes_to_the_ledger(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("clean", [a, b])])
        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("compatible"))
        )
        assert result.proposals[0].route == ROUTE_LEDGER


# ---------------------------------------------------------------------------
# Maya PII-hazard classifier shadow mode (issue athenaeum#2063)
# ---------------------------------------------------------------------------


class _FakeRecompareScorer:
    def __init__(self, *args, **kwargs) -> None:
        self.last_load_secs = 0.0

    def score(self, question: str, texts):
        return [0.0 for _ in texts]


class TestRecompareModeNoneGolden:
    """AC1 golden: mode "none" recompare results are byte-identical."""

    def test_byte_identical_hazard_result(
        self, wiki_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE", raising=False)
        a = _write_page(wiki_root, "a", body="contact liam@example.com for details")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        assert len(result.pii_hazard_ids) == 1
        proposal = result.proposals[0]
        assert proposal.route == ROUTE_HUMAN
        assert proposal.pair_verdicts == {}

    def test_mode_none_writes_no_ledger(
        self, wiki_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        monkeypatch.delenv("ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE", raising=False)
        monkeypatch.setattr(
            "athenaeum.pii_hazard_classifier.SubprocessYesNoScorer",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("mode=none must never construct a real scorer")
            ),
        )
        a = _write_page(wiki_root, "a", body="contact liam@example.com for details")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        assert not cache_dir.exists()


class TestRecompareShadowMode:
    def test_shadow_scores_the_hazard_token_once_and_never_changes_the_route(
        self, wiki_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache_dir = tmp_path / "cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        monkeypatch.setenv("ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE", "shadow")
        monkeypatch.setenv("ATHENAEUM_MAYA_WEIGHTS_PATH", str(tmp_path))
        monkeypatch.setenv("ATHENAEUM_MAYA_PYTHON", __import__("sys").executable)
        monkeypatch.setattr(
            "athenaeum.pii_hazard_classifier.SubprocessYesNoScorer", _FakeRecompareScorer
        )

        a = _write_page(wiki_root, "a", body="contact mia@example.com for details")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        assert len(result.pii_hazard_ids) == 1
        assert result.proposals[0].route == ROUTE_HUMAN
        assert result.proposals[0].pair_verdicts == {}

        ledger_dir = cache_dir / "pii_hazard_shadow"
        rows = [
            __import__("json").loads(line)
            for p in ledger_dir.glob("*.jsonl")
            for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        token_rows = [r for r in rows if r["kind"] == "token"]
        assert len(token_rows) == 1
        assert token_rows[0]["surface"] == "recompare"
        assert token_rows[0]["recognizer"] == "email"

    def test_identify_pii_hazards_without_collector_is_unchanged(self, wiki_root: Path) -> None:
        a = _write_page(wiki_root, "a", body="contact nina@example.com for details")
        reasons = identify_pii_hazards([a])
        assert any("inline email" in r for r in reasons)


class TestAthenaeum2080Reopen:
    """athenaeum#2080 AC2 plumbing: a stale prose-scope ``distinct`` is re-run."""

    def test_legacy_prose_scope_distinct_is_reopened_and_counted(self, wiki_root: Path) -> None:
        from athenaeum.comparator import LEGACY_COMPARATOR_VERSION_GATE1
        from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry

        extra_a = 'claimed_scope: "intake loop for job-hunt; classifies digests"'
        extra_b = 'claimed_scope: "triage of recruiter threads for the pipeline"'
        a = _write_page(wiki_root, "a", extra=extra_a)
        b = _write_page(wiki_root, "b", extra=extra_b)
        _write_queue(wiki_root, [_block("clean", [a, b])])
        lock = RunLock(wiki_root)
        with lock:
            append_verdict(
                _wiki_store(wiki_root),
                build_verdict_entry(
                    "a",
                    "b",
                    VERDICT_DISTINCT,
                    basis=Basis(comparator_version=LEGACY_COMPARATOR_VERSION_GATE1),
                    separator=["scope"],
                    at="2026-01-01T00:00:00+00:00",
                    decided_by="comparator",
                ),
                lock=lock,
            )
            result = recompare_pending_merges(
                _wiki_store(wiki_root),
                client=_fake_client(_content_payload("equivalent")),
                apply=True,
                lock=lock,
            )
        assert result.skipped_fresh == 0
        assert result.compared == 1
        assert result.reopened_legacy_scope == 1
        assert list(result.proposals[0].pair_verdicts.values()) == [VERDICT_DUPLICATE]

    def test_lookup_pair_same_day_tie_prefers_last_appended(self, wiki_root: Path) -> None:
        """Review fix: ``at`` is date-only, so a same-day re-decision must win."""
        from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry, lookup_pair

        lock = RunLock(wiki_root)
        with lock:
            for verdict in (VERDICT_DISTINCT, VERDICT_DUPLICATE):
                append_verdict(
                    _wiki_store(wiki_root),
                    build_verdict_entry(
                        "a",
                        "b",
                        verdict,
                        basis=Basis(),
                        at="2026-01-01",
                        decided_by="comparator",
                    ),
                    lock=lock,
                )
            entry = lookup_pair(_wiki_store(wiki_root), "a+b")
        assert entry is not None and entry.verdict == VERDICT_DUPLICATE


# ---------------------------------------------------------------------------
# Maya PII-hazard classifier prefilter mode (issue athenaeum#2064)
# ---------------------------------------------------------------------------

#: A bare identifier-shaped phone candidate; see
#: ``athenaeum.pii_hazard_classifier._CLEARABLE_PHONE_SHAPE_RE``.
_CLEARABLE_PHONE = "33709806658"

_RECOMPARE_SCORES: dict[str, float] = {}


class _FakeRecompareScoreMapScorer:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.last_load_secs = 0.0

    def score(self, question: str, texts):
        return [_RECOMPARE_SCORES.get(t, 0.99) for t in texts]


def _prefilter_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scores: dict[str, float]
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE", "prefilter")
    monkeypatch.setenv("ATHENAEUM_MAYA_WEIGHTS_PATH", str(tmp_path))
    monkeypatch.setenv("ATHENAEUM_MAYA_PYTHON", __import__("sys").executable)
    monkeypatch.setattr(
        "athenaeum.pii_hazard_classifier.SubprocessYesNoScorer",
        _FakeRecompareScoreMapScorer,
    )
    _RECOMPARE_SCORES.clear()
    _RECOMPARE_SCORES.update(scores)


class TestRecomparePrefilterMode:
    """AC1: prefilter mode is accepted by ``merges recompare`` too.

    Here a cleared token changes the ROUTE -- a proposal whose only hazard
    was an identifier-shaped digit run stops being a hazard and is compared
    and ledgered like any other, which is the whole point of the mode.
    """

    def test_a_phone_below_the_band_stops_being_a_hazard(
        self, wiki_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _prefilter_env(monkeypatch, tmp_path, {_CLEARABLE_PHONE: 0.1})
        a = _write_page(wiki_root, "a", body=f"call {_CLEARABLE_PHONE} now")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        assert result.pii_hazard_ids == []
        assert result.proposals[0].route == ROUTE_LEDGER
        assert result.proposals[0].pair_verdicts  # it was actually compared

    def test_the_same_phone_is_a_hazard_in_mode_none(
        self, wiki_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Positive control for the test above: without it, "not a hazard"
        # could mean the regex never flagged the token at all.
        monkeypatch.delenv("ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE", raising=False)
        a = _write_page(wiki_root, "a", body=f"call {_CLEARABLE_PHONE} now")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        assert len(result.pii_hazard_ids) == 1
        assert result.proposals[0].route == ROUTE_HUMAN

    def test_an_email_below_the_band_stays_a_hazard(
        self, wiki_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # AC2 on this surface: the email axis is never cleared, so the
        # proposal is still routed to a human and never compared.
        _prefilter_env(monkeypatch, tmp_path, {"noreply@example.com": 0.05})
        a = _write_page(wiki_root, "a", body="reach noreply@example.com for details")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        result = recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        assert len(result.pii_hazard_ids) == 1
        assert result.proposals[0].route == ROUTE_HUMAN
        assert result.proposals[0].pair_verdicts == {}

    def test_the_worker_is_launched_at_most_once_per_invocation(
        self, wiki_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The pre-pass must not turn one invocation into one scorer launch
        # per proposal (issue athenaeum#2063's batching contract).
        launches: list[int] = []

        class _CountingScorer(_FakeRecompareScoreMapScorer):
            def __init__(self, *args: object, **kwargs: object) -> None:
                super().__init__(*args, **kwargs)
                launches.append(1)

        _prefilter_env(monkeypatch, tmp_path, {_CLEARABLE_PHONE: 0.1})
        monkeypatch.setattr(
            "athenaeum.pii_hazard_classifier.SubprocessYesNoScorer", _CountingScorer
        )
        a = _write_page(wiki_root, "a", body=f"call {_CLEARABLE_PHONE} now")
        b = _write_page(wiki_root, "b")
        c = _write_page(wiki_root, "c", body="reach noreply@example.com for details")
        d = _write_page(wiki_root, "d")
        _write_queue(wiki_root, [_block("one", [a, b]), _block("two", [c, d])])

        recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        assert launches == [1]

    def test_a_cleared_token_writes_a_recompare_ledger_row(
        self, wiki_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _prefilter_env(monkeypatch, tmp_path, {_CLEARABLE_PHONE: 0.1})
        a = _write_page(wiki_root, "a", body=f"call {_CLEARABLE_PHONE} now")
        b = _write_page(wiki_root, "b")
        _write_queue(wiki_root, [_block("hazard", [a, b])])

        recompare_pending_merges(
            _wiki_store(wiki_root), client=_fake_client(_content_payload("equivalent"))
        )

        rows = [
            json.loads(line)
            for p in (tmp_path / "cache" / "pii_hazard_shadow").glob("*.jsonl")
            for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        token_rows = [r for r in rows if r["kind"] == "token"]
        assert len(token_rows) == 1
        assert token_rows[0]["surface"] == "recompare"
        assert token_rows[0]["mode"] == "prefilter"
        assert token_rows[0]["cleared"] is True

    def test_identify_pii_hazards_with_an_empty_cleared_set_is_unchanged(
        self, wiki_root: Path
    ) -> None:
        a = _write_page(wiki_root, "a", body=f"call {_CLEARABLE_PHONE} now")
        assert identify_pii_hazards([a], cleared_tokens=frozenset()) == identify_pii_hazards([a])
