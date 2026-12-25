# SPDX-License-Identifier: Apache-2.0
"""Tests for :mod:`athenaeum.auto_apply` (issue athenaeum#716, lane 716-D).

Closes the gap lanes A/B/C surfaced and reported honestly: the ``duplicate``
auto-apply path in :mod:`athenaeum.verdict_effects` computed an
AUTHORIZATION (gate on + a fresh verdict basis) but never executed a fold —
:func:`athenaeum.auto_apply.enact_verdict_effect` is the composition layer
that actually performs the write, through :mod:`athenaeum.pending_merges`'s
real fold machinery, without either module importing the other.

Six scenarios, one class each, matching the issue's own enumeration:

1. ``TestGateOffNoFoldExecuted`` — the default-off regression test.
2. ``TestGateOnFreshDuplicateFoldExecutes`` — the fold really executes.
3. ``TestGateOnStaleVerdictNoFoldExecuted`` — stale blocks execution, not
   merely authorization.
4. ``TestAlreadyAppliedOperationsStand`` — marking the verdict stale
   afterwards does not un-apply anything.
5. ``TestAutoAppliedFoldIsUnfoldable`` — the round trip that is the whole
   argument for why auto-applying is safe.
6. ``TestNothingOutsideAllowlistReachesExecution`` — only a ``duplicate``
   verdict can ever reach the write path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.auto_apply import AUTO_FOLD_EXECUTED_ACTION, enact_verdict_effect
from athenaeum.comparator import (
    VERDICT_CONTRADICTION,
    VERDICT_DISTINCT,
    VERDICT_DUPLICATE,
    VERDICT_SPECIALIZATION,
    VERDICT_UNDERDETERMINED,
    CompareOutcome,
    page_from_path,
)
from athenaeum.models import is_tombstone, parse_frontmatter, tombstone_target
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.provenance import read_merge_provenance
from athenaeum.request_context import RequestContext
from athenaeum.storage.runlock import RunLock
from athenaeum.unfold import UNFOLD_DIRECT, unfold_page
from athenaeum.verdict_effects import _canonical_side, make_pair_key
from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry, mark_pairs_stale
from tests.conftest import init_git_repo

_AUTO_APPLY_CONFIG = {"librarian": {"reversible_verdict_auto_apply_enabled": True}}


_OPEN_STORES: list[Any] = []


@pytest.fixture(autouse=True)
def _owner() -> Any:
    """Run as the ``cli`` caller; close every store a test opened (athenaeum#3919)."""
    with storage.acting_as(RequestContext.system("cli")):
        yield
        while _OPEN_STORES:
            close = getattr(_OPEN_STORES.pop(), "close", None)
            if callable(close):
                close()


def _write_page(path: Path, *, name: str, body: str, type_: str = "concept") -> None:
    path.write_text(
        f"---\nname: {name}\ntype: {type_}\n---\n{body}", encoding="utf-8"
    )


def _basis(**overrides) -> Basis:
    defaults = dict(
        content_hashes=["hash-a", "hash-b"],
        coords=[],
        coord_origins={},
        registry_epoch=1,
        tree_epoch=1,
        authority_basis="implicit-superuser",
        predicate_instrument=["status", "status"],
        comparator_version="v1.gate2",
    )
    defaults.update(overrides)
    return Basis(**defaults)


def _append_entry(
    store: Any, wiki_root: Path, id_a: str, id_b: str, *, stale: bool = False
) -> None:
    entry = build_verdict_entry(
        id_a, id_b, "duplicate", basis=_basis(), decided_by="comparator"
    )
    if stale:
        import dataclasses

        entry = dataclasses.replace(entry, stale=True, stale_reason="test-induced")
    lock = RunLock(wiki_root)
    lock.acquire()
    try:
        append_verdict(store, entry, lock=lock)
    finally:
        lock.release()


def _setup_pair(tmp_path: Path) -> tuple[Any, Path, Path, Path, Path]:
    """Two equivalent-content pages plus a third page linking to BOTH
    slugs, under a fresh git repo, with the store open over *tmp_path*. Returns
    ``(store, wiki_root, a_path, b_path, linker_path)``."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    a_path = wiki / "alpha.md"
    b_path = wiki / "beta.md"
    linker_path = wiki / "linker.md"
    _write_page(a_path, name="Alpha", body="Shared content about X.\n")
    _write_page(b_path, name="Beta", body="Shared content about X.\n")
    _write_page(linker_path, name="Linker", body="See [[alpha]] and [[beta]].\n")
    init_git_repo(wiki)
    store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
    _OPEN_STORES.append(store)
    return store, wiki, a_path, b_path, linker_path


class TestGateOffNoFoldExecuted:
    """1. gate off + fresh verdict => no fold executed, evidence/queue
    behaviour unchanged (the default-off regression test)."""

    def test_gate_off_falls_back_to_evidence_and_queue(self, tmp_path: Path) -> None:
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=False)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})

        effect = enact_verdict_effect(
            page_a, page_b, outcome, store=store, path_a=a_path, path_b=b_path, config=None
        )

        assert effect.action == "fold-proposal"
        assert effect.details["auto_apply_authorized"] is False
        assert effect.details["auto_apply_reason"] == "auto_apply_disabled"
        assert len(effect.artifacts) == 1  # the fold-evidence file, unchanged
        assert not (wiki / "_pending_merges.md").exists()
        for p in (a_path, b_path):
            meta, _ = parse_frontmatter(p.read_text(encoding="utf-8"))
            assert not is_tombstone(meta)


class TestGateOnFreshDuplicateFoldExecutes:
    """2. gate on + fresh duplicate verdict => the fold really executed."""

    def test_fold_actually_writes_tombstone_aliases_links_and_provenance(
        self, tmp_path: Path
    ) -> None:
        store, wiki, a_path, b_path, linker_path = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=False)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})
        side, _rule, _rows = _canonical_side(page_a, page_b, outcome)
        canonical_path = a_path if side == "a" else b_path
        other_path = b_path if side == "a" else a_path

        effect = enact_verdict_effect(
            page_a,
            page_b,
            outcome,
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
        )

        assert effect.action == AUTO_FOLD_EXECUTED_ACTION
        assert effect.details["auto_apply_authorized"] is True
        assert effect.details["auto_apply_reason"] == "authorized"

        canonical_meta, _ = parse_frontmatter(canonical_path.read_text(encoding="utf-8"))
        other_meta, _ = parse_frontmatter(other_path.read_text(encoding="utf-8"))
        assert not is_tombstone(canonical_meta)  # canonical is live
        assert is_tombstone(other_meta)  # non-canonical is a tombstone
        assert tombstone_target(other_meta) == canonical_path.stem

        # aliases accumulated
        assert other_path.stem in (canonical_meta.get("aliases") or [])

        # inbound links rewritten: linker.md pointed at BOTH slugs; only the
        # folded-away one should now read the canonical slug.
        linker_text = linker_path.read_text(encoding="utf-8")
        assert f"[[{canonical_path.stem}]]" in linker_text
        assert f"[[{other_path.stem}]]" not in linker_text
        assert effect.details["links_rewritten"] == 1

        # provenance record: auto_applied True + the reversal-sufficient fields.
        records = read_merge_provenance(wiki)
        assert len(records) == 1
        record = records[0]
        assert record["auto_applied"] is True
        assert record["canonical_content_hash"]
        assert record["folded_sources"] == [str(other_path)]
        assert record["aliases_added"] == [other_path.stem]


class TestNonSlugCanonicalIsNotFolded:
    """athenaeum#4047: approving a fold whose target name is not the canonical
    page's own file creates a third page."""

    def test_no_page_is_created_and_the_proposal_stays_open(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        a_path, b_path = wiki / "Acme Page.md", wiki / "Beta Page.md"
        _write_page(a_path, name="Alpha", body="Shared content about X.\n")
        _write_page(b_path, name="Beta", body="Shared content about X.\n")
        init_git_repo(wiki)
        store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
        _OPEN_STORES.append(store)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        _append_entry(store, wiki, page_a.id, page_b.id)

        effect = enact_verdict_effect(
            page_a,
            page_b,
            CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={}),
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
        )

        assert effect.action == "noop"
        assert effect.details["auto_apply_authorized"] is True
        assert effect.details["auto_apply_blocked_reason"] == "fold_target_mismatch"
        assert sorted(p.name for p in wiki.glob("*.md") if not p.name.startswith("_")) == [
            "Acme Page.md",
            "Beta Page.md",
        ]
        pending = parse_pending_merges(wiki / "_pending_merges.md")
        assert [pm.resolved for pm in pending] == [False]


class TestGateOnStaleVerdictNoFoldExecuted:
    """3. gate on + stale verdict => no fold executed (the stale-blocks-
    auto-apply path, executed this time, not merely authorized)."""

    def test_stale_verdict_blocks_execution(self, tmp_path: Path) -> None:
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=True)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})

        effect = enact_verdict_effect(
            page_a,
            page_b,
            outcome,
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
        )

        assert effect.action == "fold-proposal"
        assert effect.details["auto_apply_authorized"] is False
        assert effect.details["auto_apply_reason"] == "stale_verdict"
        assert not (wiki / "_pending_merges.md").exists()
        for p in (a_path, b_path):
            meta, _ = parse_frontmatter(p.read_text(encoding="utf-8"))
            assert not is_tombstone(meta)


