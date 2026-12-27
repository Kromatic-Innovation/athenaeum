# SPDX-License-Identifier: Apache-2.0
"""Tests for the five-verdict comparator's storage-side effects (issue athenaeum#715,
phase 2; issue athenaeum#658 D2/D3 regression coverage).

Test-class names map to the acceptance criteria in :mod:`athenaeum.verdict_effects`'s
module docstring, mirroring ``tests/test_comparator.py``'s ``TestACn`` convention
(this module numbers its own criteria ``EFn`` since it is not itself issue
athenaeum#715's numbered AC list). Fully offline: no LLM client anywhere, and
``athenaeum.supersession`` is stubbed via ``monkeypatch.setitem(sys.modules, ...)``
rather than assumed to exist (it is a parallel lane's module).
"""

from __future__ import annotations

import inspect
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import athenaeum.verdict_effects as ve_mod
from athenaeum import storage
from athenaeum.comparator import (
    COEXIST_SEPARATOR,
    VERDICT_CONTRADICTION,
    VERDICT_DISTINCT,
    VERDICT_DUPLICATE,
    VERDICT_SPECIALIZATION,
    VERDICT_UNDERDETERMINED,
    ComparatorPage,
    CompareOutcome,
    page_from_text,
)
from athenaeum.decisions import list_pending_decisions
from athenaeum.models import parse_frontmatter
from athenaeum.request_context import RequestContext
from athenaeum.tiers import tier4_escalate
from athenaeum.verdict_effects import (
    COORDINATE_BATCH_PREFIX,
    FOLD_EVIDENCE_DIRNAME,
    EffectResult,
    apply_verdict_effect,
    build_coordinate_request,
    build_fold_evidence,
    member_provenance_for_batch,
    parse_coordinate_batch_members,
    queue_coordinate_batch,
    write_fold_evidence,
    write_refines_declaration,
)
from athenaeum.verdicts import make_pair_key
from tests.store_support import queue_store

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _open_store(root: Path) -> Any:
    """A files-backed store over *root*, beside the ``store`` fixture's (athenaeum#3919).

    Opened inside the fixture's ``acting_as`` scope, which is still active in the test.
    """
    return storage.open_facade({"storage": {"history": "none"}}, root, create=True)


def _page(
    page_id: str,
    *,
    name: str | None = None,
    claimed_scope: str | None = None,
    valid_from: str | None = None,
    valid_until: str | None = None,
    recorded_at: str | None = "2026-01-01T00:00:00+00:00",
    body: str = "some claim text",
) -> ComparatorPage:
    """Build a :class:`ComparatorPage` — mirrors ``test_comparator.py``'s ``_page``
    fixture, including its convention of YAML-quoting date-ish frontmatter
    values so they round-trip as plain strings, not PyYAML timestamps."""
    lines = ["---", f"name: {name or page_id}"]
    if claimed_scope is not None:
        lines.append(f"claimed_scope: {claimed_scope}")
    if valid_from is not None:
        lines.append(f'valid_from: "{valid_from}"')
    if valid_until is not None:
        lines.append(f'valid_until: "{valid_until}"')
    if recorded_at is not None:
        lines.append(f'recorded_at: "{recorded_at}"')
    lines.append("---")
    text = "\n".join(lines) + "\n" + body + "\n"
    return page_from_text(page_id, text)


def _write_page(path: Path, page: ComparatorPage) -> None:
    path.write_text(page.text, encoding="utf-8")


def _outcome(verdict: str | None, **kwargs: Any) -> CompareOutcome:
    return CompareOutcome(verdict=verdict, **kwargs)


class _FakeSupersessionDecision:
    def __init__(
        self,
        action: str,
        *,
        winner_id: str | None = None,
        loser_id: str | None = None,
        located_passages: list[str] | None = None,
        conditions: list[str] | None = None,
        blocked_by: list[str] | None = None,
        reason: str = "",
        rate_limited: bool = False,
    ) -> None:
        self.action = action
        self.winner_id = winner_id
        self.loser_id = loser_id
        self.located_passages = located_passages or []
        self.conditions = conditions or []
        self.blocked_by = blocked_by or []
        self.reason = reason
        self.rate_limited = rate_limited


def _install_fake_supersession(monkeypatch: pytest.MonkeyPatch, decide: Any) -> None:
    fake_mod = types.ModuleType("athenaeum.supersession")
    fake_mod.decide_supersession = decide  # type: ignore[attr-defined]
    fake_mod.SUPERSESSION_APPLIED = "applied"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "athenaeum.supersession", fake_mod)


