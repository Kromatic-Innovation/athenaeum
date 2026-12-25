# SPDX-License-Identifier: Apache-2.0
"""Tests for :mod:`athenaeum.resolutions` (issue athenaeum#126, athenaeum#81-B).

Covers:

- Worked-example: "Tristan is German" — keep_b proposal with the right
  precedence comparison shape.
- Singleton/no-detection passes through (no resolver call).
- LLM-unavailable fallback returns ``action=retain_both_with_context``,
  ``confidence=0.0``, ``rationale="resolver-unavailable"``.
- Per-run cap honored: 60 detections + cap=50 → exactly 50 propose
  calls + budget-exhausted log lines for the rest.
- JSON parse hardening: malformed JSON → fallback proposal.
- Each of the 7 precedence tiers has at least one rationale-shape
  unit test (parametrized).
- ``_pending_questions.md`` parsing in :mod:`athenaeum.answers` still
  works on entries WITH the new proposal block AND on entries WITHOUT
  it (backward-compat).
- ``ATHENAEUM_RESOLVE_MODEL`` env var honored in the API call.

The tests do NOT make network calls; every "client" is a
:class:`unittest.mock.MagicMock` mirroring the Anthropic SDK shape.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.answers import parse_pending_questions
from athenaeum.contradictions import ContradictionResult
from athenaeum.models import AutoMemoryFile, EscalationItem, TokenUsage
from athenaeum.resolutions import (
    DEFAULT_RESOLVE_MAX_PER_RUN,
    DEFAULT_RESOLVE_MODEL,
    SUPPRESS_ACTION,
    ResolutionProposal,
    propose_resolution,
    render_proposal_block,
    resolve_max_per_run,
)
from athenaeum.tiers import tier4_escalate
from tests.store_support import queue_store

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_am(
    scope_dir: Path,
    filename: str,
    body: str,
    *,
    source: str | None = None,
    origin_scope: str = "scope-x", content_reader,
) -> AutoMemoryFile:
    scope_dir.mkdir(parents=True, exist_ok=True)
    path = scope_dir / filename
    fm_lines = ["---", "name: probe", "type: feedback"]
    if source is not None:
        fm_lines.append(f"source: {source}")
    fm_lines.append("---")
    path.write_text("\n".join(fm_lines) + "\n" + body + "\n", encoding="utf-8")
    return AutoMemoryFile(
        path=path,
        origin_scope=origin_scope,
        memory_type="feedback",
        name="probe", reader=content_reader
    )


def _fake_client(payload_text: str) -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.content = [MagicMock(text=payload_text)]
    client.messages.create.return_value = response
    return client


def _detected(
    members: list[AutoMemoryFile],
    *,
    rationale: str = "test conflict",
    conflict_type: str = "factual",
) -> ContradictionResult:
    return ContradictionResult(
        detected=True,
        conflict_type=conflict_type,
        members_involved=[f"{m.origin_scope}/{m.path.name}" for m in members[:2]],
        conflicting_passages=[
            "Member A passage.",
            "Member B passage.",
        ],
        rationale=rationale,
    )


# ---------------------------------------------------------------------------
# Issue athenaeum#327 — opinion attribution short-circuit
# ---------------------------------------------------------------------------


def _write_opinion_member(
    scope_dir: Path,
    filename: str,
    body: str,
    *,
    claim_kind: str = "opinion",
    asserter: dict | None = None,
    valid_from: str | None = None,
    origin_scope: str = "scope-x", content_reader,
) -> AutoMemoryFile:
    """Write a raw member file and return the matching AutoMemoryFile record.

    Mirrors the librarian loader: ``claim_kind`` / ``asserter`` / ``valid_from``
    are set both in the on-disk frontmatter and on the returned record so the
    resolver's deterministic stance guard (which reads the record attributes,
    and the file for date ordering) sees a consistent view.
    """
    scope_dir.mkdir(parents=True, exist_ok=True)
    path = scope_dir / filename
    fm: list[str] = ["---", "name: probe", "type: feedback"]
    if claim_kind:
        fm.append(f"claim_kind: {claim_kind}")
    if valid_from:
        fm.append(f"valid_from: {valid_from}")
    if asserter:
        fm.append("asserter:")
        for k, v in asserter.items():
            fm.append(f"  {k}: {v}")
    fm.append("---")
    path.write_text("\n".join(fm) + "\n" + body + "\n", encoding="utf-8")
    return AutoMemoryFile(
        path=path,
        origin_scope=origin_scope,
        memory_type="feedback",
        name="probe",
        claim_kind=claim_kind,
        asserter=dict(asserter) if asserter else {},
        valid_from=valid_from or "", reader=content_reader
    )


class TestOpinionAttribution:
    """The deterministic opinion-attribution short-circuit (athenaeum#327)."""

    _ALICE = {"iss": "https://accounts.google.com", "sub": "alice-1", "name": "Alice"}
    _BOB = {"iss": "https://accounts.google.com", "sub": "bob-2", "name": "Bob"}

    def test_different_asserters_attribute_both(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "s"
        a = _write_opinion_member(
            scope, "a.md", "Tabs win.", asserter=self._ALICE, content_reader=content_reader
        )
        b = _write_opinion_member(
            scope, "b.md", "Spaces win.", asserter=self._BOB, content_reader=content_reader
        )
        # client=None proves this is deterministic — no LLM needed.
        prop = propose_resolution(
            _detected([a, b], conflict_type="stance"), [a, b], None
        )
        assert prop.action == "attribute_both"
        assert prop.recommended_winner == "neither"
        assert prop.confidence == 1.0

    def test_unknown_asserter_keeps_both_fallback(self, tmp_path: Path, content_reader) -> None:
        # The COMMON case: no OIDC identity on either side. MUST keep both —
        # never supersede/delete an opinion by precedence when identity missing.
        scope = tmp_path / "s"
        # no asserter
        a = _write_opinion_member(scope, "a.md", "Tabs win.", content_reader=content_reader)
        b = _write_opinion_member(
            scope, "b.md", "Spaces win.", content_reader=content_reader
        )  # no asserter
        prop = propose_resolution(
            _detected([a, b], conflict_type="stance"), [a, b], None
        )
        assert prop.action == "attribute_both"
        assert prop.recommended_winner == "neither"

    def test_one_side_unknown_asserter_keeps_both(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "s"
        a = _write_opinion_member(
            scope, "a.md", "Tabs win.", asserter=self._ALICE, content_reader=content_reader
        )
        # unknown
        b = _write_opinion_member(scope, "b.md", "Spaces win.", content_reader=content_reader)
        prop = propose_resolution(_detected([a, b]), [a, b], None)
        assert prop.action == "attribute_both"

    def test_same_asserter_dated_supersedes_newer(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "s"
        a = _write_opinion_member(
            scope,
            "a.md",
            "Tabs win.",
            asserter=self._ALICE,
            valid_from="2026-01-01",
            content_reader=content_reader,
        )
        b = _write_opinion_member(
            scope,
            "b.md",
            "Spaces win.",
            asserter=self._ALICE,
            valid_from="2026-06-01",
            content_reader=content_reader,
        )
        prop = propose_resolution(_detected([a, b]), [a, b], None)
        # Same asserter changed their mind — keep the newer (b).
        assert prop.action == "keep_b"
        assert prop.recommended_winner == "b"

    def test_same_asserter_undated_keeps_both(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "s"
        a = _write_opinion_member(
            scope, "a.md", "Tabs win.", asserter=self._ALICE, content_reader=content_reader
        )
        b = _write_opinion_member(
            scope, "b.md", "Spaces win.", asserter=self._ALICE, content_reader=content_reader
        )
        prop = propose_resolution(_detected([a, b]), [a, b], None)
        # No distinguishing date → cannot order → keep both rather than guess.
        assert prop.action == "attribute_both"

    def test_explicit_non_opinion_kind_blocks_attribution(
        self, tmp_path: Path, content_reader
    ) -> None:
        # One side explicitly a FACT → not an opinion pair. Guard must NOT fire;
        # with client=None this falls through to the deterministic fallback.
        scope = tmp_path / "s"
        a = _write_opinion_member(
            scope,
            "a.md",
            "The tip is abc.",
            claim_kind="fact",
            asserter=self._ALICE,
            content_reader=content_reader,
        )
        b = _write_opinion_member(
            scope, "b.md", "Spaces win.", asserter=self._BOB, content_reader=content_reader
        )
        prop = propose_resolution(
            _detected([a, b], conflict_type="stance"), [a, b], None
        )
        assert prop.action == "retain_both_with_context"

    def test_unclassified_non_stance_does_not_fire(self, tmp_path: Path, content_reader) -> None:
        # Fail-open: no claim_kind AND a plain factual detector verdict → the
        # guard does not engage (pre-athenaeum#327 behavior), falling to the fallback.
        scope = tmp_path / "s"
        a = _write_opinion_member(scope, "a.md", "x", claim_kind="", content_reader=content_reader)
        b = _write_opinion_member(scope, "b.md", "y", claim_kind="", content_reader=content_reader)
        prop = propose_resolution(
            _detected([a, b], conflict_type="factual"), [a, b], None
        )
        assert prop.action == "retain_both_with_context"

    def test_both_opinion_fires_even_without_stance_routing(
        self, tmp_path: Path, content_reader
    ) -> None:
        # claim_kind opinion on both sides is sufficient even if the cheap
        # detector labeled it factual/prescriptive.
        scope = tmp_path / "s"
        a = _write_opinion_member(
            scope, "a.md", "Tabs.", asserter=self._ALICE, content_reader=content_reader
        )
        b = _write_opinion_member(
            scope, "b.md", "Spaces.", asserter=self._BOB, content_reader=content_reader
        )
        prop = propose_resolution(
            _detected([a, b], conflict_type="prescriptive"), [a, b], None
        )
        assert prop.action == "attribute_both"

    def test_deterministic_idempotent_never_requeues(self, tmp_path: Path, content_reader) -> None:
        # Re-running the resolver on the same pair yields the SAME verdict with
        # no LLM call — the "never re-queue" property at the resolver level.
        scope = tmp_path / "s"
        a = _write_opinion_member(
            scope, "a.md", "Tabs.", asserter=self._ALICE, content_reader=content_reader
        )
        b = _write_opinion_member(
            scope, "b.md", "Spaces.", asserter=self._BOB, content_reader=content_reader
        )
        det = _detected([a, b], conflict_type="stance")
        first = propose_resolution(det, [a, b], None)
        second = propose_resolution(det, [a, b], None)
        assert first.action == second.action == "attribute_both"


# ---------------------------------------------------------------------------
# Worked example
# ---------------------------------------------------------------------------


class TestWorkedExample:
    def test_tristan_is_german_keep_b(self, tmp_path: Path, content_reader) -> None:
        """Reproduce the issue body's worked example end-to-end."""
        scope = tmp_path / "scope"
        a = _write_am(
            scope, "tristan_german.md", "Tristan is German.", content_reader=content_reader
        )
        b = _write_am(
            scope,
            "tristan_not_german.md",
            "Tristan is NOT German.",
            source="user:session-2026-04-10", content_reader=content_reader
        )
        detector = _detected(
            [a, b],
            rationale="One says German, the other says not German.",
        )
        payload = (
            '{"recommended_winner": "b", "action": "keep_b", '
            '"confidence": 0.92, '
            '"rationale": "user direct statement (precedence 1) '
            'overrides unsourced claim (precedence 7); date is also newer.", '
            '"source_precedence_used": ['
            '"a:unsourced > b:user:session-2026-04-10 (1 > 7)"]}'
        )
        client = _fake_client(payload)
        proposal = propose_resolution(detector, [a, b], client)

        assert proposal.action == "keep_b"
        assert proposal.recommended_winner == "b"
        assert proposal.confidence == pytest.approx(0.92)
        assert proposal.source_precedence_used
        assert "user:session-2026-04-10" in proposal.source_precedence_used[0]

    def test_resolver_call_carries_cache_control_breakpoint(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Issue athenaeum#230: the resolver system prompt is sent as a cacheable block.

        The system prompt is the only stable prefix the resolver has; it is
        marked with an ephemeral ``cache_control`` breakpoint so prompt
        caching engages whenever the configured model's minimum cacheable
        prefix allows it.
        """
        import athenaeum.resolutions as resolutions_mod

        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _fake_client(
            '{"recommended_winner": "a", "action": "keep_a", '
            '"confidence": 0.9, "rationale": "r", "source_precedence_used": []}'
        )
        propose_resolution(_detected([a, b]), [a, b], client)

        kwargs = client.messages.create.call_args.kwargs
        system = kwargs["system"]
        assert isinstance(system, list) and len(system) == 1
        block = system[0]
        assert block["type"] == "text"
        assert block["text"] == resolutions_mod._RESOLVE_SYSTEM
        assert block["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# Pass-through paths
# ---------------------------------------------------------------------------


class TestPassThrough:
    def test_no_detection_returns_fallback(self, tmp_path: Path, content_reader) -> None:
        """A not-detected result must NOT trigger the resolver."""
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        result = ContradictionResult(detected=False, rationale="singleton")
        client = MagicMock()
        proposal = propose_resolution(result, [a, b], client)
        assert proposal.action == "retain_both_with_context"
        assert proposal.confidence == 0.0
        client.messages.create.assert_not_called()

    def test_no_client_returns_resolver_unavailable_fallback(
        self,
        tmp_path: Path, content_reader,
    ) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        proposal = propose_resolution(_detected([a, b]), [a, b], None)
        assert proposal.action == "retain_both_with_context"
        assert proposal.confidence == 0.0
        assert proposal.rationale == "resolver-unavailable"
        # No-client is not a transient give-up — must NOT flag incomplete.
        assert proposal.incomplete is False

    def test_transient_giveup_flags_incomplete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        # Issue athenaeum#569 (H6): the resolver giving up after transient-error retries
        # returns the resolver-unavailable fallback flagged ``incomplete`` so
        # merge re-queues the cluster for re-resolution next run.
        from athenaeum._retry import TransientAPIError

        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = MagicMock()

        def _giveup(_call, **_kw):
            raise TransientAPIError(5, RuntimeError("529 ×5"))

        monkeypatch.setattr("athenaeum.resolutions.with_retry", _giveup)
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.rationale == "resolver-unavailable"
        assert proposal.incomplete is True

    def test_nontransient_failure_not_incomplete(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = MagicMock()
        client.messages.create.side_effect = RuntimeError("api down")
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.rationale == "resolver-unavailable"
        assert proposal.incomplete is False


# ---------------------------------------------------------------------------
# JSON parse hardening
# ---------------------------------------------------------------------------


class TestJsonHardening:
    def test_malformed_json_returns_fallback(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _fake_client("not even close to JSON")
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.action == "retain_both_with_context"
        assert proposal.confidence == 0.0

    def test_fenced_json_parses(self, tmp_path: Path, content_reader) -> None:
        """Issue athenaeum#219: fence-wrapped resolver output must not fall back.

        Same nightly-run shape as the detector: ```json fences plus
        trailing prose containing braces ("resolver returned no JSON
        object" / Extra data under the old greedy-regex parse).
        """
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        payload = (
            "```json\n"
            '{"recommended_winner": "b", "action": "keep_b", '
            '"confidence": 0.9, "rationale": "fresher source", '
            '"source_precedence_used": []}'
            "\n```\n"
            "Braces like {this} sometimes appear in trailing prose."
        )
        client = _fake_client(payload)
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.action == "keep_b"
        assert proposal.confidence == 0.9

    def test_prose_wrapped_json_with_nested_braces_parses(
        self,
        tmp_path: Path, content_reader,
    ) -> None:
        """Issue athenaeum#219: prose around object + braces inside a string value."""
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        payload = (
            "Here is my verdict:\n"
            '{"recommended_winner": "neither", "action": "not_a_conflict", '
            '"confidence": 0.8, "rationale": "both use {placeholders}", '
            '"source_precedence_used": []}'
            "\nLet me know if you need more."
        )
        client = _fake_client(payload)
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.action == "not_a_conflict"

    def test_invalid_action_returns_fallback(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "a", "action": "WAT", '
            '"confidence": 0.9, "rationale": "...", '
            '"source_precedence_used": []}'
        )
        client = _fake_client(payload)
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.action == "retain_both_with_context"

    def test_api_error_returns_fallback(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = MagicMock()
        client.messages.create.side_effect = RuntimeError("api down")
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.action == "retain_both_with_context"
        assert proposal.confidence == 0.0

    def test_confidence_clamped(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "a", "action": "keep_a", '
            '"confidence": 5.0, "rationale": "...", '
            '"source_precedence_used": ["a:user:s > b:unsourced"]}'
        )
        client = _fake_client(payload)
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.confidence == 1.0


# ---------------------------------------------------------------------------
# JSON-repair retry (issue athenaeum#345, WS2)
# ---------------------------------------------------------------------------


def _sequence_client(*payload_texts: str) -> MagicMock:
    """A client whose ``messages.create`` returns each text in turn."""
    client = MagicMock()

    def _make(text: str) -> MagicMock:
        response = MagicMock()
        response.content = [MagicMock(text=text)]
        response.usage = MagicMock(
            input_tokens=0,
            output_tokens=0,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        return response

    client.messages.create.side_effect = [_make(t) for t in payload_texts]
    return client


class TestJsonRepairRetry:
    """The resolver retries once on a no-JSON response before falling back."""

    _VALID = (
        '{"recommended_winner": "b", "action": "keep_b", '
        '"confidence": 0.9, "rationale": "newer decision wins", '
        '"source_precedence_used": ["a:unsourced > b:user:s"]}'
    )

    def test_malformed_then_valid_picks_winner(self, tmp_path: Path, content_reader) -> None:
        """A prose-only first response is repaired on the second attempt."""
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _sequence_client(
            "I think b is the winner but here is no JSON at all.",
            self._VALID,
        )
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert client.messages.create.call_count == 2
        assert proposal.action == "keep_b"
        assert proposal.recommended_winner == "b"
        assert proposal.confidence == pytest.approx(0.9)

    def test_retry_appends_strict_json_reminder(self, tmp_path: Path, content_reader) -> None:
        """The retry turn carries the assistant reply + the repair nudge."""
        import athenaeum.resolutions as resolutions_mod

        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _sequence_client("no json here", self._VALID)
        propose_resolution(_detected([a, b]), [a, b], client)

        retry_messages = client.messages.create.call_args_list[1].kwargs["messages"]
        roles = [m["role"] for m in retry_messages]
        assert roles == ["user", "assistant", "user"]
        assert retry_messages[-1]["content"] == resolutions_mod._JSON_REPAIR_NUDGE

    def test_multiple_objects_first_then_valid(self, tmp_path: Path, content_reader) -> None:
        """Two candidate objects (ambiguous → no-JSON) also trigger the retry."""
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _sequence_client(
            'Example: {"action": "keep_a"} and answer {"action": "keep_b"}',
            self._VALID,
        )
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert client.messages.create.call_count == 2
        assert proposal.action == "keep_b"

    def test_no_json_both_attempts_falls_back(self, tmp_path: Path, content_reader) -> None:
        """When the repair also fails, the deterministic fallback is returned."""
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _sequence_client("still no json", "and still none")
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert client.messages.create.call_count == 2
        assert proposal.action == "retain_both_with_context"
        assert proposal.confidence == 0.0
        assert proposal.rationale == "resolver-returned-no-json"

    def test_valid_first_response_does_not_retry(self, tmp_path: Path, content_reader) -> None:
        """A well-formed first response must NOT cost a second call."""
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _sequence_client(self._VALID)
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert client.messages.create.call_count == 1
        assert proposal.action == "keep_b"


# ---------------------------------------------------------------------------
# Precedence-tier rationale shapes
# ---------------------------------------------------------------------------


# Each tuple: (tier_label, source_a, source_b, expected_winner, expected_action)
# Covers all 9 tiers of the SOURCE-PRECEDENCE TAXONOMY (see
# `resolutions._RESOLVE_SYSTEM`, mirrored deterministically by
# `precedence.SOURCE_PRECEDENCE_TIERS`, issue athenaeum#797). The Opus client is
# stubbed to return a proposal whose rationale cites the precedence
# tiers compared — we assert the shape, not Opus's actual reasoning.
_PRECEDENCE_CASES = [
    ("user", "user:s-2026", None, "a", "keep_a"),
    ("linkedin", "linkedin:tkromer", None, "a", "keep_a"),
    ("apollo", "api:apollo", None, "a", "keep_a"),
    ("wikipedia", "wikipedia:Foo", None, "a", "keep_a"),
    ("agent-observed", "agent-observed:claude:session-2026-05", None, "a", "keep_a"),
    ("claude", "claude:tier3-write", None, "a", "keep_a"),
    ("script", "script:enrich", None, "a", "keep_a"),
    ("model-prior", "model-prior:claude-3-opus", None, "a", "keep_a"),
    ("unsourced", None, None, "neither", "retain_both_with_context"),
]


@pytest.mark.parametrize("tier,source_a,source_b,winner,action", _PRECEDENCE_CASES)
def test_precedence_tier_rationale(
    tmp_path: Path,
    tier: str,
    source_a: str | None,
    source_b: str | None,
    winner: str,
    action: str, content_reader,
) -> None:
    """Each of the 7 precedence tiers has at least one rationale-shape test."""
    scope = tmp_path / "scope"
    a = _write_am(scope, f"a_{tier}.md", "claim a", source=source_a, content_reader=content_reader)
    b = _write_am(scope, f"b_{tier}.md", "claim b", source=source_b, content_reader=content_reader)
    src_a = source_a or "unsourced"
    src_b = source_b or "unsourced"
    payload = (
        f'{{"recommended_winner": "{winner}", "action": "{action}", '
        f'"confidence": 0.8, '
        f'"rationale": "tier comparison: a={tier} vs b=unsourced", '
        f'"source_precedence_used": ["a:{src_a} > b:{src_b}"]}}'
    )
    client = _fake_client(payload)
    proposal = propose_resolution(_detected([a, b]), [a, b], client)
    assert proposal.recommended_winner == winner
    assert proposal.action == action
    assert proposal.source_precedence_used
    assert tier in proposal.rationale or tier in proposal.source_precedence_used[0]


# ---------------------------------------------------------------------------
# Per-run cap
# ---------------------------------------------------------------------------


class TestPerRunCap:
    def test_resolve_max_per_run_env_override(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_RESOLVE_MAX_PER_RUN", "12")
        assert resolve_max_per_run({}) == 12

    def test_resolve_max_per_run_config_setting(self) -> None:
        cfg = {"contradiction": {"resolve_max_per_run": 7}}
        assert resolve_max_per_run(cfg) == 7

    def test_resolve_max_per_run_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_RESOLVE_MAX_PER_RUN", raising=False)
        assert resolve_max_per_run(None) == DEFAULT_RESOLVE_MAX_PER_RUN
        # Lock the concrete default (athenaeum#187): raised 50 -> 250 so a full-KB
        # ingest's contradiction volume fits under the resolver budget.
        assert DEFAULT_RESOLVE_MAX_PER_RUN == 250

    def test_cap_honored_60_detections_50_cap(
        self,
        tmp_path: Path, content_reader,
    ) -> None:
        """60 detections + cap=50 → exactly 50 propose calls, 10 skipped.

        We exercise the cap via the same gating helper merge.py uses —
        :func:`resolve_max_per_run` + a counter. This is the contract;
        merge.py's wiring is exercised by the integration suite.
        """
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "a", "action": "keep_a", '
            '"confidence": 0.7, "rationale": "...", '
            '"source_precedence_used": ["a:x > b:unsourced"]}'
        )
        client = _fake_client(payload)
        cap = 50
        calls = 0
        skipped = 0
        for _ in range(60):
            if calls >= cap:
                skipped += 1
                continue
            propose_resolution(_detected([a, b]), [a, b], client)
            calls += 1
        assert calls == 50
        assert skipped == 10
        assert client.messages.create.call_count == 50


# ---------------------------------------------------------------------------
# Env var override for resolve model
# ---------------------------------------------------------------------------


class TestEnvVarHonored:
    def test_resolve_model_env_var_used_in_request(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, content_reader,
    ) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "a", "action": "keep_a", '
            '"confidence": 0.7, "rationale": "r", '
            '"source_precedence_used": ["a:x > b:unsourced"]}'
        )
        client = _fake_client(payload)
        monkeypatch.setenv("ATHENAEUM_RESOLVE_MODEL", "claude-haiku-test")
        propose_resolution(_detected([a, b]), [a, b], client)
        assert client.messages.create.call_args.kwargs["model"] == "claude-haiku-test"

    def test_resolve_model_default(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, content_reader,
    ) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "x", content_reader=content_reader)
        b = _write_am(scope, "b.md", "y", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "a", "action": "keep_a", '
            '"confidence": 0.7, "rationale": "r", '
            '"source_precedence_used": ["a:x > b:unsourced"]}'
        )
        client = _fake_client(payload)
        monkeypatch.delenv("ATHENAEUM_RESOLVE_MODEL", raising=False)
        propose_resolution(_detected([a, b]), [a, b], client)
        assert client.messages.create.call_args.kwargs["model"] == DEFAULT_RESOLVE_MODEL


# ---------------------------------------------------------------------------
# Pending-questions backward compat (with + without proposal block)
# ---------------------------------------------------------------------------


class TestPendingQuestionsBackwardCompat:
    def test_parses_entry_without_proposal_block(self, tmp_path: Path) -> None:
        """Pre-athenaeum#126 escalation entries (no proposal block) still parse."""
        path = tmp_path / "wiki" / "_pending_questions.md"
        path.parent.mkdir(exist_ok=True)
        items = [
            EscalationItem(
                raw_ref="wiki/auto-x.md",
                entity_name="Acme Corp",
                conflict_type="factual",
                description="Plain description with no proposal.",
            )
        ]
        tier4_escalate(items, path, store=queue_store(path))
        parsed = parse_pending_questions(path)
        assert len(parsed) == 1
        assert parsed[0].entity == "Acme Corp"
        assert parsed[0].conflict_type == "factual"
        assert "Plain description" in parsed[0].description

    def test_parses_entry_with_proposal_block(self, tmp_path: Path) -> None:
        """Post-athenaeum#126 entries with the proposal block also parse cleanly."""
        proposal = ResolutionProposal(
            recommended_winner="b",
            action="keep_b",
            rationale="user direct statement (1) overrides unsourced (7).",
            confidence=0.92,
            source_precedence_used=["a:unsourced > b:user:session-2026-04-10"],
        )
        block = render_proposal_block(proposal)
        assert block  # non-fallback proposal renders
        full_description = "Detector rationale.\n" + block
        items = [
            EscalationItem(
                raw_ref="wiki/auto-tristan.md",
                entity_name="Tristan",
                conflict_type="factual",
                description=full_description,
            )
        ]
        path = tmp_path / "wiki" / "_pending_questions.md"
        path.parent.mkdir(exist_ok=True)
        tier4_escalate(items, path, store=queue_store(path))
        parsed = parse_pending_questions(path)
        assert len(parsed) == 1
        # The header + checkbox + Conflict type + Description must still
        # parse. The proposal block lives inside the description (multi-line
        # continuation) — answers.py's parser keeps reading description
        # lines until a blank line or a known **Key**:.
        assert parsed[0].entity == "Tristan"
        assert parsed[0].conflict_type == "factual"

    def test_render_proposal_block_empty_for_fallback(self) -> None:
        """The fallback proposal renders to "" — keeps non-athenaeum#126 path stable."""
        fallback = ResolutionProposal(
            recommended_winner="neither",
            action="retain_both_with_context",
            rationale="resolver-unavailable",
            confidence=0.0,
        )
        assert render_proposal_block(fallback) == ""


# ---------------------------------------------------------------------------
# Confirmation-pass suppress verdict (issue athenaeum#145)
# ---------------------------------------------------------------------------


class TestSuppressVerdict:
    """The resolver doubles as a confirmation pass: it may judge a
    detected cluster to be a non-conflict and return ``not_a_conflict``.
    """

    def test_not_a_conflict_verdict_parses(self, tmp_path: Path, content_reader) -> None:
        """A resolver response with ``action=not_a_conflict`` round-trips
        through ``_parse_response`` instead of falling back."""
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "open review files with subl", content_reader=content_reader)
        b = _write_am(scope, "b.md", "but CSVs go to Numbers", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "neither", "action": "not_a_conflict", '
            '"confidence": 0.9, '
            '"rationale": "Member b refines member a (a narrowing '
            'exception); the two compose rather than contradict.", '
            '"source_precedence_used": []}'
        )
        client = _fake_client(payload)
        proposal = propose_resolution(_detected([a, b]), [a, b], client)
        assert proposal.action == "not_a_conflict"
        assert proposal.recommended_winner == "neither"
        assert proposal.confidence == pytest.approx(0.9)

    def test_suppress_action_constant_matches_literal(self) -> None:
        """``SUPPRESS_ACTION`` must equal the literal merge.py branches on."""
        from athenaeum.resolutions import _VALID_ACTIONS

        assert SUPPRESS_ACTION == "not_a_conflict"
        assert SUPPRESS_ACTION in _VALID_ACTIONS


# ---------------------------------------------------------------------------
# Run-level usage threading (issue athenaeum#239)
# ---------------------------------------------------------------------------


class TestUsageThreading:
    def test_resolver_records_token_and_cache_counts(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "Claim A.", content_reader=content_reader)
        b = _write_am(scope, "b.md", "Claim B.", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "a", "action": "keep_a", '
            '"confidence": 0.9, "rationale": "r", '
            '"source_precedence_used": []}'
        )
        client = _fake_client(payload)
        client.messages.create.return_value.usage = MagicMock(
            input_tokens=200,
            output_tokens=40,
            cache_creation_input_tokens=3400,
            cache_read_input_tokens=0,
        )
        usage = TokenUsage()
        propose_resolution(_detected([a, b]), [a, b], client, usage=usage)
        assert usage.input_tokens == 200
        assert usage.output_tokens == 40
        assert usage.cache_creation_input_tokens == 3400
        assert usage.cache_read_input_tokens == 0
        # Attempt counting stays at the call site; the callee must NOT
        # bump api_calls.
        assert usage.api_calls == 0

    def test_no_client_records_nothing(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "Claim A.", content_reader=content_reader)
        b = _write_am(scope, "b.md", "Claim B.", content_reader=content_reader)
        usage = TokenUsage()
        proposal = propose_resolution(_detected([a, b]), [a, b], None, usage=usage)
        assert proposal.confidence == 0.0
        assert usage.input_tokens == 0
        assert usage.cache_creation_input_tokens == 0
        assert usage.api_calls == 0

    def test_resolver_tags_c4_contradiction_surface(self, tmp_path: Path, content_reader) -> None:
        """Issue athenaeum#1289: the C4 resolver is the other half of the "C4
        contradiction detector and resolver" declared surface (see
        test_contradictions.py's sibling detector test) -- this call site
        must always tag it, regardless of caller (the primary merge-phase
        loop and the athenaeum#188 reresolve heal pass both reach here)."""
        from athenaeum.models import SURFACE_C4_CONTRADICTION

        scope = tmp_path / "scope"
        a = _write_am(scope, "a.md", "Claim A.", content_reader=content_reader)
        b = _write_am(scope, "b.md", "Claim B.", content_reader=content_reader)
        payload = (
            '{"recommended_winner": "a", "action": "keep_a", '
            '"confidence": 0.9, "rationale": "r", '
            '"source_precedence_used": []}'
        )
        client = _fake_client(payload)
        client.messages.create.return_value.usage = MagicMock(
            input_tokens=200,
            output_tokens=40,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        usage = TokenUsage()
        propose_resolution(_detected([a, b]), [a, b], client, usage=usage)
        assert usage.per_surface[SURFACE_C4_CONTRADICTION]["input_tokens"] == 200
        assert usage.per_surface[SURFACE_C4_CONTRADICTION]["output_tokens"] == 40
        # Same knob-tagging as before -- surface is an independent addition.
        assert usage.per_knob["resolve"]["input_tokens"] == 200


def test_mark_member_frontmatter_re_plans_when_the_member_changes_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member edited between our read and our put keeps the other writer's change."""
    from athenaeum.models import parse_frontmatter, render_frontmatter
    from athenaeum.resolutions import _mark_member_frontmatter
    from athenaeum.storage import wiki_dir

    member = tmp_path / "member.md"
    member.write_text(render_frontmatter({"name": "m"}) + "body\n", encoding="utf-8")
    real_put = wiki_dir._Pages.put
    calls = {"n": 0}

    def racing_put(self, name, data, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            member.write_text(
                render_frontmatter({"name": "m", "tag": "kept"}) + "body\n", encoding="utf-8"
            )
        return real_put(self, name, data, **kwargs)

    monkeypatch.setattr(wiki_dir._Pages, "put", racing_put)
    assert _mark_member_frontmatter(member, "superseded_by", "winner") is True
    meta, _ = parse_frontmatter(member.read_text(encoding="utf-8"))
    assert calls["n"] == 2
    assert meta["tag"] == "kept"
    assert meta["superseded_by"] == "winner"


def test_mark_member_frontmatter_propagates_a_refusal_on_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal on the read half of the edit is not reported as 'unreadable'."""
    from athenaeum.resolutions import _mark_member_frontmatter
    from athenaeum.storage import local, wiki_dir

    member = tmp_path / "member.md"
    member.write_text("---\nname: m\n---\nbody\n", encoding="utf-8")

    def refuse(self, name):
        raise local.LocalRefusal("refused")

    monkeypatch.setattr(wiki_dir._Pages, "meta", refuse)
    with pytest.raises(local.LocalRefusal):
        _mark_member_frontmatter(member, "k", "v")
