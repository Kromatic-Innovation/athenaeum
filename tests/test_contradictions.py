# SPDX-License-Identifier: Apache-2.0
"""Tests for :mod:`athenaeum.contradictions` (C4, issue athenaeum#198).

Covers:

- Positive detection: detector returns ``detected=True`` with conflict
  type + quoted passages.
- Negative detection: near-duplicate cluster → ``detected=False``.
- Fallback: ``client=None`` → ``detected=False``,
  ``rationale="llm-unavailable"``.
- Malformed JSON from the detector → ``detected=False`` with a warning.
- Singleton cluster → short-circuits to ``detected=False`` (no API call).
- Per-member body trim at :data:`PER_MEMBER_BODY_CHARS`.

The tests do NOT make network calls; every "client" is a
``unittest.mock.MagicMock`` built to mirror the shape of
``anthropic.Anthropic().messages.create(...)``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.contradictions import (
    PER_MEMBER_BODY_CHARS,
    ContradictionResult,
    detect_contradictions,
)
from athenaeum.models import AutoMemoryFile, TokenUsage

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_am(
    scope_dir: Path,
    filename: str,
    body: str,
    *,
    origin_scope: str = "scope-x",
    content_reader,
) -> AutoMemoryFile:
    scope_dir.mkdir(parents=True, exist_ok=True)
    path = scope_dir / filename
    path.write_text(
        "---\nname: probe\ntype: feedback\n---\n" + body + "\n",
        encoding="utf-8",
    )
    return AutoMemoryFile(
        path=path,
        origin_scope=origin_scope,
        memory_type="feedback",
        name="probe",
        reader=content_reader,
    )


def _fake_client(payload_text: str) -> MagicMock:
    """Build a MagicMock that mirrors the Anthropic SDK response shape.

    ``type="text"`` matters: without it, ``.type`` on a bare
    ``MagicMock(text=...)`` auto-creates a ``MagicMock`` that never equals
    ``"text"``, so ``provider.response_text()``'s primary
    ``block.type == "text"`` walk finds nothing and silently falls through
    to its ``content[0].text`` compatibility fallback instead — exercising
    a different code path than a real Anthropic response (whose blocks
    carry ``type="text"``) takes (athenaeum#1254 review).
    """
    client = MagicMock()
    response = MagicMock()
    response.content = [MagicMock(type="text", text=payload_text)]
    client.messages.create.return_value = response
    return client


# ---------------------------------------------------------------------------
# Positive path
# ---------------------------------------------------------------------------


class TestPositiveDetection:
    def test_contradiction_detected_with_two_members(
        self,
        tmp_path: Path,
        content_reader,
    ) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(
            scope,
            "feedback_a.md",
            "Always commit directly to develop. Do not park on WIP.",
            content_reader=content_reader,
        )
        m2 = _write_am(
            scope,
            "feedback_b.md",
            "Park prior-session debris on a WIP branch. Do not commit directly.",
            content_reader=content_reader,
        )
        payload = (
            '{"detected": true, "conflict_type": "prescriptive", '
            '"members_involved": ['
            f'"{m1.origin_scope}/{m1.path.name}", '
            f'"{m2.origin_scope}/{m2.path.name}"], '
            '"conflicting_passages": ['
            '"Always commit directly to develop.", '
            '"Park prior-session debris on a WIP branch."], '
            '"rationale": "One says commit directly; other says park on WIP."}'
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is True
        assert result.conflict_type == "prescriptive"
        assert len(result.members_involved) == 2
        assert len(result.conflicting_passages) == 2
        assert "commit" in result.conflicting_passages[0].lower()
        assert "WIP" in result.conflicting_passages[1]
        assert "rationale" in result.rationale or len(result.rationale) > 0

    def test_factual_conflict_type_supported(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "X is in city A.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "X is in city B.", content_reader=content_reader)
        payload = (
            '{"detected": true, "conflict_type": "factual", '
            f'"members_involved": ["{m1.origin_scope}/{m1.path.name}", '
            f'"{m2.origin_scope}/{m2.path.name}"], '
            '"conflicting_passages": ["X is in city A.", "X is in city B."], '
            '"rationale": "Incompatible city claims."}'
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is True
        assert result.conflict_type == "factual"

    def test_stance_conflict_type_supported(self, tmp_path: Path, content_reader) -> None:
        # Issue athenaeum#327: `stance` routes an evaluative (opinion) pair to the
        # resolver's opinion-attribution short-circuit.
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "Tabs are better than spaces.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "Spaces are better than tabs.", content_reader=content_reader)
        payload = (
            '{"detected": true, "conflict_type": "stance", '
            f'"members_involved": ["{m1.origin_scope}/{m1.path.name}", '
            f'"{m2.origin_scope}/{m2.path.name}"], '
            '"conflicting_passages": ["Tabs are better than spaces.", '
            '"Spaces are better than tabs."], '
            '"rationale": "Opposing evaluative preferences."}'
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is True
        assert result.conflict_type == "stance"

    def test_prose_before_json_is_tolerated(self, tmp_path: Path, content_reader) -> None:
        """Detector is allowed to prefix or suffix the JSON with prose."""
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "Facts A.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "Facts B.", content_reader=content_reader)
        payload = (
            "Here is the analysis:\n"
            '{"detected": true, "conflict_type": "factual", '
            f'"members_involved": ["{m1.origin_scope}/{m1.path.name}", '
            f'"{m2.origin_scope}/{m2.path.name}"], '
            '"conflicting_passages": ["Facts A.", "Facts B."], '
            '"rationale": "r"}'
            "\nEnd of analysis."
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is True

    def test_fenced_json_response_is_tolerated(self, tmp_path: Path, content_reader) -> None:
        """Issue athenaeum#219: fence-wrapped output + trailing brace span must parse.

        The 2026-06-11 nightly run dropped 38 clusters on this shape —
        the greedy first-``{``-to-last-``}`` regex swallowed the trailing
        prose's braces and json.loads raised ``Extra data``.
        """
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "Facts A.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "Facts B.", content_reader=content_reader)
        payload = (
            "```json\n"
            '{"detected": true, "conflict_type": "factual", '
            f'"members_involved": ["{m1.origin_scope}/{m1.path.name}", '
            f'"{m2.origin_scope}/{m2.path.name}"], '
            '"conflicting_passages": ["Facts A.", "Facts B."], '
            '"rationale": "r"}'
            "\n```\n"
            'A non-conflict would instead be {"detected": false}.'
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is True
        assert result.conflict_type == "factual"

    def test_bare_fenced_json_response_is_tolerated(
        self,
        tmp_path: Path,
        content_reader,
    ) -> None:
        """Issue athenaeum#219: a bare ``` fence (no language tag) also parses."""
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "Facts A.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "Facts B.", content_reader=content_reader)
        payload = (
            "```\n"
            '{"detected": true, "conflict_type": "factual", '
            f'"members_involved": ["{m1.origin_scope}/{m1.path.name}", '
            f'"{m2.origin_scope}/{m2.path.name}"], '
            '"conflicting_passages": ["Facts A.", "Facts B."], '
            '"rationale": "r {with braces}"}'
            "\n```"
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is True


# ---------------------------------------------------------------------------
# Negative path
# ---------------------------------------------------------------------------


class TestNegativeDetection:
    def test_near_duplicates_not_flagged(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "The build takes 8 minutes.", content_reader=content_reader)
        m2 = _write_am(
            scope, "b.md", "The build takes about 8 minutes.", content_reader=content_reader
        )
        payload = (
            '{"detected": false, "conflict_type": null, '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": "Paraphrase of the same fact."}'
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is False
        assert result.conflict_type is None
        assert result.members_involved == []
        assert result.conflicting_passages == []

    def test_singleton_cluster_short_circuits(self, tmp_path: Path, content_reader) -> None:
        """Size-1 clusters cannot contradict themselves; no API call."""
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "Single fact.", content_reader=content_reader)
        client = MagicMock()
        result = detect_contradictions([m1], client)
        assert result.detected is False
        assert result.rationale == "singleton"
        client.messages.create.assert_not_called()

    def test_empty_cluster_short_circuits(self) -> None:
        result = detect_contradictions([], None)
        assert result.detected is False


# ---------------------------------------------------------------------------
# Fallback path
# ---------------------------------------------------------------------------


class TestFallback:
    def test_no_client_returns_llm_unavailable(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        content_reader,
    ) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "A", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "B", content_reader=content_reader)
        with caplog.at_level("WARNING"):
            result = detect_contradictions([m1, m2], None)
        assert result.detected is False
        assert result.rationale == "llm-unavailable"
        assert any("no Anthropic client" in rec.message for rec in caplog.records)

    def test_api_exception_falls_back_to_llm_unavailable(
        self,
        tmp_path: Path,
        content_reader,
    ) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "A", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "B", content_reader=content_reader)
        client = MagicMock()
        client.messages.create.side_effect = RuntimeError("api down")
        result = detect_contradictions([m1, m2], client)
        assert result.detected is False
        assert result.rationale == "llm-unavailable"

    def test_non_json_response_returns_detected_false(
        self,
        tmp_path: Path,
        content_reader,
    ) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "A", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "B", content_reader=content_reader)
        result = detect_contradictions(
            [m1, m2],
            _fake_client("no json here, just prose"),
        )
        assert result.detected is False
        assert result.rationale == "detector-returned-no-json"

    def test_invalid_conflict_type_returns_detected_false(
        self,
        tmp_path: Path,
        content_reader,
    ) -> None:
        """Detector claims detected=true but with an invalid conflict_type."""
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "A", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "B", content_reader=content_reader)
        payload = (
            '{"detected": true, "conflict_type": "stylistic", '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": "r"}'
        )
        result = detect_contradictions([m1, m2], _fake_client(payload))
        assert result.detected is False