def _uninstall_supersession(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import athenaeum.supersession`` raise ImportError.

    Deleting the sys.modules entry is NOT enough once the real module exists
    on disk -- the import machinery simply re-imports it. Binding the name to
    ``None`` is the documented way to make an import of it fail, which is the
    condition this branch's fallback is for.
    """
    monkeypatch.setitem(sys.modules, "athenaeum.supersession", None)


# ---------------------------------------------------------------------------
# EF1 — public API shape: no LLM client, dataclass fields, exports
# ---------------------------------------------------------------------------


class TestEF1PublicAPIShape:
    def test_apply_verdict_effect_signature_has_no_llm_client_param(self) -> None:
        sig = inspect.signature(apply_verdict_effect)
        assert "client" not in sig.parameters
        assert "llm" not in sig.parameters
        assert set(sig.parameters) >= {
            "page_a",
            "page_b",
            "outcome",
            "store",
            "path_a",
            "path_b",
            "config",
            "now",
        }

    def test_effect_result_fields(self) -> None:
        result = EffectResult(verdict=VERDICT_DISTINCT, action="noop")
        assert result.verdict == VERDICT_DISTINCT
        assert result.action == "noop"
        assert result.artifacts == []
        assert result.queued == []
        assert result.details == {}

    def test_effect_result_is_frozen(self) -> None:
        result = EffectResult(verdict=VERDICT_DISTINCT, action="noop")
        with pytest.raises(Exception):
            result.action = "changed"  # type: ignore[misc]

    def test_module_exports_expected_names(self) -> None:
        # issue athenaeum#1680 added the ported-resolver-action names
        # (RESOLVER_* constants + apply_suppress_or_attribute_both_effect /
        # apply_propose_merge_effect) alongside the original five-verdict
        # exports below -- see
        # tests/test_verdict_effects_resolver_actions.py for their coverage.
        # Issue athenaeum#716 added the AUTO_APPLY_* enumeration (the
        # allowlist of operations this module may ever auto-apply) -- see
        # tests/test_verdict_effects_auto_apply.py.
        assert set(ve_mod.__all__) == {
            "AUTO_APPLY_FOLD_ON_DUPLICATE",
            "AUTO_APPLY_OPERATIONS",
            "AUTO_APPLY_SPECIALIZATION_REFINES",
            "AUTO_APPLY_SUPERSESSION_MARKING",
            "CONTRADICTION_STATUS_FLAGGED",
            "FOLD_EVIDENCE_DIRNAME",
            "RESOLVER_ATTRIBUTE_BOTH_ACTION",
            "RESOLVER_AUTO_APPLY_THRESHOLD_PER_ACTION",
            "RESOLVER_DEFAULT_AUTO_APPLY_THRESHOLD",
            "RESOLVER_DESTRUCTIVE_AUTO_APPLY_THRESHOLD",
            "RESOLVER_NEVER_AUTO_APPLY_ACTIONS",
            "RESOLVER_PROPOSE_MERGE_ACTION",
            "RESOLVER_SUPPRESS_ACTION",
            "COORDINATE_BATCH_PREFIX",
            "EffectResult",
            "apply_propose_merge_effect",
            "apply_suppress_or_attribute_both_effect",
            "apply_verdict_effect",
            "build_coordinate_request",
            "build_fold_evidence",
            "fold_canonical_id",
            "member_provenance_for_batch",
            "parse_coordinate_batch_members",
            "queue_coordinate_batch",
            "write_contested_flag",
            "write_fold_evidence",
            "write_refines_declaration",
        }
        for n in ve_mod.__all__:
            assert hasattr(ve_mod, n)

    def test_fold_evidence_dirname_constant(self) -> None:
        assert FOLD_EVIDENCE_DIRNAME == "_fold_evidence"

    def test_unknown_verdict_raises_value_error(self, store: Any) -> None:
        outcome = _outcome("not-a-real-verdict")
        with pytest.raises(ValueError):
            apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)

    def test_none_verdict_raises_value_error_not_silent_noop(self, tmp_path: Path) -> None:
        outcome = _outcome(None, reason="llm-unavailable")
        with pytest.raises(ValueError, match="unavailable"):
            apply_verdict_effect(_page("a"), _page("b"), outcome, store=tmp_path)


# ---------------------------------------------------------------------------
# EF2 — module never imports/uses an LLM backend
# ---------------------------------------------------------------------------


class TestEF2NoLLMBackend:
    def test_module_source_never_mentions_an_llm_backend(self) -> None:
        src = Path(ve_mod.__file__).read_text(encoding="utf-8")
        # Only mentions of these tokens allowed are inside the module
        # docstring's prose explaining the absence — assert the actual
        # import/usage surface is clean by checking no import statement
        # references them.
        for line in src.splitlines():
            stripped = line.strip()
            if stripped.startswith(("import ", "from ")):
                assert "anthropic" not in stripped
                assert "provider" not in stripped
                assert "LLMBackend" not in stripped

    def test_no_client_or_usage_kwarg_anywhere_in_public_api(self) -> None:
        for name in ve_mod.__all__:
            obj = getattr(ve_mod, name)
            if inspect.isfunction(obj):
                params = set(inspect.signature(obj).parameters)
                assert "client" not in params
                assert "usage" not in params


# ---------------------------------------------------------------------------
# EF3 — duplicate: evidence artifact, canonical side rule, no merged body
# ---------------------------------------------------------------------------


class TestEF3DuplicateEvidence:
    def test_build_fold_evidence_never_contains_confidence_or_similarity(self) -> None:
        page_a = _page("alpha", body="The sky is blue. Something else entirely.")
        page_b = _page("beta", body="The sky is blue. A different unrelated line.")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        text = build_fold_evidence(page_a, page_b, outcome)
        low = text.lower()
        assert "confidence" not in low
        assert "similarity" not in low
        assert "cosine" not in low

    def test_build_fold_evidence_states_it_is_not_a_merged_body(self) -> None:
        page_a = _page("alpha", body="claim one")
        page_b = _page("beta", body="claim two")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "not a merged" in text.lower() or "never a merged" in text.lower()
        assert "athenaeum#658" in text
        assert "athenaeum#715" in text

    def test_shared_sentences_appear_side_by_side(self) -> None:
        page_a = _page("alpha", body="The API timeout is 30 seconds. Unrelated line A.")
        page_b = _page("beta", body="Different intro. The API timeout is 30 seconds.")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "The API timeout is 30 seconds." in text
        assert "Side A:" in text
        assert "Side B:" in text

    def test_no_shared_sentences_still_produces_evidence_without_fabricating_overlap(self) -> None:
        page_a = _page("alpha", body="Completely different phrasing about topic one.")
        page_b = _page("beta", body="Totally other wording about the same topic.")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "No structurally-shared sentence" in text

    def test_coordinate_match_table_lists_widened_dimensions(self) -> None:
        page_a = _page("alpha", claimed_scope="engineering", body="x")
        page_b = _page("beta", claimed_scope="engineering", body="x restated")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={"scope": "engineering"})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "scope" in text
        assert "Coordinate match table" in text

    def test_write_fold_evidence_writes_under_fold_evidence_dir(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki_root = tmp_path / "wiki"
        page_a = _page("alpha", body="x")
        page_b = _page("beta", body="y")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        path = write_fold_evidence(page_a, page_b, outcome, store=store)
        pair_key = make_pair_key("alpha", "beta")
        assert path == wiki_root / FOLD_EVIDENCE_DIRNAME / f"{pair_key}.md"
        assert path.is_file()
        assert str(path).startswith(str(wiki_root))


class TestEF4CanonicalSideRule:
    def test_side_with_matching_widened_coordinate_wins(self) -> None:
        # side b's own scope already equals the widened value -> b is canonical.
        page_a = _page("alpha", claimed_scope="eng", recorded_at="2026-02-01T00:00:00+00:00")
        page_b = _page("beta", claimed_scope="eng/backend", recorded_at="2026-01-01T00:00:00+00:00")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={"scope": "eng"})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "**Chosen**: side a (`alpha`)" in text

    def test_tie_breaks_on_earlier_recorded_at(self) -> None:
        page_a = _page("alpha", recorded_at="2026-03-01T00:00:00+00:00")
        page_b = _page("beta", recorded_at="2026-01-01T00:00:00+00:00")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "**Chosen**: side b (`beta`)" in text

    def test_tie_breaks_on_page_id_when_recorded_at_also_ties(self) -> None:
        page_a = _page("alpha", recorded_at="2026-01-01T00:00:00+00:00")
        page_b = _page("beta", recorded_at="2026-01-01T00:00:00+00:00")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "**Chosen**: side a (`alpha`)" in text

    def test_rule_is_documented_in_the_evidence_text(self) -> None:
        page_a = _page("alpha")
        page_b = _page("beta")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        text = build_fold_evidence(page_a, page_b, outcome)
        assert "Rule (structural, not a model-scored value)" in text


class TestEF5DuplicateEffectQueuesProposal(object):
    def test_apply_verdict_effect_writes_evidence_and_queues(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki_root = tmp_path / "wiki"
        page_a = _page("alpha", body="claim one")
        page_b = _page("beta", body="claim one restated")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        result = apply_verdict_effect(page_a, page_b, outcome, store=store)
        assert result.verdict == VERDICT_DUPLICATE
        assert result.action == "fold-proposal"
        assert len(result.artifacts) == 1
        assert Path(result.artifacts[0]).is_file()
        assert result.queued
        assert "canonical_side" in result.details
        questions = wiki_root / "_pending_questions.md"
        assert questions.is_file()
        assert "Approve folding" in questions.read_text(encoding="utf-8")

    def test_question_wording_states_approving_folds_immediately(
        self, tmp_path: Path, store: Any
    ) -> None:
        """Issue athenaeum#2518 AC5: the question text itself must say that
        approving folds the two pages immediately, not that "a human writes
        the actual fold" (the pre-athenaeum#2518 wording, back when nothing
        downstream could ever apply the answer)."""
        wiki_root = tmp_path / "wiki"
        page_a = _page("alpha", body="claim one")
        page_b = _page("beta", body="claim one restated")
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        apply_verdict_effect(page_a, page_b, outcome, store=store)
        text = (wiki_root / "_pending_questions.md").read_text(encoding="utf-8")
        assert "folds the two pages immediately" in text
        assert "a human writes the actual fold" not in text

    def test_duplicate_never_writes_pending_merges_file(self, tmp_path: Path, store: Any) -> None:
        wiki_root = tmp_path / "wiki"
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        apply_verdict_effect(_page("alpha"), _page("beta"), outcome, store=store)
        assert not (wiki_root / "_pending_merges.md").exists()

    def test_duplicate_queue_item_is_visible_in_unified_decisions(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        apply_verdict_effect(_page("alpha"), _page("beta"), outcome, store=store)
        decisions = list_pending_decisions(store)
        assert any(d["type"] == "question" for d in decisions)
        assert all(d["confidence"] is None for d in decisions if d["type"] == "question")


# ---------------------------------------------------------------------------
# EF6 — specialization: refines: written on the specific side only
# ---------------------------------------------------------------------------


class TestEF6SpecializationWritesRefines:
    def test_specific_side_a_gets_refines_naming_general_b(
        self, tmp_path: Path, store: Any
    ) -> None:
        path_a = tmp_path / "alpha.md"
        path_b = tmp_path / "beta.md"
        page_a = _page("alpha", claimed_scope="eng", body="specific claim")
        page_b = _page("beta", claimed_scope="eng/backend", body="general claim")
        _write_page(path_a, page_a)
        _write_page(path_b, page_b)
        outcome = _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side="a")
        result = apply_verdict_effect(
            page_a, page_b, outcome, store=store, path_a=path_a, path_b=path_b
        )
        assert result.action == "refines-written"
        assert result.artifacts == [str(path_a)]
        meta, _body = parse_frontmatter(path_a.read_text(encoding="utf-8"))
        assert meta["refines"] == ["beta"]
        # General side untouched.
        assert path_b.read_text(encoding="utf-8") == page_b.text

    def test_specific_side_b_gets_refines_naming_general_a(
        self, tmp_path: Path, store: Any
    ) -> None:
        path_a = tmp_path / "alpha.md"
        path_b = tmp_path / "beta.md"
        page_a = _page("alpha", body="general claim")
        page_b = _page("beta", body="specific claim")
        _write_page(path_a, page_a)
        _write_page(path_b, page_b)
        outcome = _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side="b")
        result = apply_verdict_effect(
            page_a, page_b, outcome, store=store, path_a=path_a, path_b=path_b
        )
        assert result.action == "refines-written"
        meta, _body = parse_frontmatter(path_b.read_text(encoding="utf-8"))
        assert meta["refines"] == ["alpha"]
        assert path_a.read_text(encoding="utf-8") == page_a.text

    def test_write_refines_declaration_is_idempotent(self, tmp_path: Path) -> None:
        path_a = tmp_path / "alpha.md"
        _write_page(path_a, _page("alpha"))
        write_refines_declaration(path_a, "beta")
        write_refines_declaration(path_a, "beta")
        meta, _body = parse_frontmatter(path_a.read_text(encoding="utf-8"))
        assert meta["refines"] == ["beta"]

    def test_write_refines_declaration_preserves_body(self, tmp_path: Path) -> None:
        path_a = tmp_path / "alpha.md"
        page = _page("alpha", body="the actual claim text\nsecond line")
        _write_page(path_a, page)
        write_refines_declaration(path_a, "beta")
        _meta, body = parse_frontmatter(path_a.read_text(encoding="utf-8"))
        assert "the actual claim text" in body
        assert "second line" in body


class TestEF7SpecializationNoSilentNoop:
    def test_none_specific_side_queues_not_noop(self, tmp_path: Path, store: Any) -> None:
        page_a = _page("alpha")
        page_b = _page("beta")
        outcome = _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side=None)
        result = apply_verdict_effect(page_a, page_b, outcome, store=store)
        assert result.action == "queued"
        assert result.action != "noop"
        assert result.details["reason"] == "no_specific_side_determined"
        assert result.queued

    def test_missing_path_for_specific_side_queues_with_reason(
        self, tmp_path: Path, store: Any
    ) -> None:
        page_a = _page("alpha")
        page_b = _page("beta")
        outcome = _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side="a")
        result = apply_verdict_effect(page_a, page_b, outcome, store=store, path_a=None)
        assert result.action == "queued"
        assert result.details["reason"] == "specific_side_path_missing"
        assert result.details["general_id"] == "beta"

    def test_missing_path_never_raises_and_never_writes_a_page(
        self, tmp_path: Path, store: Any
    ) -> None:
        page_a = _page("alpha")
        page_b = _page("beta")
        outcome = _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side="b")
        result = apply_verdict_effect(page_a, page_b, outcome, store=store, path_b=None)
        assert result.artifacts == []
        assert result.action == "queued"


class TestEF8RefinesReservedForSpecialization:
    """athenaeum#658 D3: `reject`/any other verdict must never write a false
    `refines:`. Every other branch must leave `refines:` entirely untouched."""

    def _run(
        self,
        tmp_path: Path,
        store: Any,
        outcome: CompareOutcome,
        *,
        monkeypatch: pytest.MonkeyPatch | None = None,
    ) -> tuple[EffectResult, Path, Path]:
        path_a = tmp_path / "alpha.md"
        path_b = tmp_path / "beta.md"
        page_a = _page("alpha", body="claim a")
        page_b = _page("beta", body="claim b")
        _write_page(path_a, page_a)
        _write_page(path_b, page_b)
        result = apply_verdict_effect(
            page_a, page_b, outcome, store=store, path_a=path_a, path_b=path_b
        )
        return result, path_a, path_b

    def test_distinct_never_writes_refines(self, tmp_path: Path, store: Any) -> None:
        outcome = _outcome(VERDICT_DISTINCT, separator=["scope"])
        _result, path_a, path_b = self._run(tmp_path, store, outcome)
        assert "refines" not in path_a.read_text(encoding="utf-8")
        assert "refines" not in path_b.read_text(encoding="utf-8")

    def test_underdetermined_never_writes_refines(self, tmp_path: Path, store: Any) -> None:
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        _result, path_a, path_b = self._run(tmp_path, store, outcome)
        assert "refines" not in path_a.read_text(encoding="utf-8")
        assert "refines" not in path_b.read_text(encoding="utf-8")

    def test_duplicate_never_writes_refines(self, tmp_path: Path, store: Any) -> None:
        outcome = _outcome(VERDICT_DUPLICATE, widened_coords={})
        _result, path_a, path_b = self._run(tmp_path, store, outcome)
        assert "refines" not in path_a.read_text(encoding="utf-8")
        assert "refines" not in path_b.read_text(encoding="utf-8")

    def test_contradiction_never_writes_refines(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _uninstall_supersession(monkeypatch)
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        _result, path_a, path_b = self._run(tmp_path, store, outcome)
        assert "refines" not in path_a.read_text(encoding="utf-8")
        assert "refines" not in path_b.read_text(encoding="utf-8")

    def test_only_specialization_ever_calls_write_refines_declaration(self) -> None:
        src = Path(ve_mod.__file__).read_text(encoding="utf-8")
        call_sites = [
            i
            for i, line in enumerate(src.splitlines())
            if "write_refines_declaration(" in line and "def write_refines_declaration" not in line
        ]
        assert len(call_sites) == 1  # only inside _apply_specialization


# ---------------------------------------------------------------------------
# EF9 — distinct: ledger-only breadcrumb, never writes
# ---------------------------------------------------------------------------


class TestEF9Distinct:
    def test_distinct_action_is_noop(self, store: Any) -> None:
        outcome = _outcome(VERDICT_DISTINCT, separator=["scope"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.action == "noop"
        assert result.artifacts == []
        assert result.queued == []

    def test_distinct_breadcrumbs_separator(self, store: Any) -> None:
        outcome = _outcome(VERDICT_DISTINCT, separator=["scope", "valid-time"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.details["separator"] == ["scope", "valid-time"]

    def test_distinct_breadcrumbs_coexist_marker(self, store: Any) -> None:
        outcome = _outcome(VERDICT_DISTINCT, separator=[COEXIST_SEPARATOR])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.details["coexist"] is True
        assert result.details["separator"] == [COEXIST_SEPARATOR]

    def test_distinct_never_touches_either_page(self, tmp_path: Path, store: Any) -> None:
        path_a = tmp_path / "alpha.md"
        path_b = tmp_path / "beta.md"
        page_a = _page("alpha")
        page_b = _page("beta")
        _write_page(path_a, page_a)
        _write_page(path_b, page_b)
        outcome = _outcome(VERDICT_DISTINCT, separator=["scope"])
        apply_verdict_effect(page_a, page_b, outcome, store=store, path_a=path_a, path_b=path_b)
        assert path_a.read_text(encoding="utf-8") == page_a.text
        assert path_b.read_text(encoding="utf-8") == page_b.text

    def test_distinct_never_creates_any_wiki_root_files(self, tmp_path: Path, store: Any) -> None:
        wiki_root = tmp_path / "wiki"
        outcome = _outcome(VERDICT_DISTINCT, separator=["scope"])
        apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert not wiki_root.exists()


# ---------------------------------------------------------------------------
# EF10 — underdetermined: small coordinate request, no bodies, no merge
# ---------------------------------------------------------------------------


class TestEF10UnderdeterminedCoordinateRequest:
    def test_request_names_missing_dimensions(self) -> None:
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope", "valid-time"])
        req = build_coordinate_request(_page("a"), _page("b"), outcome)
        assert req["dimensions"] == ["scope", "valid-time"]
        assert "scope" in req["question"]
        assert "valid-time" in req["question"]

    def test_request_never_embeds_page_bodies(self) -> None:
        page_a = _page("alpha", body="a very long confidential body of claim text")
        page_b = _page("beta", body="another long body that must not leak into the queue")
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        req = build_coordinate_request(page_a, page_b, outcome)
        blob = str(req)
        assert "confidential body" not in blob
        assert "must not leak" not in blob

    def test_request_carries_only_short_id_and_title_per_side(self) -> None:
        page_a = _page("alpha", name="Alpha Page")
        page_b = _page("beta", name="Beta Page")
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        req = build_coordinate_request(page_a, page_b, outcome)
        assert req["sides"]["a"] == {"id": "alpha", "title": "Alpha Page"}
        assert req["sides"]["b"] == {"id": "beta", "title": "Beta Page"}

    def test_apply_verdict_effect_queues_and_never_creates_merge_proposal(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki_root = tmp_path / "wiki"
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.action == "queued"
        assert result.queued
        assert not (wiki_root / "_pending_merges.md").exists()
        assert "conflict" not in result.details

    def test_apply_verdict_effect_sets_no_conflict_flag(self, tmp_path: Path, store: Any) -> None:
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        for key in result.details:
            assert "conflict" not in key

    def test_question_first_line_is_the_small_answerable_question(
        self, tmp_path: Path, store: Any
    ) -> None:
        """Issue athenaeum#1991: a no-sink (batch-of-one) call still produces
        exactly one small, answerable item -- its summary now names the
        batch shape rather than embedding the single pair's own question
        text verbatim, since the SAME code path (``queue_coordinate_batch``)
        renders a batch of any size."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        apply_verdict_effect(_page("alpha"), _page("beta"), outcome, store=store)
        decisions = list_pending_decisions(store)
        assert len(decisions) == 1
        assert "differ by scope" in decisions[0]["summary"]