class TestEffortBudgetBreachBlocksAutoApply:
    """Issue athenaeum#1996 ratchet guard 1: an otherwise-authorized
    duplicate fold (gate on, fresh verdict basis) is refused while the
    decision queue's effort budget is in breach, and authorized again once
    it clears -- both directions, against the SAME pair/ledger state, so
    only ``effort_budget_breach`` itself can explain the different
    outcome."""

    def test_breach_refuses_then_clearing_reauthorizes(self, tmp_path: Path) -> None:
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=False)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})

        # Breach reported: refused even though gate is on and the verdict
        # basis is fresh -- the SAME preconditions
        # TestGateOnFreshDuplicateFoldExecutes authorizes under.
        refused = enact_verdict_effect(
            page_a,
            page_b,
            outcome,
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
            effort_budget_breach=True,
        )
        assert refused.action == "fold-proposal"
        assert refused.details["auto_apply_authorized"] is False
        assert refused.details["auto_apply_reason"] == "effort_budget_breach"
        assert not (wiki / "_pending_merges.md").exists()
        for p in (a_path, b_path):
            meta, _ = parse_frontmatter(p.read_text(encoding="utf-8"))
            assert not is_tombstone(meta)

        # Breach clears: nothing else about the pair/ledger changed (the
        # refused call above wrote no fold), so this call is authorized and
        # the fold really executes.
        side, _rule, _rows = _canonical_side(page_a, page_b, outcome)
        other_path = b_path if side == "a" else a_path

        cleared = enact_verdict_effect(
            page_a,
            page_b,
            outcome,
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
            effort_budget_breach=False,
        )
        assert cleared.action == AUTO_FOLD_EXECUTED_ACTION
        assert cleared.details["auto_apply_authorized"] is True
        assert cleared.details["auto_apply_reason"] == "authorized"
        other_meta, _ = parse_frontmatter(other_path.read_text(encoding="utf-8"))
        assert is_tombstone(other_meta)