# ---------------------------------------------------------------------------
# Prompt construction + trimming
# ---------------------------------------------------------------------------


class TestPromptBuilding:
    def test_body_is_trimmed_to_per_member_cap(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        big = "x" * (PER_MEMBER_BODY_CHARS * 3)
        m1 = _write_am(scope, "a.md", big, content_reader=content_reader)
        m2 = _write_am(scope, "b.md", big, content_reader=content_reader)
        client = _fake_client(
            '{"detected": false, "conflict_type": null, '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": ""}'
        )
        detect_contradictions([m1, m2], client)
        # Each body trims to <= PER_MEMBER_BODY_CHARS chars — the user
        # message we sent should not contain 3× the cap in a row.
        user_content = client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert user_content.count("x" * (PER_MEMBER_BODY_CHARS + 1)) == 0
        # Sanity: we still embed the (trimmed) body.
        assert "x" * 100 in user_content

    def test_all_members_mentioned_in_prompt(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "alpha.md", "A body", content_reader=content_reader)
        m2 = _write_am(scope, "bravo.md", "B body", content_reader=content_reader)
        m3 = _write_am(scope, "charlie.md", "C body", content_reader=content_reader)
        client = _fake_client(
            '{"detected": false, "conflict_type": null, '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": ""}'
        )
        detect_contradictions([m1, m2, m3], client)
        user_content = client.messages.create.call_args.kwargs["messages"][0]["content"]
        for name in ("alpha.md", "bravo.md", "charlie.md"):
            assert name in user_content

    def test_detector_call_carries_no_cache_control_breakpoint(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Issue athenaeum#927 supersedes athenaeum#790: the breakpoint is REMOVED.

        athenaeum#790 added an ephemeral ``cache_control`` breakpoint here and this
        test asserted it. The breakpoint could never engage: ``_DETECT_SYSTEM`` is
        630 tokens and the detector runs on the ``classify`` knob (Haiku 4.5),
        whose minimum cacheable prefix is 4,096 tokens. An under-length breakpoint
        is accepted by the API and silently ignored, so athenaeum#790's test passed
        for two days of metered runs while the marking did nothing — it asserted
        the REQUEST carried the block, which was never in doubt, rather than that
        the block could take effect.

        The system prompt is still sent as a single text block; only the inert
        marking is gone. ``tests/test_cache_control_minimums.py`` now asserts the
        property athenaeum#790's test could not.
        """
        import athenaeum.contradictions as contradictions_mod

        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "x", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "y", content_reader=content_reader)
        client = _fake_client(
            '{"detected": false, "conflict_type": null, '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": ""}'
        )
        detect_contradictions([m1, m2], client)

        kwargs = client.messages.create.call_args.kwargs
        system = kwargs["system"]
        assert isinstance(system, list) and len(system) == 1
        block = system[0]
        assert block["type"] == "text"
        assert block["text"] == contradictions_mod._DETECT_SYSTEM
        assert "cache_control" not in block


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------


class TestContradictionResult:
    def test_defaults(self) -> None:
        r = ContradictionResult(detected=False)
        assert r.detected is False
        assert r.conflict_type is None
        assert r.members_involved == []
        assert r.conflicting_passages == []
        assert r.rationale == ""


# ---------------------------------------------------------------------------
# Run-level usage threading (issue athenaeum#239)
# ---------------------------------------------------------------------------


class TestUsageThreading:
    def test_detector_records_token_and_cache_counts(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "X is true.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "X is false.", content_reader=content_reader)
        client = _fake_client(
            '{"detected": false, "conflict_type": null, '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": ""}'
        )
        client.messages.create.return_value.usage = MagicMock(
            input_tokens=120,
            output_tokens=30,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=900,
        )
        usage = TokenUsage()
        detect_contradictions([m1, m2], client, usage=usage)
        assert usage.input_tokens == 120
        assert usage.output_tokens == 30
        assert usage.cache_creation_input_tokens == 0
        assert usage.cache_read_input_tokens == 900
        # Attempt counting stays at the orchestrating call site (merge.py),
        # so the callee must NOT bump api_calls.
        assert usage.api_calls == 0

    def test_offline_records_nothing(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "X is true.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "X is false.", content_reader=content_reader)
        usage = TokenUsage()
        detect_contradictions([m1, m2], None, usage=usage)
        assert usage.input_tokens == 0
        assert usage.cache_read_input_tokens == 0
        assert usage.api_calls == 0

    def test_detector_tags_c4_contradiction_surface(self, tmp_path: Path, content_reader) -> None:
        """Issue athenaeum#1289: the C4 detector is one of the six declared
        non-batched surfaces (batch.py's module docstring) -- this call site
        must always tag it, regardless of caller."""
        from athenaeum.models import SURFACE_C4_CONTRADICTION

        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "X is true.", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "X is false.", content_reader=content_reader)
        client = _fake_client(
            '{"detected": false, "conflict_type": null, '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": ""}'
        )
        client.messages.create.return_value.usage = MagicMock(
            input_tokens=120,
            output_tokens=30,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        usage = TokenUsage()
        detect_contradictions([m1, m2], client, usage=usage)
        assert usage.per_surface[SURFACE_C4_CONTRADICTION]["input_tokens"] == 120
        assert usage.per_surface[SURFACE_C4_CONTRADICTION]["output_tokens"] == 30
        # Same knob-tagging as before -- surface is an independent addition.
        assert usage.per_knob["classify"]["input_tokens"] == 120


class TestDetectionIncomplete:
    """Issue athenaeum#569 (H6): a detector give-up AFTER transient-error retries flags
    the verdict ``incomplete`` (so merge re-queues the cluster); a non-transient
    failure or a clean verdict does not."""

    def test_transient_giveup_flags_incomplete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        from athenaeum._retry import TransientAPIError

        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "A", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "B", content_reader=content_reader)
        client = MagicMock()

        def _giveup(_call, **_kw):
            raise TransientAPIError(5, RuntimeError("429 ×5"))

        monkeypatch.setattr("athenaeum.contradictions.with_retry", _giveup)
        result = detect_contradictions([m1, m2], client)
        assert result.detected is False
        assert result.rationale == "llm-unavailable"
        assert result.incomplete is True

    def test_nontransient_failure_not_incomplete(self, tmp_path: Path, content_reader) -> None:
        # A RuntimeError is non-transient: with_retry re-raises immediately (no
        # backoff sleep), and the degrade must NOT flag incomplete — re-running
        # will not cure it.
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "A", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "B", content_reader=content_reader)
        client = MagicMock()
        client.messages.create.side_effect = RuntimeError("api down")
        result = detect_contradictions([m1, m2], client)
        assert result.detected is False
        assert result.rationale == "llm-unavailable"
        assert result.incomplete is False

    def test_clean_verdict_not_incomplete(self, tmp_path: Path, content_reader) -> None:
        scope = tmp_path / "scope"
        m1 = _write_am(scope, "a.md", "A", content_reader=content_reader)
        m2 = _write_am(scope, "b.md", "B", content_reader=content_reader)
        client = _fake_client(
            '{"detected": false, "conflict_type": null, '
            '"members_involved": [], "conflicting_passages": [], '
            '"rationale": "no conflict"}'
        )
        result = detect_contradictions([m1, m2], client)
        assert result.detected is False
        assert result.incomplete is False