# ---------------------------------------------------------------------------
# EF10b — athenaeum#1679 §3.2: CompareOutcome.conflict_type threads into the
# EscalationItem written at every queueing branch, falling back to the
# pre-existing hardcoded value when the comparator didn't classify.
# ---------------------------------------------------------------------------


class TestEF10bConflictTypeThreading:
    def test_specialization_no_side_uses_outcome_conflict_type(
        self, tmp_path: Path, store: Any
    ) -> None:
        outcome = _outcome(
            VERDICT_SPECIALIZATION, separator=["scope"], specific_side=None, conflict_type="stance"
        )
        apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        decisions = list_pending_decisions(store)
        assert decisions[0]["payload"]["conflict_type"] == "stance"

    def test_specialization_missing_path_uses_outcome_conflict_type(
        self, tmp_path: Path, store: Any
    ) -> None:
        outcome = _outcome(
            VERDICT_SPECIALIZATION,
            separator=["scope"],
            specific_side="a",
            conflict_type="prescriptive",
        )
        apply_verdict_effect(_page("a"), _page("b"), outcome, store=store, path_a=None)
        decisions = list_pending_decisions(store)
        assert decisions[0]["payload"]["conflict_type"] == "prescriptive"

    def test_underdetermined_uses_outcome_conflict_type(self, tmp_path: Path, store: Any) -> None:
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"], conflict_type="factual")
        apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        decisions = list_pending_decisions(store)
        assert decisions[0]["payload"]["conflict_type"] == "factual"

    def test_contradiction_uses_outcome_conflict_type(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _uninstall_supersession(monkeypatch)
        outcome = _outcome(
            VERDICT_CONTRADICTION,
            conflicting_passages=["p1", "p2"],
            conflict_type="stance",
        )
        apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        decisions = list_pending_decisions(store)
        assert decisions[0]["payload"]["conflict_type"] == "stance"

    def test_unset_conflict_type_falls_back_to_pre_existing_values(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No caller populates ``CompareOutcome.conflict_type`` yet (the field is
        additive, athenaeum#1679 §3.2) -- confirm the four sites keep their
        pre-existing literal so this is a pure addition, not a behavior change."""
        _uninstall_supersession(monkeypatch)

        outcome = _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side=None)
        apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert list_pending_decisions(store)[0]["payload"]["conflict_type"] == "ambiguous"

        store2 = _open_store(tmp_path / "second")
        outcome2 = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        apply_verdict_effect(_page("a"), _page("b"), outcome2, store=store2)
        assert list_pending_decisions(store2)[0]["payload"]["conflict_type"] == "ambiguous"

        store3 = _open_store(tmp_path / "third")
        outcome3 = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        apply_verdict_effect(_page("a"), _page("b"), outcome3, store=store3)
        assert list_pending_decisions(store3)[0]["payload"]["conflict_type"] == "principled"


# ---------------------------------------------------------------------------
# EF11 — contradiction: supersession routing (applied / queue / unavailable)
# ---------------------------------------------------------------------------


class TestEF11ContradictionSupersessionUnavailable:
    def test_missing_supersession_module_falls_back_to_queue(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _uninstall_supersession(monkeypatch)
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["a says X", "b says Y"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.action == "queued"
        assert result.details["supersession_available"] is False
        assert result.queued

    def test_unavailable_queue_carries_located_passages_not_full_bodies(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _uninstall_supersession(monkeypatch)
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        page_a = _page("alpha", body="a" * 5000)
        page_b = _page("beta", body="b" * 5000)
        outcome = _outcome(
            VERDICT_CONTRADICTION,
            conflicting_passages=["short conflict snippet a", "short conflict snippet b"],
        )
        apply_verdict_effect(page_a, page_b, outcome, store=store)
        text = (wiki_root / "_pending_questions.md").read_text(encoding="utf-8")
        assert "short conflict snippet a" in text
        assert "a" * 5000 not in text


class TestEF12ContradictionSupersessionApplied:
    def test_applied_is_recorded_not_enacted_by_this_module(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision = _FakeSupersessionDecision(
            "applied", winner_id="alpha", loser_id="beta", located_passages=["p1"]
        )
        _install_fake_supersession(monkeypatch, lambda *a, **kw: decision)
        wiki_root = tmp_path / "wiki"
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        result = apply_verdict_effect(_page("alpha"), _page("beta"), outcome, store=store)
        assert result.action == "superseded"
        assert result.details["winner_id"] == "alpha"
        assert result.details["loser_id"] == "beta"
        assert result.queued == []
        # This module doesn't itself write any file when supersession applied —
        # enactment is entirely athenaeum.supersession's job.
        assert result.artifacts == []
        assert not wiki_root.exists()

    def test_applied_passes_wiki_root_config_and_now_through(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[dict[str, Any]] = []

        def _decide(
            page_a, page_b, outcome, *, store, config=None, now=None, live_claims=(), location=None
        ):
            calls.append({"store": store, "config": config})
            return _FakeSupersessionDecision("applied", winner_id="a", loser_id="b")

        _install_fake_supersession(monkeypatch, _decide)
        cfg = {"some": "config"}
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p"])
        apply_verdict_effect(_page("a"), _page("b"), outcome, store=store, config=cfg)
        assert calls[0]["store"] is store
        assert calls[0]["config"] == cfg


class TestEF13ContradictionSupersessionQueues:
    def test_queue_action_routes_with_blocked_by(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision = _FakeSupersessionDecision(
            "queue", blocked_by=["needs-human-ratification"], reason="ambiguous winner"
        )
        _install_fake_supersession(monkeypatch, lambda *a, **kw: decision)
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        result = apply_verdict_effect(_page("alpha"), _page("beta"), outcome, store=store)
        assert result.action == "queued"
        assert result.details["blocked_by"] == ["needs-human-ratification"]
        text = (wiki_root / "_pending_questions.md").read_text(encoding="utf-8")
        assert "needs-human-ratification" in text

    def test_rate_limited_flag_recorded(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision = _FakeSupersessionDecision("queue", rate_limited=True)
        _install_fake_supersession(monkeypatch, lambda *a, **kw: decision)
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.details["rate_limited"] is True


# ---------------------------------------------------------------------------
# EF13b — athenaeum#1679 §3.3: contested-page flag + recall header
# ---------------------------------------------------------------------------


class TestEF13bContestedPageFlag:
    def test_constant_matches_merge_module(self) -> None:
        """Local mirror, not an import (merge.py is a parallel lane's file
        tonight) -- pin the two literals equal so drift is caught."""
        from athenaeum.merge import CONTRADICTION_STATUS_FLAGGED as merge_flag

        assert ve_mod.CONTRADICTION_STATUS_FLAGGED == merge_flag == "contradiction-flagged"

    def test_queued_contradiction_writes_both_fields_on_both_pages(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _uninstall_supersession(monkeypatch)
        path_a = tmp_path / "alpha.md"
        path_b = tmp_path / "beta.md"
        page_a = _page("alpha", body="claim a")
        page_b = _page("beta", body="claim b")
        _write_page(path_a, page_a)
        _write_page(path_b, page_b)
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        result = apply_verdict_effect(
            page_a, page_b, outcome, store=store, path_a=path_a, path_b=path_b
        )
        assert result.action == "queued"
        assert sorted(result.details["contested_pages"]) == sorted([str(path_a), str(path_b)])
        for path in (path_a, path_b):
            meta, _body = parse_frontmatter(path.read_text(encoding="utf-8"))
            assert meta["status"] == "contradiction-flagged"
            assert meta["contradictions_detected"] is True

    def test_mcp_server_or_condition_trips_on_either_field_alone(self, tmp_path: Path) -> None:
        """Regression guard for the exact half-the-trigger failure mode the
        issue calls out: writing only one of the two fields would still
        happen to trip THIS particular OR-condition, but a real port must
        write both (see the docstring on write_contested_flag)."""
        status_only = {"status": "contradiction-flagged"}
        flag_only = {"contradictions_detected": True}
        both = {"status": "contradiction-flagged", "contradictions_detected": True}
        for fm in (status_only, flag_only, both):
            status = fm.get("status")
            contested = (isinstance(status, str) and status == "contradiction-flagged") or bool(
                fm.get("contradictions_detected")
            )
            assert contested

    def test_no_paths_supplied_writes_nothing_and_records_empty_list(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _uninstall_supersession(monkeypatch)
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.action == "queued"
        assert result.details["contested_pages"] == []

    def test_superseded_contradiction_does_not_write_contested_flag(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A resolved (superseded) pair is not an open conflict -- confirms
        the existing 'this module writes nothing on applied' contract
        (TestEF12) extends to the new contested-flag write too."""
        decision = _FakeSupersessionDecision(
            "applied", winner_id="alpha", loser_id="beta", located_passages=["p1"]
        )
        _install_fake_supersession(monkeypatch, lambda *a, **kw: decision)
        path_a = tmp_path / "alpha.md"
        path_b = tmp_path / "beta.md"
        page_a = _page("alpha", body="claim a")
        page_b = _page("beta", body="claim b")
        _write_page(path_a, page_a)
        _write_page(path_b, page_b)
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        result = apply_verdict_effect(
            page_a, page_b, outcome, store=store, path_a=path_a, path_b=path_b
        )
        assert result.action == "superseded"
        assert "contested_pages" not in result.details
        for path in (path_a, path_b):
            meta, _body = parse_frontmatter(path.read_text(encoding="utf-8"))
            assert "status" not in meta
            assert "contradictions_detected" not in meta

    def test_write_contested_flag_is_idempotent(self, tmp_path: Path) -> None:
        path = tmp_path / "alpha.md"
        _write_page(path, _page("alpha", body="claim a"))
        ve_mod.write_contested_flag(path)
        first = path.read_text(encoding="utf-8")
        ve_mod.write_contested_flag(path)
        second = path.read_text(encoding="utf-8")
        assert first == second


# ---------------------------------------------------------------------------
# EF14 — no confidence/similarity scalars anywhere in emitted artifacts
# ---------------------------------------------------------------------------


class TestEF14NoConfidenceOrSimilarityScalars:
    def _all_results(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[EffectResult]:
        _uninstall_supersession(monkeypatch)
        # No fixture is open here, so the stores are opened and written as the CLI caller.
        with storage.acting_as(RequestContext.system("cli")):
            results = []
            wr = _open_store(tmp_path / "k1")
            results.append(
                apply_verdict_effect(
                    _page("a1"),
                    _page("b1"),
                    _outcome(VERDICT_DUPLICATE, widened_coords={}),
                    store=wr,
                )
            )
            wr = _open_store(tmp_path / "k2")
            results.append(
                apply_verdict_effect(
                    _page("a2"),
                    _page("b2"),
                    _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side=None),
                    store=wr,
                )
            )
            wr = _open_store(tmp_path / "k3")
            results.append(
                apply_verdict_effect(
                    _page("a3"),
                    _page("b3"),
                    _outcome(VERDICT_DISTINCT, separator=["scope"]),
                    store=wr,
                )
            )
            wr = _open_store(tmp_path / "k4")
            results.append(
                apply_verdict_effect(
                    _page("a4"),
                    _page("b4"),
                    _outcome(VERDICT_UNDERDETERMINED, missing=["scope"]),
                    store=wr,
                )
            )
            wr = _open_store(tmp_path / "k5")
            results.append(
                apply_verdict_effect(
                    _page("a5"),
                    _page("b5"),
                    _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"]),
                    store=wr,
                )
            )
            return results

    def test_no_confidence_key_in_any_details_dict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for result in self._all_results(tmp_path, monkeypatch):
            assert "confidence" not in result.details
            assert "similarity" not in result.details
            assert "cosine" not in result.details

    def test_no_confidence_word_in_any_pending_questions_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._all_results(tmp_path, monkeypatch)
        for wiki_root in [tmp_path / f"k{i}" / "wiki" for i in (1, 2, 4, 5)]:
            qpath = wiki_root / "_pending_questions.md"
            if qpath.is_file():
                # Strip any embedded tmp-path/evidence-path strings first —
                # pytest's own tmp_path can legitimately contain the
                # substring "confidence" (from THIS test's name), which
                # would otherwise be a false positive unrelated to anything
                # the module emitted.
                text = qpath.read_text(encoding="utf-8").replace(str(tmp_path), "")
                assert "confidence" not in text.lower()

    def test_no_pending_merges_file_ever_created_by_this_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._all_results(tmp_path, monkeypatch)
        for i in range(1, 6):
            assert not (tmp_path / f"k{i}" / "wiki" / "_pending_merges.md").exists()


# ---------------------------------------------------------------------------
# EF15 — no silent no-ops: every non-primary action explains itself
# ---------------------------------------------------------------------------


class TestEF15NoSilentNoops:
    def test_specialization_queue_paths_always_carry_a_reason(
        self, tmp_path: Path, store: Any
    ) -> None:
        outcome = _outcome(VERDICT_SPECIALIZATION, separator=["scope"], specific_side=None)
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.action == "queued"
        assert "reason" in result.details and result.details["reason"]

    def test_contradiction_unavailable_supersession_explains_itself(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _uninstall_supersession(monkeypatch)
        outcome = _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.details.get("supersession_available") is False

    def test_distinct_is_the_only_legitimate_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for result in TestEF14NoConfidenceOrSimilarityScalars()._all_results(tmp_path, monkeypatch):
            if result.action == "noop":
                assert result.verdict == VERDICT_DISTINCT
            else:
                # every non-noop, non-primary-success action carries details
                assert result.details


# ---------------------------------------------------------------------------
# EF16 — all I/O stays under wiki_root; never touches ~/knowledge
# ---------------------------------------------------------------------------


class TestEF16IOScopedToWikiRoot:
    def test_no_write_reaches_outside_wiki_root(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home_sentinel = tmp_path / "poisoned-home"
        home_sentinel.mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_sentinel))
        _uninstall_supersession(monkeypatch)
        apply_verdict_effect(
            _page("a"),
            _page("b"),
            _outcome(VERDICT_DUPLICATE, widened_coords={}),
            store=store,
        )
        apply_verdict_effect(
            _page("c"),
            _page("d"),
            _outcome(VERDICT_UNDERDETERMINED, missing=["scope"]),
            store=store,
        )
        apply_verdict_effect(
            _page("e"),
            _page("f"),
            _outcome(VERDICT_CONTRADICTION, conflicting_passages=["p1", "p2"]),
            store=store,
        )
        assert list(home_sentinel.iterdir()) == []

    def test_evidence_and_queue_paths_are_all_under_wiki_root(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki_root = tmp_path / "wiki"
        result = apply_verdict_effect(
            _page("a"),
            _page("b"),
            _outcome(VERDICT_DUPLICATE, widened_coords={}),
            store=store,
        )
        for artifact in result.artifacts:
            assert Path(artifact).resolve().is_relative_to(wiki_root.resolve())


# ---------------------------------------------------------------------------
# EF17 — house style: SPDX header, future-annotations, offline test posture
# ---------------------------------------------------------------------------


class TestEF17HouseStyle:
    def test_spdx_header_is_first_line(self) -> None:
        src = Path(ve_mod.__file__).read_text(encoding="utf-8")
        assert src.splitlines()[0] == "# SPDX-License-Identifier: Apache-2.0"

    def test_future_annotations_imported(self) -> None:
        src = Path(ve_mod.__file__).read_text(encoding="utf-8")
        assert "from __future__ import annotations" in src

    def test_issue_references_are_never_bare(self) -> None:
        src = Path(ve_mod.__file__).read_text(encoding="utf-8")
        import re as _re

        bare = _re.findall(r"(?<!athenaeum)#\d{2,}", src)
        assert bare == []

    def test_module_docstring_cites_both_issues(self) -> None:
        assert ve_mod.__doc__ is not None
        assert "athenaeum#715" in ve_mod.__doc__
        assert "athenaeum#658" in ve_mod.__doc__

    def test_tier4_escalate_used_offline_without_stubbing(self, tmp_path: Path) -> None:
        # Sanity check on the routing choice itself (module docstring,
        # "Queue routing"): tier4_escalate is safely callable with no LLM
        # client and no config, exactly as this module calls it.
        from athenaeum.models import EscalationItem

        pending = tmp_path / "wiki" / "_pending_questions.md"
        pending.parent.mkdir(exist_ok=True)
        tier4_escalate(
            [
                EscalationItem(
                    raw_ref="comparator:test",
                    entity_name="test",
                    conflict_type="ambiguous",
                    description="A small question.",
                )
            ],
            pending, store=queue_store(pending),
        )
        assert pending.is_file()


# ---------------------------------------------------------------------------
# EF11 -- issue athenaeum#1991: per-claim/per-cluster batching replaces the
# per-pair coordinate queue for the ``underdetermined`` verdict.
# ---------------------------------------------------------------------------


class TestEF11CoordinateBatching:
    def test_sink_defers_queueing_and_never_writes_a_file(self, tmp_path: Path, store: Any) -> None:
        wiki_root = tmp_path / "wiki"
        sink: list[dict[str, Any]] = []
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        result = apply_verdict_effect(
            _page("a"), _page("b"), outcome, store=store, coordinate_sink=sink
        )
        assert result.action == "coordinate-pending"
        assert result.queued == []
        assert len(sink) == 1
        assert sink[0]["pair_key"] == make_pair_key("a", "b")
        assert not (wiki_root / "_pending_questions.md").exists()

    def test_no_sink_still_queues_a_batch_of_one_never_a_silent_no_op(
        self, tmp_path: Path, store: Any
    ) -> None:
        wiki_root = tmp_path / "wiki"
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        result = apply_verdict_effect(_page("a"), _page("b"), outcome, store=store)
        assert result.action == "queued"
        assert result.queued
        assert (wiki_root / "_pending_questions.md").exists()

    def test_batch_ref_is_never_the_retired_comparator_pair_prefix(self, store: Any) -> None:
        pair_key = make_pair_key("a", "b")
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        member = {
            "pair_key": pair_key,
            "request": build_coordinate_request(_page("a"), _page("b"), outcome),
            "conflict_type": "ambiguous",
        }
        effect = queue_coordinate_batch([member], store=store, config=None)
        ref = effect.details["batch_ref"]
        assert ref != pair_key
        assert not ref.startswith("comparator:")
        assert ref.startswith(COORDINATE_BATCH_PREFIX)

    def test_many_members_produce_exactly_one_queued_item(self, tmp_path: Path, store: Any) -> None:
        members = []
        for i in range(5):
            a, b = _page(f"a{i}"), _page(f"b{i}")
            outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
            members.append(
                {
                    "pair_key": make_pair_key(a.id, b.id),
                    "request": build_coordinate_request(a, b, outcome),
                    "conflict_type": "ambiguous",
                }
            )
        effect = queue_coordinate_batch(members, store=store, config=None)
        assert effect.action == "queued"
        assert len(effect.queued) == 1
        decisions = list_pending_decisions(store)
        assert len(decisions) == 1
        assert len(effect.details["members"]) == 5

    def test_cap_decomposes_a_large_batch_rather_than_admitting_it_whole(
        self, tmp_path: Path, store: Any
    ) -> None:
        """Issue athenaeum#1991 AC: the per-item context cap
        (``decision_framing.frame_decision``) is checked AFTER batching.
        A 28-pair batch's full bundle (~1300 tokens, measured) comfortably
        exceeds a 200-token cap, but dropping just ``description`` (the
        member list) brings it to ~90 tokens -- well under. The cap must
        land in DECOMPOSE, not fall through to a pointer-only
        scheduled-review, and the batch ref (a pointer key) must survive
        either way (AC5)."""
        pages = [_page(f"p{i}") for i in range(8)]
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        members = [
            {
                "pair_key": make_pair_key(pages[i].id, pages[j].id),
                "request": build_coordinate_request(pages[i], pages[j], outcome),
                "conflict_type": "ambiguous",
            }
            for i in range(8)
            for j in range(i + 1, 8)
        ]
        assert len(members) == 28
        queue_coordinate_batch(members, store=store, config=None)

        decisions = list_pending_decisions(store, max_item_context_tokens=200)
        assert len(decisions) == 1
        item = decisions[0]
        assert item["context_decomposed"] is True
        assert item["routing"] != "scheduled-review"
        assert item["context_tokens"] <= 200
        # Issue athenaeum#1993: a queued coordinate batch now renders through
        # `decisions.coordinate_to_decision` (type "coordinate", not the
        # generic question fallback), whose structured "members" recovery
        # is bulk-equivalent to "description" for a 28-pair batch and
        # therefore also droppable (`_SHRINK_ORDER`) -- both drop here.
        # The batch ref survives under its real field name, `batch_ref`
        # (not the generic fallback's `source`).
        assert "description" in item["context_dropped"]
        assert "members" in item["context_dropped"]
        assert item["context_bundle"]["batch_ref"].startswith(COORDINATE_BATCH_PREFIX)

    def test_batch_ref_is_stable_regardless_of_member_order(self, store: Any) -> None:
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        m1 = {
            "pair_key": make_pair_key("a", "b"),
            "request": build_coordinate_request(_page("a"), _page("b"), outcome),
            "conflict_type": "ambiguous",
        }
        m2 = {
            "pair_key": make_pair_key("c", "d"),
            "request": build_coordinate_request(_page("c"), _page("d"), outcome),
            "conflict_type": "ambiguous",
        }
        e1 = queue_coordinate_batch([m1, m2], store=store, config=None)
        e2 = queue_coordinate_batch([m2, m1], store=store, config=None)
        assert e1.details["batch_ref"] == e2.details["batch_ref"]

    def test_empty_batch_is_a_recorded_noop_not_a_silent_one(self, store: Any) -> None:
        effect = queue_coordinate_batch([], store=store, config=None)
        assert effect.action == "noop"
        assert effect.details

    def test_member_provenance_stamps_human_batch_per_pair(
        self, tmp_path: Path, store: Any
    ) -> None:
        a, b = _page("alpha"), _page("beta")
        c, d = _page("gamma"), _page("delta")
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        members = [
            {
                "pair_key": make_pair_key(a.id, b.id),
                "request": build_coordinate_request(a, b, outcome),
                "conflict_type": "ambiguous",
            },
            {
                "pair_key": make_pair_key(c.id, d.id),
                "request": build_coordinate_request(c, d, outcome),
                "conflict_type": "ambiguous",
            },
        ]
        effect = queue_coordinate_batch(members, store=store, config=None)
        provenance = member_provenance_for_batch(effect.details["members"], answer_ref="ans-42")
        assert len(provenance) == 2
        pairs = {p["pair"] for p in provenance}
        assert pairs == {make_pair_key(a.id, b.id), make_pair_key(c.id, d.id)}
        for p in provenance:
            assert p["decided_by"] == "human-batch:ans-42"
            assert p["dimensions"] == ["scope"]

    def test_member_provenance_on_an_empty_member_list_is_empty(self) -> None:
        assert member_provenance_for_batch([], answer_ref="ans-1") == []

    def test_members_round_trip_through_the_on_disk_pending_question_block(
        self, tmp_path: Path, store: Any
    ) -> None:
        """Issue athenaeum#1991 AC4: the inbound coordinate-answer loop
        (issue athenaeum#1993) runs in a LATER process with no access to
        this call's in-memory ``EffectResult`` -- only the on-disk
        ``_pending_questions.md`` block survives. Provenance must be
        recoverable from THAT, via ``parse_pending_questions`` +
        ``parse_coordinate_batch_members``, not just from the fresh
        ``EffectResult``."""
        from athenaeum.answers import parse_pending_questions

        wiki_root = tmp_path / "wiki"
        a, b = _page("alpha"), _page("beta")
        c, d = _page("gamma"), _page("delta")
        outcome = _outcome(VERDICT_UNDERDETERMINED, missing=["scope"])
        members = [
            {
                "pair_key": make_pair_key(a.id, b.id),
                "request": build_coordinate_request(a, b, outcome),
                "conflict_type": "ambiguous",
            },
            {
                "pair_key": make_pair_key(c.id, d.id),
                "request": build_coordinate_request(c, d, outcome),
                "conflict_type": "ambiguous",
            },
        ]
        effect = queue_coordinate_batch(members, store=store, config=None)
        batch_ref = effect.details["batch_ref"]

        questions = parse_pending_questions(wiki_root / "_pending_questions.md")
        assert len(questions) == 1
        recovered = parse_coordinate_batch_members(questions[0].description)
        provenance = member_provenance_for_batch(recovered, answer_ref=batch_ref)
        assert {p["pair"] for p in provenance} == {
            make_pair_key(a.id, b.id),
            make_pair_key(c.id, d.id),
        }
        for p in provenance:
            assert p["decided_by"] == f"human-batch:{batch_ref}"
            assert p["dimensions"] == ["scope"]

    def test_parse_coordinate_batch_members_on_a_block_with_no_marker_is_empty(
        self,
    ) -> None:
        assert parse_coordinate_batch_members("just a plain description, no marker") == []


def test_frontmatter_edit_re_plans_when_the_page_changes_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page edited between our read and our put keeps the other writer's change."""
    from athenaeum.models import render_frontmatter
    from athenaeum.storage import wiki_dir
    from athenaeum.verdict_effects import write_contested_flag

    page = tmp_path / "page.md"
    page.write_text(render_frontmatter({"name": "page"}) + "body\n", encoding="utf-8")
    real_put = wiki_dir._Pages.put
    calls = {"n": 0}

    def racing_put(self: Any, name: str, data: bytes, **kwargs: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            page.write_text(
                render_frontmatter({"name": "page", "tag": "kept"}) + "body\n", encoding="utf-8"
            )
        return real_put(self, name, data, **kwargs)

    monkeypatch.setattr(wiki_dir._Pages, "put", racing_put)
    write_contested_flag(page)
    meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert calls["n"] == 2
    assert meta["tag"] == "kept"
    assert meta["contradictions_detected"] is True


def test_contested_flag_leaves_a_reversibly_retired_page_untouched(tmp_path: Path) -> None:
    """athenaeum#3560: a retired page is not edited, so its restore stays exact."""
    from athenaeum.retire_tombstone import restore_text, retire_text

    page = tmp_path / "p.md"
    original = "---\nname: P\ntype: concept\n---\n\nbody\n"
    retired = retire_text(original, "r", "t")
    page.write_text(retired, encoding="utf-8")
    ve_mod.write_contested_flag(page)
    assert page.read_text(encoding="utf-8") == retired
    assert restore_text(page.read_text(encoding="utf-8")) == original