class TestAlreadyAppliedOperationsStand:
    """4. gate on, fold applied, THEN the verdict is marked stale =>
    the tombstone and the canonical are unchanged (operations already
    applied stand)."""

    def test_marking_stale_after_the_fold_does_not_unfold_anything(
        self, tmp_path: Path
    ) -> None:
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=False)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})
        side, _rule, _rows = _canonical_side(page_a, page_b, outcome)
        canonical_path = a_path if side == "a" else b_path
        other_path = b_path if side == "a" else a_path

        effect = enact_verdict_effect(
            page_a,
            page_b,
            outcome,
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
        )
        assert effect.action == AUTO_FOLD_EXECUTED_ACTION
        canonical_before = canonical_path.read_text(encoding="utf-8")
        other_before = other_path.read_text(encoding="utf-8")

        pair_key = "|".join(sorted(("alpha", "beta")))
        lock = RunLock(wiki)
        lock.acquire()
        try:
            mark_pairs_stale(store, {pair_key: "test-induced-after-fold"}, lock=lock)
        finally:
            lock.release()

        assert canonical_path.read_text(encoding="utf-8") == canonical_before
        assert other_path.read_text(encoding="utf-8") == other_before
        other_meta, _ = parse_frontmatter(other_path.read_text(encoding="utf-8"))
        assert is_tombstone(other_meta)  # still a tombstone, not un-folded


class TestAutoAppliedFoldIsUnfoldable:
    """5. the round trip: an auto-applied fold is unfoldable by
    ``athenaeum.unfold`` directly, since the canonical is untouched since
    the fold -- the whole argument for why auto-applying is safe."""

    def test_unfold_page_restores_the_tombstone_directly(self, tmp_path: Path) -> None:
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=False)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})
        side, _rule, _rows = _canonical_side(page_a, page_b, outcome)
        other_path = b_path if side == "a" else a_path

        effect = enact_verdict_effect(
            page_a,
            page_b,
            outcome,
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
        )
        assert effect.action == AUTO_FOLD_EXECUTED_ACTION

        result = unfold_page(other_path, store=store)

        assert result.action == UNFOLD_DIRECT
        restored_meta, _ = parse_frontmatter(other_path.read_text(encoding="utf-8"))
        assert not is_tombstone(restored_meta)


class TestNothingOutsideAllowlistReachesExecution:
    """6. nothing outside AUTO_APPLY_OPERATIONS can reach the execution
    path -- every non-``duplicate`` verdict, even with the gate on and a
    fresh ``duplicate`` ledger entry sitting for the exact same pair, must
    never fold anything."""

    def test_non_duplicate_verdicts_never_fold(self, tmp_path: Path) -> None:
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=False)
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)

        non_duplicate_outcomes = [
            CompareOutcome(verdict=VERDICT_DISTINCT, separator=["scope"]),
            CompareOutcome(verdict=VERDICT_UNDERDETERMINED, missing=["scope"]),
            CompareOutcome(verdict=VERDICT_CONTRADICTION),
            CompareOutcome(verdict=VERDICT_SPECIALIZATION, separator=["scope"], specific_side="a"),
        ]
        for outcome in non_duplicate_outcomes:
            effect = enact_verdict_effect(
                page_a,
                page_b,
                outcome,
                store=store,
                path_a=a_path,
                path_b=b_path,
                config=_AUTO_APPLY_CONFIG,
            )
            assert effect.action != AUTO_FOLD_EXECUTED_ACTION
            assert "folded_sources" not in effect.details

        assert not (wiki / "_pending_merges.md").exists()
        for p in (a_path, b_path):
            meta, _ = parse_frontmatter(p.read_text(encoding="utf-8"))
            assert not is_tombstone(meta)


class TestEarlierRulingRationale:
    """Issue athenaeum#2101: ``earlier_ruling`` extends the queued block's
    rationale; omitting it leaves the rationale exactly as before."""

    def _enact(self, tmp_path: Path, **kwargs) -> str:
        tmp_path.mkdir(parents=True, exist_ok=True)
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        _append_entry(store, wiki, "alpha", "beta", stale=False)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})
        enact_verdict_effect(
            page_from_path(a_path),
            page_from_path(b_path),
            outcome,
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
            **kwargs,
        )
        # The executed fold resolves its own block, so read the rationale from
        # the queue file text (resolved blocks stay until archived).
        text = (wiki / "_pending_merges.md").read_text(encoding="utf-8")
        (line,) = [ln for ln in text.splitlines() if ln.startswith("**Rationale**: ")]
        return line.removeprefix("**Rationale**: ")

    def test_default_rationale_is_unchanged(self, tmp_path: Path) -> None:
        (tmp_path / "expected").mkdir()
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path / "expected")
        page_a, page_b = page_from_path(a_path), page_from_path(b_path)
        outcome = CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={})
        _side, rule, _rows = _canonical_side(page_a, page_b, outcome)
        # The literal pre-athenaeum#2101 rationale, byte for byte.
        expected = (
            "athenaeum#716 reversible-verdict auto-apply: duplicate verdict "
            f"{make_pair_key(page_a.id, page_b.id)} authorized by a fresh basis in the issue "
            "athenaeum#712 verdict ledger "
            f"(librarian.reversible_verdict_auto_apply_enabled). {rule}"
        )
        assert self._enact(tmp_path / "default") == expected
        assert self._enact(tmp_path / "empty", earlier_ruling="") == expected

    def test_earlier_ruling_is_appended(self, tmp_path: Path) -> None:
        base = self._enact(tmp_path / "base")
        text = "Earlier ruling on this pair (abc123): rejected; cooldown lapsed."
        assert self._enact(tmp_path / "with", earlier_ruling=text) == f"{base} {text}"


class TestEarlierRulingQuestionItem:
    """Issue athenaeum#2101: with auto-apply OFF (the live default) the
    duplicate lands as a ``_pending_questions.md`` item; ``earlier_ruling``
    reaches its description, and the default leaves it untouched."""

    def _questions(self, tmp_path: Path, **kwargs) -> str:
        tmp_path.mkdir(parents=True, exist_ok=True)
        store, wiki, a_path, b_path, _linker = _setup_pair(tmp_path)
        enact_verdict_effect(
            page_from_path(a_path),
            page_from_path(b_path),
            CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={}),
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=None,
            **kwargs,
        )
        return (wiki / "_pending_questions.md").read_text(encoding="utf-8")

    def test_default_description_has_no_earlier_ruling(self, tmp_path: Path) -> None:
        default = self._questions(tmp_path / "d")
        assert "Approve folding" in default and "Earlier ruling" not in default
        assert "Earlier ruling" not in self._questions(tmp_path / "e", earlier_ruling="")

    def test_earlier_ruling_is_appended_to_the_description(self, tmp_path: Path) -> None:
        sentence = "Earlier ruling on this pair (abc123): rejected; cooldown lapsed."
        text = self._questions(tmp_path, earlier_ruling=sentence)
        assert sentence in text
