# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the ``librarian.run()`` phase split (issue athenaeum#546).

``run()`` used to be a ~1,300-line god-function interleaving git
preconditions, config resolution, signal handling, deadline arming, spend
accounting, wiki-dedup, the tier loop, and auto-memory compile — all only
reachable end-to-end via a real (mocked-LLM) run. athenaeum#546 extracted each
``# ---`` section into a named phase function taking a shared
:class:`~athenaeum.librarian.RunContext`, so each phase is now importable
and testable in isolation.

This file covers the phases that were previously untestable without driving
a full ``run()``: the git/config preconditions gate, the several config
resolutions, VCS I/O, deadline arming, and the wiki-dedup phase's own
deadline check. The full end-to-end behavior (signal handling, the tier
loop, auto-memory, finalize return codes) stays covered by the existing
``test_librarian*.py`` suite, which now doubles as this refactor's
behavior-preservation guard — unchanged black-box assertions against the
public ``run()`` entry point.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from athenaeum.config import DEFAULT_LIBRARIAN_MAX_API_CALLS as DEFAULT_MAX_API_CALLS
from athenaeum.decisions import list_pending_decisions
from athenaeum.intake_audit import raise_unclaimed_files
from athenaeum.librarian import (
    _LIBRARIAN_ROUTED_KNOBS,
    _ROUTED_KNOB_PHASE_LABELS,
    BATCHABLE_KNOBS,
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_RUNTIME,
    DEGRADED_NO_API_KEY_PREFIX,
    EXIT_GRACEFUL_PARTIAL,
    REASON_SKIPPED_DEADLINE,
    RunContext,
    _arm_run_deadline,
    _comparator_dual_source,
    _degraded_phases_without_key,
    _render_run_summary,
    _resolve_run_config,
    _run_git_vcs_io,
    _run_intake_audit_phase,
    _run_preconditions,
    _run_raw_retention_phase,
    _run_rule_proposal_phase,
    _run_wiki_dedup_phase,
    librarian_batch_knob,
    unbatchable_knobs_enabled,
)
from athenaeum.provider import ProviderConfigError
from athenaeum.run_summary_log import SCAN_INPUTS_FIELD
from tests.conftest import FakeLLMClient, make_llm_response, make_llm_usage
from tests.test_rule_proposals import (
    _NOW,
    _SMALL_CONFIG,
    _draft_payload,
    _fake_client,
    _seed_deferred_rows,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )


def _git_init(root: Path) -> None:
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Phase Test")
    # ``git commit`` no-ops on an empty tree (e.g. a bare ``wiki/`` dir with
    # no tracked files, since git does not track empty directories) — seed a
    # placeholder so the initial commit always has something to commit.
    (root / ".gitkeep").write_text("", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "seed")


def _make_ctx(tmp_path: Path, **overrides) -> RunContext:
    """A minimal RunContext with sane defaults, mirroring how ``run()``
    constructs it before the phase calls."""
    knowledge_root = overrides.pop("knowledge_root", tmp_path / "knowledge")
    wiki_root = overrides.pop("wiki_root", knowledge_root / "wiki")
    raw_root = overrides.pop("raw_root", knowledge_root / "raw")
    defaults = dict(
        raw_root=raw_root,
        wiki_root=wiki_root,
        knowledge_root=knowledge_root,
        dry_run=False,
        max_files=None,
        max_api_calls=None,
        max_runtime=None,
        cluster_only=False,
        merge_only=False,
        strict_budget=False,
        batch_mode=None,
        retire=None,
        push_after_run=None,
        pull_before_run=None,
        projects_root=None,
        install_signal_handlers=False,
        changed_paths=None,
        full_compile=False,
        now=None,
        heartbeat=None,
        out_run_stats=None,
    )
    defaults.update(overrides)
    ctx = RunContext(**defaults)
    ctx.skip_entity_tiers = ctx.cluster_only or ctx.merge_only
    ctx.config = {}
    return ctx


# ---------------------------------------------------------------------------
# RunContext basics
# ---------------------------------------------------------------------------


class TestRunContext:
    def test_deadline_exceeded_false_when_disabled(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        assert ctx.run_deadline is None
        assert ctx.deadline_exceeded() is False

    def test_deadline_exceeded_true_once_past(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.run_deadline = 0.0  # already in the past (monotonic() > 0)
        assert ctx.deadline_exceeded() is True

    def test_tick_heartbeat_calls_injected_callback(self, tmp_path: Path) -> None:
        calls = []
        ctx = _make_ctx(tmp_path, heartbeat=lambda: calls.append(1))
        ctx.tick_heartbeat()
        ctx.tick_heartbeat()
        assert len(calls) == 2

    def test_tick_heartbeat_noop_when_none(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path, heartbeat=None)
        ctx.tick_heartbeat()  # must not raise

    def test_export_run_stats_populates_out_dict(self, tmp_path: Path) -> None:
        stats: dict = {}
        ctx = _make_ctx(tmp_path, out_run_stats=stats)
        ctx.beyond_window = 3
        ctx.deferred_refs = ["a.md", "b.md"]
        ctx.failed_files = ["c.md"]
        ctx.stuck_files = [{"ref": "d.md", "failures": 3, "action": "update:X", "error": "E"}]
        ctx.entity_budget_tripped = True
        ctx.processed_count = 5
        ctx.export_run_stats()
        assert stats == {
            "phase_durations": {},
            "beyond_window": 3,
            "deferred_refs": ["a.md", "b.md"],
            "failed_files": ["c.md"],
            # Issue athenaeum#663: stuck files exported as machine-detectable run state.
            "stuck_files": [{"ref": "d.md", "failures": 3, "action": "update:X", "error": "E"}],
            # Issue athenaeum#898: quarantined files exported as machine-detectable
            # run state, mirroring stuck_files above (empty here — none set).
            "quarantined_files": [],
            # Issue athenaeum#1185: refs skipped this run because they are still
            # within their exponential-backoff window, mirroring stuck_files/
            # quarantined_files above (empty here — none set).
            "backoff_skipped_files": [],
            # Issue athenaeum#2363 addendum: never-ingest raws held out of the
            # max_files intake window, mirroring backoff_skipped_files above
            # (empty here — none set).
            "never_ingest_held_out_files": [],
            # athenaeum#3316: files set aside for an unaccepted format version
            # (empty here — none set).
            "unsupported_format_files": [],
            # Issue athenaeum#1144: batch refs left running at the run deadline,
            # exported the same way (empty here — the batch transport is not
            # exercised by this unit test).
            "in_flight_refs": [],
            # Issue athenaeum#1145: refs collected from a PRIOR run's batch
            # (empty here — same reason).
            "collected_refs": [],
            # Issue athenaeum#1146: the pending-batch reconciliation tally
            # (empty here — no handles were reconciled).
            "batch_reconciliation": {},
            # Issue athenaeum#669: the entity-share yield (athenaeum#440) as
            # machine-detectable state.
            "entity_budget_tripped": True,
            "entity_files_claimed": 5,
            "entity_files_deferred": 2,
            # Issue athenaeum#899: the zero-yield alarm's verdict, exported
            # alongside the other run-state flags. ``None`` here — the
            # predicate is only evaluated by ``_run_finalize_phase``, which
            # this unit test never calls.
            "zero_yield": None,
            # Issue athenaeum#1283: the athenaeum#1135 zero-progress-refusal verdict,
            # exported the same way. ``None`` here for the same reason as
            # ``zero_yield`` above — ``ctx.librarian_refusal`` is only set by
            # ``_run_finalize_phase``.
            "librarian_refusal": None,
            # Issue athenaeum#1184: fan-out (matches) and "produced actions"
            # (files_acted) exported the same way — both 0 here since this
            # unit test never runs the entity loop that would populate them.
            "matched": 0,
            "files_acted": 0,
            # Issue athenaeum#1291: sources that had pending intake and got
            # zero slots in the max_files window — empty here, since this unit
            # test never runs the entity phase that fills a window.
            "starved_sources": [],
            # Issue athenaeum#1295: sources that had pending intake, nonzero
            # slots, and processed zero files — empty here for the same
            # reason as starved_sources above.
            "stalled_sources": [],
        }

    def test_mutation_through_context_is_visible_to_next_phase(
        self, tmp_path: Path
    ) -> None:
        """The dataclass must carry mutation BY REFERENCE, not snapshot —
        the spec's explicit gotcha. A field mutated by one "phase" (here
        simulated directly) must be visible to code that reads ctx after."""
        ctx = _make_ctx(tmp_path)
        ctx.total_created = 0
        _pretend_phase_mutates(ctx)
        assert ctx.total_created == 5
        assert ctx.deferred_refs == ["x.md"]


def _pretend_phase_mutates(ctx: RunContext) -> None:
    ctx.total_created += 5
    ctx.deferred_refs.append("x.md")


# ---------------------------------------------------------------------------
# _run_preconditions
# ---------------------------------------------------------------------------


class TestRunPreconditions:
    def test_bad_provider_config_returns_1(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        with patch(
            "athenaeum.librarian.resolve_provider",
            side_effect=ProviderConfigError("bad provider"),
        ):
            assert _run_preconditions(ctx) == 1

    def test_bad_rule_proposals_provider_config_returns_1_not_traceback(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#1174: ``rule_proposals`` is excluded from
        ``_LIBRARIAN_ROUTED_KNOBS`` (it is independently routed, mirroring
        ``topic``) but, unlike every routed knob, previously had NO preflight
        validation at all -- a bad ``llm.providers.rule_proposals`` value
        raised an uncaught ``ProviderConfigError`` the first time
        ``_run_rule_proposal_phase`` actually resolved it, instead of
        failing cleanly here. Uses the REAL ``resolve_provider`` (not
        mocked) so this exercises the actual validation path, not just the
        ``except`` clause's plumbing."""
        ctx = _make_ctx(tmp_path)
        ctx.config = {"llm": {"providers": {"rule_proposals": "not-a-real-provider"}}}
        assert _run_preconditions(ctx) == 1

    def test_bad_attribution_mode_config_returns_1_not_a_traceback(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#2220 (Seer PR review finding on PR athenaeum#2348): an
        unrecognized ``librarian.attribution.mode`` must fail HERE, at the
        same startup gate every other knob validates at, not the first
        time a per-file ``build_attribution_context`` call resolves it deep
        inside the entity loop. Uses the REAL ``resolve_attribution_mode``
        (not mocked), mirroring
        ``test_bad_rule_proposals_provider_config_returns_1_not_traceback``'s
        own real-resolver discipline."""
        ctx = _make_ctx(tmp_path)
        ctx.config = {"librarian": {"attribution": {"mode": "sometimes"}}}
        assert _run_preconditions(ctx) == 1

    def test_valid_attribution_mode_config_does_not_fail_preconditions(
        self, tmp_path: Path
    ) -> None:
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.config = {"librarian": {"attribution": {"mode": "enforce"}}}
        assert _run_preconditions(ctx) is None

    def test_preflight_failure_returns_1(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="claude-cli"),
            patch(
                "athenaeum.librarian.preflight_provider",
                return_value="claude binary missing",
            ),
        ):
            assert _run_preconditions(ctx) == 1

    def test_missing_api_key_returns_1_for_api_provider(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.api_key = None
        ctx.dry_run = False
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) == 1

    def test_missing_api_key_ok_on_dry_run(self, tmp_path: Path) -> None:
        """Issue athenaeum#1738 AC2: the dry-run exemption is NOT removed --
        a keyless dry run still passes preconditions and goes on to run
        its non-LLM phases."""
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.api_key = None
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) is None

    def test_missing_api_key_on_dry_run_warns_once_naming_key_and_phases(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Issue athenaeum#1738 AC1: the keyless dry run announces itself --
        exactly ONE warning, emitted from the preconditions gate (i.e.
        before any phase runs), naming both the environment variable and
        every phase that will therefore be skipped. Before this, the run
        produced a full report whose degraded phases were indistinguishable
        from real findings about the corpus."""
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.api_key = None
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="athenaeum")
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) is None

        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING
            and DEGRADED_NO_API_KEY_PREFIX in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "ANTHROPIC_API_KEY" in warnings[0]
        # Every routed knob's phase is named, so the reader knows exactly
        # which parts of the report to discount.
        for label in _ROUTED_KNOB_PHASE_LABELS.values():
            assert label in warnings[0]

    def test_dry_run_with_key_is_unchanged_and_silent(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Issue athenaeum#1738 AC4: a dry run WITH a resolvable key gains no
        new warning -- the athenaeum#1738 branch is reached only when the key
        is actually missing."""
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.api_key = "sk-test"
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="athenaeum")
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) is None
        assert not [
            r
            for r in caplog.records
            if DEGRADED_NO_API_KEY_PREFIX in r.getMessage()
        ]

    def test_claude_cli_dry_run_without_key_is_not_degraded(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The ``claude-cli`` backend authenticates via the ambient Claude
        Code login and needs no key (issue athenaeum#330) -- so a keyless dry
        run on it is not degraded and must not be warned about. Same
        ``provider == "api"`` condition the pre-athenaeum#1738 error branch
        already carried."""
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.api_key = None
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="athenaeum")
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="claude-cli"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) is None
        assert not [
            r
            for r in caplog.records
            if DEGRADED_NO_API_KEY_PREFIX in r.getMessage()
        ]

    def test_warning_does_not_emit_the_budget_trip_marker(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The bare token ``DEGRADED`` is already this codebase's greppable
        marker for a BUDGET trip (``Done (DEGRADED — budget exhausted)``),
        and ``tests/test_budget_deferred.py``'s negative controls are
        literally "no message contains DEGRADED". A missing credential is a
        different condition and must stay separately greppable, so the
        athenaeum#1738 warning must never emit that token."""
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.api_key = None
        caplog.clear()
        caplog.set_level(logging.WARNING, logger="athenaeum")
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) is None
        assert not any("DEGRADED" in r.getMessage() for r in caplog.records)

    def test_degraded_phase_labels_cover_every_routed_knob(self) -> None:
        """Issue athenaeum#1738: a sixth routed knob added without a label
        must fail HERE rather than silently dropping a phase from the
        warning whose whole job is to enumerate them."""
        assert set(_ROUTED_KNOB_PHASE_LABELS) == set(_LIBRARIAN_ROUTED_KNOBS)
        # ...and the rendered message lists them in pipeline order.
        assert _degraded_phases_without_key() == ", ".join(
            _ROUTED_KNOB_PHASE_LABELS[knob] for knob in _LIBRARIAN_ROUTED_KNOBS
        )

    def test_missing_wiki_root_returns_1(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        ctx = _make_ctx(tmp_path, knowledge_root=knowledge_root, dry_run=True)
        ctx.api_key = "sk-test"
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) == 1

    def test_missing_git_returns_1_when_not_dry_run(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=False
        )
        ctx.api_key = "sk-test"
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) == 1

    def test_skip_entity_tiers_bypasses_wiki_and_git_checks(
        self, tmp_path: Path
    ) -> None:
        """cluster_only/merge_only must not require wiki_root or .git to
        exist — mirrors the original ``not skip_entity_tiers`` guards."""
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        ctx = _make_ctx(
            tmp_path,
            knowledge_root=knowledge_root,
            wiki_root=knowledge_root / "nonexistent-wiki",
            dry_run=False,
            cluster_only=True,
        )
        ctx.skip_entity_tiers = True
        ctx.api_key = None
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) is None

    def test_all_checks_pass_returns_none_and_sets_provider(
        self, tmp_path: Path
    ) -> None:
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        _git_init(knowledge_root)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=False
        )
        ctx.api_key = "sk-test"
        with (
            patch("athenaeum.librarian.resolve_provider", return_value="api"),
            patch("athenaeum.librarian.preflight_provider", return_value=None),
        ):
            assert _run_preconditions(ctx) is None
        assert ctx.provider == "api"


# ---------------------------------------------------------------------------
# Per-knob provider overrides are now genuinely EFFECTIVE (issue athenaeum#841,
# finishing the athenaeum#786 routing seam). Supersedes the old
# TestWarnIfKnobProviderOverrideInert class this file used to carry: an
# override for one of the five librarian-pipeline knobs used to be
# accepted-but-inert (warned, no effect on the client actually used); it now
# changes which client serves that knob, and a bad value fails the run
# loudly at the SAME preflight gate as the global provider (rather than
# surfacing as a raw traceback later, when ``_arm_run_deadline`` builds that
# knob's client).
# ---------------------------------------------------------------------------


class TestPerKnobProviderOverridesAreEffective:
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for knob in (
            "CLASSIFY",
            "WRITE",
            "RESOLVE",
            "TOPIC",
            "REASONING_T1",
            "REASONING_T2",
        ):
            monkeypatch.delenv(f"ATHENAEUM_{knob}_LLM_PROVIDER", raising=False)
        monkeypatch.delenv("ATHENAEUM_LLM_PROVIDER", raising=False)

    def test_bad_per_knob_override_fails_preconditions_loudly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._clear_env(monkeypatch)
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.api_key = "sk-test"
        ctx.config = {"llm": {"providers": {"write": "not-a-real-provider"}}}
        with patch("athenaeum.librarian.preflight_provider", return_value=None):
            assert _run_preconditions(ctx) == 1

    def test_good_per_knob_overrides_pass_preconditions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._clear_env(monkeypatch)
        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        ctx = _make_ctx(
            tmp_path, knowledge_root=knowledge_root, wiki_root=wiki_root, dry_run=True
        )
        ctx.api_key = "sk-test"
        ctx.config = {"llm": {"providers": {"write": "claude-cli"}}}
        with patch("athenaeum.librarian.preflight_provider", return_value=None):
            assert _run_preconditions(ctx) is None

    def test_arm_run_deadline_builds_distinct_clients_per_knob_provider(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The core athenaeum#841 behavior: two knobs on different providers in
        ONE run get two DIFFERENT client objects, not one shared client."""
        self._clear_env(monkeypatch)
        ctx = _make_ctx(tmp_path, max_runtime=3600)
        ctx.provider = "api"
        ctx.config = {"llm": {"providers": {"write": "claude-cli"}}}
        ctx.api_key = "sk-test"

        with patch("athenaeum.provider._construct_client") as mock_construct:
            mock_construct.side_effect = lambda provider, **kw: object()
            _arm_run_deadline(ctx)

        assert ctx.knob_providers == {
            "classify": "api",
            "write": "claude-cli",
            "resolve": "api",
            "reasoning_t1": "api",
            "reasoning_t2": "api",
        }
        # ``write`` is on a DIFFERENT provider -> a DIFFERENT client object.
        assert ctx.write_client is not ctx.classify_client
        # classify/resolve/reasoning_t1/reasoning_t2 all share the global
        # provider -> the SAME cached client object (AC3: constructed per
        # DISTINCT provider, not per knob).
        assert ctx.classify_client is ctx.resolve_client
        assert ctx.classify_client is ctx.reasoning_t1_client
        assert ctx.classify_client is ctx.reasoning_t2_client

    def test_arm_run_deadline_single_client_with_no_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC6: a config with no ``llm.providers`` overrides constructs
        exactly ONE client shared by all five knobs — the pre-athenaeum#841
        single-``merge_client`` behavior, preserved byte-for-byte."""
        self._clear_env(monkeypatch)
        ctx = _make_ctx(tmp_path, max_runtime=3600)
        ctx.provider = "api"
        ctx.config = {}
        ctx.api_key = "sk-test"

        with patch("athenaeum.provider._construct_client") as mock_construct:
            mock_construct.side_effect = lambda provider, **kw: object()
            _arm_run_deadline(ctx)

        assert mock_construct.call_count == 1
        clients = {
            ctx.classify_client,
            ctx.write_client,
            ctx.resolve_client,
            ctx.reasoning_t1_client,
            ctx.reasoning_t2_client,
        }
        assert len(clients) == 1


# ---------------------------------------------------------------------------
# _resolve_run_config
# ---------------------------------------------------------------------------


class TestResolveRunConfig:
    def test_defaults_applied_when_all_none(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.provider = "api"
        assert _resolve_run_config(ctx) is None
        assert ctx.max_api_calls == DEFAULT_MAX_API_CALLS
        assert ctx.max_files == DEFAULT_MAX_FILES
        assert ctx.max_runtime == DEFAULT_MAX_RUNTIME
        assert ctx.batch_mode is False
        assert ctx.retire is True
        assert ctx.push_after_run is False
        assert ctx.pull_before_run is False
        # Issue athenaeum#1136: unset CLI arg + unset env resolves to the
        # unchanged pre-athenaeum#1136 default.
        assert ctx.run_type == "librarian"

    def test_explicit_args_win_over_defaults(self, tmp_path: Path) -> None:
        ctx = _make_ctx(
            tmp_path,
            max_api_calls=42,
            max_files=7,
            max_runtime=99,
            batch_mode=False,
            retire=False,
            push_after_run=True,
            pull_before_run=True,
        )
        ctx.provider = "api"
        ctx.run_type = "librarian-nightly"
        assert _resolve_run_config(ctx) is None
        assert ctx.max_api_calls == 42
        assert ctx.max_files == 7
        assert ctx.max_runtime == 99
        assert ctx.retire is False
        assert ctx.push_after_run is True
        assert ctx.pull_before_run is True
        # Issue athenaeum#1136: an explicit (non-None) value is left alone by
        # _resolve_run_config -- it does not overwrite an already-set run_type.
        assert ctx.run_type == "librarian-nightly"

    def test_run_type_resolved_from_env_when_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_RUN_TYPE", "librarian-nightly")
        ctx = _make_ctx(tmp_path)
        ctx.provider = "api"
        assert _resolve_run_config(ctx) is None
        assert ctx.run_type == "librarian-nightly"

    def test_run_type_blank_env_falls_through_to_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_RUN_TYPE", "   ")
        ctx = _make_ctx(tmp_path)
        ctx.provider = "api"
        assert _resolve_run_config(ctx) is None
        assert ctx.run_type == "librarian"

    def test_batch_mode_rejected_for_claude_cli_provider(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "claude-cli"
        assert _resolve_run_config(ctx) == 1

    def test_batch_mode_allowed_for_api_provider(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "api"
        assert _resolve_run_config(ctx) is None
        assert ctx.batch_mode is True

    # -- issue athenaeum#786 AC5: the guard checks the ``classify``/``write``
    # knobs' OWN resolved providers (batch.py's two execute_batch call
    # sites), not just ``ctx.provider`` -----------------------------------

    def test_batch_mode_rejected_when_write_knob_overridden_to_claude_cli(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "api"  # global default supports batching
        ctx.config = {"llm": {"providers": {"write": "claude-cli"}}}
        assert _resolve_run_config(ctx) == 1

    def test_batch_mode_rejected_when_classify_knob_overridden_to_claude_cli(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "api"
        ctx.config = {"llm": {"providers": {"classify": "claude-cli"}}}
        assert _resolve_run_config(ctx) == 1

    def test_batch_mode_allowed_when_unrelated_knob_overridden_to_claude_cli(
        self, tmp_path: Path
    ) -> None:
        # ``topic`` is not one of the two knobs the batch path serves — an
        # override there must not trip the guard.
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "api"
        ctx.config = {"llm": {"providers": {"topic": "claude-cli"}}}
        assert _resolve_run_config(ctx) is None
        assert ctx.batch_mode is True

    def test_batch_mode_no_per_knob_keys_matches_global_byte_identical(
        self, tmp_path: Path
    ) -> None:
        # AC6: a config with no ``llm.providers`` section resolves every knob
        # to ``ctx.provider`` — same outcome as the pre-athenaeum#786 single-check
        # guard for both the reject and allow cases.
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "claude-cli"
        ctx.config = {}
        assert _resolve_run_config(ctx) == 1

        ctx2 = _make_ctx(tmp_path, batch_mode=True)
        ctx2.provider = "api"
        ctx2.config = {}
        assert _resolve_run_config(ctx2) is None

    def test_zero_budget_is_valid_and_does_not_error(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path, max_api_calls=0)
        ctx.provider = "api"
        assert _resolve_run_config(ctx) is None
        assert ctx.max_api_calls == 0


# ---------------------------------------------------------------------------
# _run_git_vcs_io
# ---------------------------------------------------------------------------


class TestRunGitVcsIo:
    def test_captures_head_when_not_dry_run(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        (knowledge_root / "wiki").mkdir()
        _git_init(knowledge_root)
        expected_head = _git(
            knowledge_root, "rev-parse", "HEAD"
        ).stdout.strip()

        ctx = _make_ctx(tmp_path, knowledge_root=knowledge_root, dry_run=False)
        ctx.pull_before_run = False
        _run_git_vcs_io(ctx)
        assert ctx.head_at_start == expected_head

    def test_head_is_none_on_dry_run(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        _git_init(knowledge_root)

        ctx = _make_ctx(tmp_path, knowledge_root=knowledge_root, dry_run=True)
        ctx.pull_before_run = False
        _run_git_vcs_io(ctx)
        assert ctx.head_at_start is None

    def test_pull_invoked_before_head_capture_when_enabled(
        self, tmp_path: Path
    ) -> None:
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        _git_init(knowledge_root)

        ctx = _make_ctx(tmp_path, knowledge_root=knowledge_root, dry_run=False)
        ctx.pull_before_run = True
        calls: list[str] = []
        with patch(
            "athenaeum.librarian._maybe_pull_before_run",
            side_effect=lambda *a, **k: calls.append("pull"),
        ):
            _run_git_vcs_io(ctx)
        assert calls == ["pull"]
        assert ctx.head_at_start is not None


# ---------------------------------------------------------------------------
# _arm_run_deadline
# ---------------------------------------------------------------------------


class TestArmRunDeadline:
    def test_disabled_deadline_when_max_runtime_non_positive(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path, max_runtime=0)
        ctx.provider = "api"
        ctx.config = {}
        with patch("athenaeum.provider.build_llm_client", return_value=None):
            _arm_run_deadline(ctx)
        assert ctx.run_deadline is None

    def test_deadline_armed_when_max_runtime_positive(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path, max_runtime=3600)
        ctx.provider = "api"
        ctx.config = {}
        with patch("athenaeum.provider.build_llm_client", return_value=None):
            _arm_run_deadline(ctx)
        assert ctx.run_deadline is not None
        assert ctx.run_deadline > 0

    def test_subscription_covered_flag_set_for_claude_cli(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path, max_runtime=3600)
        ctx.provider = "claude-cli"
        ctx.config = {}
        with patch("athenaeum.provider.build_llm_client", return_value=None):
            _arm_run_deadline(ctx)
        assert ctx.usage.subscription_covered is True

    def test_subscription_covered_flag_unset_for_api(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path, max_runtime=3600)
        ctx.provider = "api"
        ctx.config = {}
        with patch("athenaeum.provider.build_llm_client", return_value=None):
            _arm_run_deadline(ctx)
        assert ctx.usage.subscription_covered is False

    def test_out_run_stats_seeded_with_defaults(self, tmp_path: Path) -> None:
        stats: dict = {}
        ctx = _make_ctx(tmp_path, max_runtime=3600, out_run_stats=stats)
        ctx.provider = "api"
        ctx.config = {}
        with patch("athenaeum.provider.build_llm_client", return_value=None):
            _arm_run_deadline(ctx)
        assert stats == {
            "beyond_window": 0,
            "deferred_refs": [],
            "failed_files": [],
        }

    def test_out_run_stats_not_overwritten_if_already_present(
        self, tmp_path: Path
    ) -> None:
        stats = {"beyond_window": 9, "deferred_refs": ["a"], "failed_files": ["b"]}
        ctx = _make_ctx(tmp_path, max_runtime=3600, out_run_stats=stats)
        ctx.provider = "api"
        ctx.config = {}
        with patch("athenaeum.provider.build_llm_client", return_value=None):
            _arm_run_deadline(ctx)
        assert stats == {
            "beyond_window": 9,
            "deferred_refs": ["a"],
            "failed_files": ["b"],
        }


# ---------------------------------------------------------------------------
# _run_wiki_dedup_phase
# ---------------------------------------------------------------------------


class TestRunWikiDedupPhase:
    def test_skips_dedup_when_wiki_root_missing(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        # wiki_root does not exist on disk.
        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges"
        ) as mock_dedup:
            result = _run_wiki_dedup_phase(ctx)
        mock_dedup.assert_not_called()
        assert result is None
        assert ctx.run_profile == []

    def test_runs_dedup_and_records_profile_when_wiki_root_present(
        self, tmp_path: Path
    ) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges"
        ) as mock_dedup:
            result = _run_wiki_dedup_phase(ctx)
        mock_dedup.assert_called_once()
        assert result is None
        assert len(ctx.run_profile) == 1
        assert ctx.run_profile[0][0] == "wiki-dedup"

    def test_dedup_exception_is_swallowed_and_still_profiled(
        self, tmp_path: Path
    ) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges",
            side_effect=RuntimeError("boom"),
        ):
            result = _run_wiki_dedup_phase(ctx)
        assert result is None  # swallowed, run continues
        assert len(ctx.run_profile) == 1

    def test_provider_misconfig_degrades_instead_of_aborting_the_phase(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Seer finding on PR athenaeum#1227: with the comparator ENABLED and a
        misconfigured provider, ``build_llm_client``'s ``ProviderConfigError``
        used to unwind to the phase's generic ``except Exception``, aborting
        the pass wholesale — including the deterministic Gate 1 work, which
        needs no LLM at all — and logging a misleading "wiki-page dedup pass
        failed". The CLI sibling (``_cmd_curate._cmd_dedupe_wiki_pages``)
        degrades instead of aborting; this phase must match it.
        """
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        ctx.config = {"librarian": {}}
        with (
            patch(
                "athenaeum.librarian.build_llm_client",
                side_effect=ProviderConfigError("unknown LLM provider 'gpt-9000'"),
            ),
            patch("athenaeum.wiki_dedupe.propose_wiki_page_merges") as mock_dedup,
            caplog.at_level(logging.WARNING),
        ):
            result = _run_wiki_dedup_phase(ctx)

        # The pass still ran, in degraded (Gate-1-only) mode.
        mock_dedup.assert_called_once()
        assert mock_dedup.call_args.kwargs["client"] is None
        assert result is None
        assert len(ctx.run_profile) == 1

        # ...and it did NOT report itself as a dedup failure.
        assert "wiki-page dedup pass failed" not in caplog.text
        assert "LLM provider misconfigured" in caplog.text

    def test_deadline_already_exceeded_stops_run_after_dedup(
        self, tmp_path: Path
    ) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        ctx = _make_ctx(
            tmp_path, wiki_root=wiki_root, knowledge_root=knowledge_root, dry_run=True
        )
        ctx.run_deadline = 0.0  # already elapsed
        ctx.max_runtime = 60
        with patch("athenaeum.wiki_dedupe.propose_wiki_page_merges"):
            result = _run_wiki_dedup_phase(ctx)
        assert result == EXIT_GRACEFUL_PARTIAL
        assert ctx.summary_emitted is True

    def test_deadline_not_exceeded_returns_none(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        ctx.run_deadline = None  # disabled
        with patch("athenaeum.wiki_dedupe.propose_wiki_page_merges"):
            result = _run_wiki_dedup_phase(ctx)
        assert result is None

    # -----------------------------------------------------------------
    # athenaeum#1679 (§3.10): comparator-domain run-summary dual-sourcing.
    # wiki_dedup_comparator_summary is what _comparator_dual_source reads
    # at the three librarian.py sites that populate the run-summary
    # "detector_haiku"/"escalations" counters.
    # -----------------------------------------------------------------

    def test_default_mock_return_leaves_comparator_summary_none(
        self, tmp_path: Path
    ) -> None:
        """An unconfigured mock (every OTHER test in this class) returns a
        MagicMock, not a list -- iterating ``action`` off it yields nothing
        and ctx.usage never moves, so the summary stays at its pre-phase
        default. Pins the exact "untouched" baseline the dual-sourcing
        tests below diff against."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        assert ctx.wiki_dedup_comparator_summary is None
        with patch("athenaeum.wiki_dedupe.propose_wiki_page_merges"):
            _run_wiki_dedup_phase(ctx)
        assert ctx.wiki_dedup_comparator_summary == {"gate2_calls": 0, "escalations": 0}

    def test_gate2_calls_is_the_usage_api_calls_delta(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)

        def _fake_dedup(*_a, usage=None, **_kw):
            # Simulate 3 real Gate 2 LLM calls made during this pass.
            if usage is not None:
                usage.api_calls += 3
            return []

        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", side_effect=_fake_dedup
        ):
            _run_wiki_dedup_phase(ctx)
        assert ctx.wiki_dedup_comparator_summary == {"gate2_calls": 3, "escalations": 0}

    def test_escalations_counts_only_queued_actions(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        decided = [
            {"pair": "a+b", "verdict": "contradiction", "action": "queued"},
            {"pair": "c+d", "verdict": "contradiction", "action": "superseded"},
            {"pair": "e+f", "verdict": "specialization", "action": "refines-written"},
            {"pair": "g+h", "verdict": "contradiction", "action": "queued"},
        ]
        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", return_value=decided
        ):
            _run_wiki_dedup_phase(ctx)
        assert ctx.wiki_dedup_comparator_summary == {"gate2_calls": 0, "escalations": 2}

    def test_pre_existing_usage_counts_do_not_leak_into_the_delta(
        self, tmp_path: Path
    ) -> None:
        """gate2_calls must be a DELTA, not the raw counter -- a run with
        prior LLM activity (entity tier, classify, etc.) before this phase
        must not misattribute that to the comparator."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        ctx.usage.api_calls = 40  # activity from an earlier phase

        def _fake_dedup(*_a, usage=None, **_kw):
            if usage is not None:
                usage.api_calls += 2
            return []

        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", side_effect=_fake_dedup
        ):
            _run_wiki_dedup_phase(ctx)
        assert ctx.wiki_dedup_comparator_summary == {"gate2_calls": 2, "escalations": 0}
        assert ctx.usage.api_calls == 42

    def test_exception_leaves_comparator_summary_none(self, tmp_path: Path) -> None:
        """Swallowed-exception path (test_dedup_exception_is_swallowed_and_
        still_profiled above): the summary must stay at its safe "didn't
        run" default, not a partially-computed value."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges",
            side_effect=RuntimeError("boom"),
        ):
            _run_wiki_dedup_phase(ctx)
        assert ctx.wiki_dedup_comparator_summary is None


class TestComparatorDualSource:
    """Direct unit coverage of ``_comparator_dual_source`` -- the exact
    function the three run-summary sites (``_run_merge_only_phase``'s
    "auto-memory" entry, and both branches of ``_run_auto_memory_phase``'s)
    use to fold ``ctx.wiki_dedup_comparator_summary`` into the pre-existing
    ``detector_haiku``/``escalations`` counters."""

    def test_none_summary_yields_zero(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        assert ctx.wiki_dedup_comparator_summary is None
        assert _comparator_dual_source(ctx, "gate2_calls") == 0
        assert _comparator_dual_source(ctx, "escalations") == 0

    def test_populated_summary_is_read_through(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.wiki_dedup_comparator_summary = {"gate2_calls": 5, "escalations": 2}
        assert _comparator_dual_source(ctx, "gate2_calls") == 5
        assert _comparator_dual_source(ctx, "escalations") == 2

    def test_missing_key_in_a_populated_summary_yields_zero(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.wiki_dedup_comparator_summary = {"gate2_calls": 1}
        assert _comparator_dual_source(ctx, "escalations") == 0


# ---------------------------------------------------------------------------
# _run_intake_audit_phase (issue athenaeum#836)
# ---------------------------------------------------------------------------


class TestUnclaimedAuditHandsTheStore:
    """athenaeum#3919: the audit and the shape-rule discovery read the compiled-exempt
    manifest through the run's store, not through the knowledge-root path."""

    def _ctx(self, tmp_path: Path, store):
        from athenaeum import storage

        (tmp_path / "wiki").mkdir(exist_ok=True)
        (tmp_path / "raw").mkdir(exist_ok=True)
        ctx = _make_ctx(
            tmp_path,
            knowledge_root=tmp_path,
            raw_root=tmp_path / "raw",
            wiki_root=tmp_path / "wiki",
            dry_run=True,
        )
        ctx.knowledge_res = storage.Resolved(store, None)
        return ctx

    def test_intake_audit_gets_the_store(self, tmp_path: Path, store, monkeypatch) -> None:
        import athenaeum.librarian as lib

        seen: list = []
        real = lib.run_intake_audit

        def _record(**kwargs):
            seen.append(kwargs.get("store"))
            return real(**kwargs)

        monkeypatch.setattr("athenaeum.librarian.run_intake_audit", _record)
        _run_intake_audit_phase(self._ctx(tmp_path, store))
        assert seen == [store]

    def test_shape_rule_discovery_gets_the_store(
        self, tmp_path: Path, store, monkeypatch
    ) -> None:
        import athenaeum.librarian as lib

        seen: list = []
        real = lib.discover_unclaimed_shape_rule_candidates

        def _record(*args, **kwargs):
            seen.append(kwargs.get("store"))
            return real(*args, **kwargs)

        monkeypatch.setattr(
            "athenaeum.librarian.discover_unclaimed_shape_rule_candidates", _record
        )
        lib._run_shape_rule_phase(self._ctx(tmp_path, store))
        assert seen == [store]

    def test_a_context_without_a_store_gets_the_store_its_root_names(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        seen: list = []
        import athenaeum.librarian as lib

        real = lib.run_intake_audit

        def _record(**kwargs):
            seen.append(kwargs.get("store"))
            return real(**kwargs)

        monkeypatch.setattr("athenaeum.librarian.run_intake_audit", _record)
        ctx = _make_ctx(tmp_path, dry_run=True)
        _run_intake_audit_phase(ctx)
        (given,) = seen
        assert given.directory() == ctx.knowledge_root


class TestRunIntakeAuditPhase:
    def test_no_unclaimed_files_leaves_empty_summary(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        _run_intake_audit_phase(ctx)
        assert ctx.intake_audit_summary == {
            "unclaimed_files": 0,
            "groups": 0,
            "raised_groups": 0,
            "raised_files": 0,
            "already_open_groups": 0,
        }
        assert not (ctx.wiki_root / "_pending_questions.md").exists()

    def test_unclaimed_file_raises_into_pending_questions(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        (ctx.raw_root / "daily-activity").mkdir(parents=True)
        (ctx.raw_root / "daily-activity" / "events.bak").write_text("{}\n")

        _run_intake_audit_phase(ctx)

        assert ctx.intake_audit_summary is not None
        assert ctx.intake_audit_summary["unclaimed_files"] == 1
        assert ctx.intake_audit_summary["raised_groups"] == 1
        pending = ctx.wiki_root / "_pending_questions.md"
        assert pending.exists()
        assert "unmatched extension" in pending.read_text()

    def test_dry_run_computes_counts_but_writes_nothing(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path, dry_run=True)
        (ctx.raw_root / "daily-activity").mkdir(parents=True)
        (ctx.raw_root / "daily-activity" / "events.bak").write_text("{}\n")

        _run_intake_audit_phase(ctx)

        assert ctx.intake_audit_summary is not None
        assert ctx.intake_audit_summary["unclaimed_files"] == 1
        assert ctx.intake_audit_summary["raised_groups"] == 0
        assert not (ctx.wiki_root / "_pending_questions.md").exists()

    def test_recognised_raw_file_raises_nothing(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        (ctx.raw_root / "sessions").mkdir(parents=True)
        (ctx.raw_root / "sessions" / "20260810T120000Z-abcdef01.md").write_text(
            "---\n---\nbody\n"
        )

        _run_intake_audit_phase(ctx)

        assert ctx.intake_audit_summary is not None
        assert ctx.intake_audit_summary["unclaimed_files"] == 0
        assert not (ctx.wiki_root / "_pending_questions.md").exists()


class TestRunIntakeAuditPhaseEquivalence:
    """athenaeum#2443 AC2: pins ``_run_intake_audit_phase``'s behaviour
    BEFORE it is changed to delegate to
    :func:`athenaeum.intake_audit.run_intake_audit`, so the refactor is
    proven behaviour-preserving rather than merely assumed so -- same
    ``intake_audit_summary`` and same raised pending-question text, on both
    a zero-unclaimed-files fixture and a multi-file one."""

    def test_raise_unclaimed_files_empty_list_matches_phases_early_return(
        self, tmp_path: Path, open_test_store: Any
    ) -> None:
        """The phase's current zero-unclaimed early return hard-codes an
        all-zero summary rather than calling ``raise_unclaimed_files``.
        Confirm the two are equivalent BEFORE relying on that for the
        refactor: an empty ``unclaimed`` list must make
        ``raise_unclaimed_files`` take its own early-return branch and
        produce the identical all-zero dict, writing nothing."""
        pending_path = tmp_path / "wiki" / "_pending_questions.md"
        summary = raise_unclaimed_files(
            pending_path, [], raw_store=open_test_store.for_directory(tmp_path / "raw").store
        )
        assert summary == {
            "unclaimed_files": 0,
            "groups": 0,
            "raised_groups": 0,
            "raised_files": 0,
            "already_open_groups": 0,
        }
        assert not pending_path.exists()

    def test_no_unclaimed_files_pins_summary(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        _run_intake_audit_phase(ctx)
        assert ctx.intake_audit_summary == {
            "unclaimed_files": 0,
            "groups": 0,
            "raised_groups": 0,
            "raised_files": 0,
            "already_open_groups": 0,
        }
        assert not (ctx.wiki_root / "_pending_questions.md").exists()

    def test_two_unclaimed_files_pin_summary_and_pending_blocks(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path)
        (ctx.raw_root / "daily-activity").mkdir(parents=True)
        (ctx.raw_root / "daily-activity" / "a.bak").write_text("{}\n")
        (ctx.raw_root / "daily-activity" / "b.bak").write_text("{}\n")

        _run_intake_audit_phase(ctx)

        assert ctx.intake_audit_summary == {
            "unclaimed_files": 2,
            "groups": 1,
            "raised_groups": 1,
            "raised_files": 2,
            "already_open_groups": 0,
        }
        pending = ctx.wiki_root / "_pending_questions.md"
        assert pending.exists()
        text = pending.read_text()
        assert "unmatched extension" in text
        assert "a.bak" in text
        assert "b.bak" in text


# ---------------------------------------------------------------------------
# _run_raw_retention_phase (issue athenaeum#1269 -- configurable per-file and
# per-source-tree raw-intake size ceilings; detect and report only)
# ---------------------------------------------------------------------------


class TestRunRawRetentionPhase:
    def test_no_thresholds_configured_reports_zero_summary(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path)
        (ctx.raw_root / "mural").mkdir(parents=True)
        (ctx.raw_root / "mural" / "big.json").write_bytes(b"x" * 5000)

        _run_raw_retention_phase(ctx)

        assert ctx.raw_retention_summary == {
            "raw-oversize-file": 0,
            "raw-oversize-source": 0,
            "oversize_files": [],
            "oversize_sources": [],
        }

    def test_per_source_aggregate_flagged_from_many_small_files(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.config = {
            "librarian": {"raw_retention": {"max_source_bytes": 20_000}}
        }
        for i in range(30):
            (ctx.raw_root / "mural").mkdir(parents=True, exist_ok=True)
            (ctx.raw_root / "mural" / f"r{i}.json").write_bytes(b"x" * 1000)

        _run_raw_retention_phase(ctx)

        assert ctx.raw_retention_summary is not None
        assert ctx.raw_retention_summary["raw-oversize-file"] == 0
        assert ctx.raw_retention_summary["raw-oversize-source"] == 1
        assert ctx.raw_retention_summary["oversize_sources"] == [
            {"source": "mural", "bytes": 30_000}
        ]

    def test_per_file_oversize_flagged_and_named(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.config = {"librarian": {"raw_retention": {"max_file_bytes": 1000}}}
        (ctx.raw_root / "sessions").mkdir(parents=True)
        (ctx.raw_root / "sessions" / "huge.md").write_bytes(b"x" * 5000)

        _run_raw_retention_phase(ctx)

        assert ctx.raw_retention_summary is not None
        assert ctx.raw_retention_summary["raw-oversize-file"] == 1
        assert ctx.raw_retention_summary["oversize_files"] == [
            {"path": "sessions/huge.md", "bytes": 5000}
        ]

    def test_no_raw_root_reports_zero_and_does_not_raise(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.config = {"librarian": {"raw_retention": {"max_file_bytes": 1}}}
        # ctx.raw_root deliberately never created.

        _run_raw_retention_phase(ctx)

        assert ctx.raw_retention_summary is not None
        assert ctx.raw_retention_summary["raw-oversize-file"] == 0

    def test_never_moves_or_removes_the_oversize_file(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)
        ctx.config = {
            "librarian": {
                "raw_retention": {"max_file_bytes": 100, "max_source_bytes": 100}
            }
        }
        fpath = ctx.raw_root / "mural" / "big.json"
        fpath.parent.mkdir(parents=True)
        fpath.write_bytes(b"x" * 5000)

        _run_raw_retention_phase(ctx)

        assert ctx.raw_retention_summary is not None
        assert ctx.raw_retention_summary["raw-oversize-file"] == 1
        assert ctx.raw_retention_summary["raw-oversize-source"] == 1
        # Detect-and-report only: the file is untouched, nothing moved it,
        # and no compiled-exempt row was written as a side effect.
        assert fpath.exists()
        assert fpath.stat().st_size == 5000
        assert not (ctx.knowledge_root / "_compiled_exempt.jsonl").exists()


# ---------------------------------------------------------------------------
# _run_rule_proposal_phase (issue athenaeum#1063 -- wires
# athenaeum.rule_proposals.run_rule_proposal_detection into the nightly run,
# closing the loop athenaeum#905 (detector) / athenaeum#921 (applier) opened)
# ---------------------------------------------------------------------------


def _rule_proposal_ctx(
    tmp_path: Path, *, count: int, config: dict, threshold: int = 3
) -> RunContext:
    """A RunContext whose wiki/raw roots already carry *count* deferred
    disposition rows for one shape (via ``_seed_deferred_rows``, which
    hardcodes ``tmp_path/"wiki"`` and ``tmp_path/"raw"``) -- so the caller
    only needs to choose the shape's row count and the phase's config."""
    wiki_root = tmp_path / "wiki"
    raw_root = tmp_path / "raw"
    _seed_deferred_rows(tmp_path, source="s", count=count, tier=None)
    ctx = _make_ctx(
        tmp_path,
        wiki_root=wiki_root,
        raw_root=raw_root,
        knowledge_root=tmp_path / "knowledge",
        now=_NOW,
    )
    ctx.provider = "api"
    ctx.config = config
    return ctx


def _rule_proposals_config(*, enabled: bool, threshold: int = 3) -> dict:
    return {
        "librarian": {
            "rule_proposals": {
                "enabled": enabled,
                "threshold": threshold,
                "window_days": 7,
                "exemplar_count": 2,
            }
        }
    }


class TestRunRuleProposalPhase:
    """Verification bar (athenaeum#1063): gate-off no-op, gate-on + threshold
    met proposes and reaches ``list_pending_decisions``, threshold not met
    is skipped even with the gate on, an expired deadline skips the phase,
    and the drafting call's tokens land in the spend ledger."""

    def test_noop_when_gate_off_by_default(self, tmp_path: Path) -> None:
        # No `librarian.rule_proposals.enabled` key at all -- the documented
        # default (config gate OFF).
        ctx = _rule_proposal_ctx(tmp_path, count=3, config=_SMALL_CONFIG)
        with patch("athenaeum.librarian.build_llm_client") as mock_build:
            _run_rule_proposal_phase(ctx)
        mock_build.assert_not_called()
        assert ctx.rule_proposals_summary is None
        assert ctx.usage.api_calls == 0

    def test_noop_when_gate_explicitly_false(self, tmp_path: Path) -> None:
        config = _rule_proposals_config(enabled=False)
        ctx = _rule_proposal_ctx(tmp_path, count=3, config=config)
        with patch("athenaeum.librarian.build_llm_client") as mock_build:
            _run_rule_proposal_phase(ctx)
        mock_build.assert_not_called()
        assert ctx.rule_proposals_summary is None
        assert ctx.usage.api_calls == 0

    def test_runs_and_proposes_when_gate_on_and_threshold_met(
        self, tmp_path: Path
    ) -> None:
        config = _rule_proposals_config(enabled=True, threshold=3)
        ctx = _rule_proposal_ctx(tmp_path, count=3, config=config)
        fake = _fake_client()
        with patch("athenaeum.librarian.build_llm_client", return_value=fake):
            _run_rule_proposal_phase(ctx)
        assert ctx.rule_proposals_summary is not None
        assert ctx.rule_proposals_summary["threshold_crossed"] == 1
        assert ctx.rule_proposals_summary["proposed"] == 1
        assert len(fake.calls) == 1  # exactly one drafting call

    def test_proposed_rule_reaches_list_pending_decisions(
        self, tmp_path: Path, open_test_store: Any
    ) -> None:
        """The JTBD athenaeum#1063 exists for: a `proposed-rule` decision must
        become visible through `list_pending_decisions` via the SAME wiring
        a real nightly run takes -- not merely via a direct call to
        `run_rule_proposal_detection` (which athenaeum#905's own tests already
        cover)."""
        config = _rule_proposals_config(enabled=True, threshold=3)
        ctx = _rule_proposal_ctx(tmp_path, count=3, config=config)
        fake = _fake_client()
        with patch("athenaeum.librarian.build_llm_client", return_value=fake):
            _run_rule_proposal_phase(ctx)
        decisions = list_pending_decisions(open_test_store.for_directory(ctx.wiki_root).store)
        assert any(d["type"] == "proposed-rule" for d in decisions)

    def test_skipped_when_threshold_not_met_even_with_gate_on(
        self, tmp_path: Path, open_test_store: Any
    ) -> None:
        config = _rule_proposals_config(enabled=True, threshold=3)
        # Only 2 deferred rows -- below the threshold of 3.
        ctx = _rule_proposal_ctx(tmp_path, count=2, config=config)
        fake = _fake_client()
        with patch("athenaeum.librarian.build_llm_client", return_value=fake):
            _run_rule_proposal_phase(ctx)
        assert ctx.rule_proposals_summary is not None
        assert ctx.rule_proposals_summary["threshold_crossed"] == 0
        assert ctx.rule_proposals_summary["proposed"] == 0
        assert fake.calls == []  # the model was never invoked
        decisions = list_pending_decisions(open_test_store.for_directory(ctx.wiki_root).store)
        assert all(d["type"] != "proposed-rule" for d in decisions)

    def test_deadline_already_expired_skips_phase(self, tmp_path: Path) -> None:
        config = _rule_proposals_config(enabled=True, threshold=3)
        ctx = _rule_proposal_ctx(tmp_path, count=3, config=config)
        ctx.run_deadline = 0.0  # already elapsed
        ctx.max_runtime = 60
        with patch("athenaeum.librarian.build_llm_client") as mock_build:
            _run_rule_proposal_phase(ctx)
        mock_build.assert_not_called()
        assert ctx.rule_proposals_summary == {"skipped_deadline_tripped": True}
        assert ctx.usage.api_calls == 0

    def test_deadline_tripped_flag_skips_phase(self, tmp_path: Path) -> None:
        """``ctx.deadline_tripped`` (set by an earlier phase, e.g. the entity
        tier loop) skips this phase even if ``ctx.run_deadline`` itself has
        not technically elapsed yet -- mirrors the auto-memory block's own
        guard at its call site in ``run()``."""
        config = _rule_proposals_config(enabled=True, threshold=3)
        ctx = _rule_proposal_ctx(tmp_path, count=3, config=config)
        ctx.deadline_tripped = True
        with patch("athenaeum.librarian.build_llm_client") as mock_build:
            _run_rule_proposal_phase(ctx)
        mock_build.assert_not_called()
        assert ctx.rule_proposals_summary == {"skipped_deadline_tripped": True}

    def test_spend_ledger_records_usage_for_the_drafting_call(
        self, tmp_path: Path
    ) -> None:
        """Consistent with the tier-2/3 call sites (``tiers.py``'s
        ``_record_usage``): the drafting call's tokens land in ``ctx.usage``
        tagged ``knob="rule_proposals"``, and the knob's resolved
        provider/model are recorded for the end-of-run per-knob-provider
        spend split (issue athenaeum#841)."""
        config = _rule_proposals_config(enabled=True, threshold=3)
        ctx = _rule_proposal_ctx(tmp_path, count=3, config=config)
        payload = json.dumps(_draft_payload())
        usage_obj = make_llm_usage(input_tokens=111, output_tokens=22)
        fake = FakeLLMClient(response=make_llm_response(payload, usage=usage_obj))
        with patch("athenaeum.librarian.build_llm_client", return_value=fake):
            _run_rule_proposal_phase(ctx)
        assert ctx.usage.api_calls == 1
        assert ctx.usage.per_knob["rule_proposals"]["input_tokens"] == 111
        assert ctx.usage.per_knob["rule_proposals"]["output_tokens"] == 22
        assert ctx.knob_providers["rule_proposals"] == "api"
        assert ctx.knob_models["rule_proposals"]  # resolved to a concrete model id


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ---------------------------------------------------------------------------
# Issue athenaeum#1175 — per-knob batch selection (``librarian.batch.<knob>``).
#
# Batch mode used to be GLOBAL: one flag for the whole run. But only two knobs
# are ever batched, and they shared it — so an operator could not batch the
# expensive ``write`` knob while keeping ``classify`` synchronous. ``write`` is
# ~99% of spend and is exactly where a 50% Batch API discount pays; ``classify``
# is cheap and is the knob whose latency the operator most wants interactive.
# It was both or neither.
# ---------------------------------------------------------------------------


class TestPerKnobBatchSelection:
    def test_an_explicit_knob_key_wins_over_the_run_level_default(self) -> None:
        config = {"librarian": {"batch": {"classify": False, "write": True}}}
        assert librarian_batch_knob(config, "classify", default=True) is False
        assert librarian_batch_knob(config, "write", default=False) is True

    def test_an_absent_knob_key_falls_back_to_batch_mode(self) -> None:
        """The compatibility contract: only ``batch_mode`` set == old behaviour."""
        assert librarian_batch_knob({}, "write", default=True) is True
        assert librarian_batch_knob({}, "write", default=False) is False
        # A ``librarian.batch`` section that names only ONE knob leaves the
        # other on the fallback rather than defaulting it off.
        config = {"librarian": {"batch": {"write": True}}}
        assert librarian_batch_knob(config, "classify", default=False) is False
        assert librarian_batch_knob(config, "classify", default=True) is True

    def test_a_non_bool_knob_value_falls_through_to_the_default(self) -> None:
        config = {"librarian": {"batch": {"write": "yes"}}}
        assert librarian_batch_knob(config, "write", default=False) is False

    def test_there_is_no_llm_batch_parent(self) -> None:
        """The key lives under ``librarian:``, deliberately not under ``llm:``.

        Batch is a property of how the librarian RUN is executed, not of the
        LLM routing layer — and putting it under ``llm.`` would separate it
        from ``librarian.batch_mode``, which it must fall back to. A config
        that guesses ``llm.batch`` is therefore inert, not a second spelling.
        """
        config = {"llm": {"batch": {"write": True}}}
        assert librarian_batch_knob(config, "write", default=False) is False

    def test_only_classify_and_write_are_batchable(self) -> None:
        assert BATCHABLE_KNOBS == ("classify", "write")
        assert unbatchable_knobs_enabled(
            {"librarian": {"batch": {"classify": True, "write": True}}}
        ) == []
        assert unbatchable_knobs_enabled(
            {"librarian": {"batch": {"topic": True, "resolve": True}}}
        ) == ["resolve", "topic"]

    def test_a_non_batchable_knob_set_false_is_not_an_error(self) -> None:
        """It states an accurate fact; refusing it would break a status-quo config."""
        assert unbatchable_knobs_enabled(
            {"librarian": {"batch": {"topic": False}}}
        ) == []


class TestPerKnobBatchSelectionResolution:
    def test_batch_mode_only_config_resolves_both_knobs_on(
        self, tmp_path: Path
    ) -> None:
        """AC: existing configs setting only ``batch_mode`` behave identically."""
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "api"
        assert _resolve_run_config(ctx) is None
        assert (ctx.batch_classify, ctx.batch_write) == (True, True)
        assert ctx.batch_mode is True

    def test_enabling_only_the_write_knob_makes_it_a_batch_run(
        self, tmp_path: Path
    ) -> None:
        """The motivating case: batch the expensive knob, nothing else.

        Without this, ``librarian.batch.write: true`` alone would resolve
        ``batch_mode`` off and the run would never reach the batch transport
        at all — the key would be silently inert.
        """
        ctx = _make_ctx(tmp_path)
        ctx.provider = "api"
        ctx.config = {"librarian": {"batch": {"write": True}}}
        assert _resolve_run_config(ctx) is None
        assert (ctx.batch_classify, ctx.batch_write) == (False, True)
        assert ctx.batch_mode is True

    def test_no_batch_mode_is_a_hard_off_that_yaml_cannot_defeat(
        self, tmp_path: Path
    ) -> None:
        """``--no-batch-mode`` documents itself as forcing the synchronous path."""
        ctx = _make_ctx(tmp_path, batch_mode=False)
        ctx.provider = "api"
        ctx.config = {"librarian": {"batch": {"write": True, "classify": True}}}
        assert _resolve_run_config(ctx) is None
        assert (ctx.batch_classify, ctx.batch_write) == (False, False)
        assert ctx.batch_mode is False

    def test_a_non_batchable_knob_enabled_refuses_the_run(
        self, tmp_path: Path
    ) -> None:
        """A config error, not a silent no-op."""
        ctx = _make_ctx(tmp_path)
        ctx.provider = "api"
        ctx.config = {"librarian": {"batch": {"topic": True}}}
        assert _resolve_run_config(ctx) == 1

    def test_claude_cli_on_an_UNBATCHED_knob_is_now_accepted(
        self, tmp_path: Path
    ) -> None:
        """The guard narrows from batch-CAPABLE knobs to batch-ENABLED ones.

        Subscription-path classification alongside a discounted batched write
        is a genuinely useful install shape that the global flag made
        unreachable — the old guard rejected the run outright.
        """
        ctx = _make_ctx(tmp_path)
        ctx.provider = "api"
        ctx.config = {
            "llm": {"providers": {"classify": "claude-cli"}},
            "librarian": {"batch": {"write": True}},
        }
        assert _resolve_run_config(ctx) is None
        assert (ctx.batch_classify, ctx.batch_write) == (False, True)

    def test_claude_cli_on_a_BATCHED_knob_is_still_rejected(
        self, tmp_path: Path
    ) -> None:
        """The failure the guard exists to catch is untouched."""
        ctx = _make_ctx(tmp_path)
        ctx.provider = "api"
        ctx.config = {
            "llm": {"providers": {"classify": "claude-cli"}},
            "librarian": {"batch": {"classify": True, "write": True}},
        }
        assert _resolve_run_config(ctx) == 1

    def test_global_batch_mode_with_claude_cli_classify_is_still_rejected(
        self, tmp_path: Path
    ) -> None:
        """No per-knob keys: both knobs batch, so the old rejection stands."""
        ctx = _make_ctx(tmp_path, batch_mode=True)
        ctx.provider = "api"
        ctx.config = {"llm": {"providers": {"classify": "claude-cli"}}}
        assert _resolve_run_config(ctx) == 1


class TestWikiDedupPhaseReportsItsOwnEarlyStop:
    """Issue athenaeum#2132 AC2: the ``wiki-dedup`` run-profile entry hard-coded
    ``reason=completed`` because (per athenaeum#1102) the phase had no
    yield/budget concept of its own. It has one now, and the entry must carry
    it — plus the two counts that say how much the phase left behind — so a
    starved night is legible in ``run_summary.jsonl`` instead of being
    inferred from a wall-clock figure.
    """

    def _profile_fields(self, ctx: RunContext) -> dict:
        assert len(ctx.run_profile) == 1
        phase, _secs, fields = ctx.run_profile[0]
        assert phase == "wiki-dedup"
        return fields

    def test_run_level_caps_are_passed_into_the_pass(self, tmp_path: Path) -> None:
        """The caps were never handed to the pair loop at all, which is why
        both were advisory. Pin the wiring, not just the reporting."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root, max_api_calls=150)
        # Far enough ahead that the post-phase boundary check below does not
        # trip and short-circuit the run before the assertions.
        deadline = time.monotonic() + 3600.0
        ctx.run_deadline = deadline
        with patch("athenaeum.wiki_dedupe.propose_wiki_page_merges") as mock_dedup:
            _run_wiki_dedup_phase(ctx)
        kwargs = mock_dedup.call_args.kwargs
        assert kwargs["max_api_calls"] == 150
        assert kwargs["deadline"] == deadline
        assert isinstance(kwargs["out_stop"], dict)

    @pytest.mark.parametrize("reason", ["budget", "deadline"])
    def test_early_stop_reason_and_pair_counts_reach_the_profile(
        self, tmp_path: Path, reason: str
    ) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root, max_api_calls=150)

        def _fake_dedup(*_a, out_stop=None, **_kw):
            if out_stop is not None:
                out_stop["reason"] = reason
                out_stop["pairs_examined"] = 41
                out_stop["pairs_remaining"] = 2278
            return []

        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", side_effect=_fake_dedup
        ):
            _run_wiki_dedup_phase(ctx)

        assert self._profile_fields(ctx) == {
            "reason": reason,
            "pairs_examined": 41,
            "pairs_remaining": 2278,
        }

    def test_completed_pass_reports_its_pair_counts_too(self, tmp_path: Path) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)

        def _fake_dedup(*_a, out_stop=None, **_kw):
            if out_stop is not None:
                out_stop.update(
                    {"reason": "completed", "pairs_examined": 7, "pairs_remaining": 0}
                )
            return []

        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", side_effect=_fake_dedup
        ):
            _run_wiki_dedup_phase(ctx)

        assert self._profile_fields(ctx) == {
            "reason": "completed",
            "pairs_examined": 7,
            "pairs_remaining": 0,
        }

    def test_dropped_conflicts_reach_the_profile(self, tmp_path: Path) -> None:
        """athenaeum#4158: pairs dropped by the conflict check are counted."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)

        def _fake_dedup(*_a, out_stop=None, **_kw):
            if out_stop is not None:
                out_stop.update(reason="completed", conflicts_dropped=2)
            return []

        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", side_effect=_fake_dedup
        ):
            _run_wiki_dedup_phase(ctx)

        assert self._profile_fields(ctx) == {"reason": "completed", "conflicts_dropped": 2}

    def test_pass_that_never_entered_its_loop_renders_the_bare_reason(
        self, tmp_path: Path
    ) -> None:
        """The default run (comparator disabled) publishes nothing, so the
        segment stays byte-identical to its pre-athenaeum#2132 shape — no
        ``pairs_examined=0 pairs_remaining=0`` tokens appearing on every
        night's summary line for a phase that did not run."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        with patch("athenaeum.wiki_dedupe.propose_wiki_page_merges"):
            _run_wiki_dedup_phase(ctx)
        assert self._profile_fields(ctx) == {"reason": "completed"}

    def test_exception_path_reports_failed(self, tmp_path: Path) -> None:
        """A pass that raised did not complete. It used to be reported
        ``completed``, which a later triggered tick took for a pass."""
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root)
        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges",
            side_effect=RuntimeError("boom"),
        ):
            _run_wiki_dedup_phase(ctx)
        assert self._profile_fields(ctx) == {"reason": "failed"}


class TestStarvedPhasesAreNamedNotOmitted:
    """Issue athenaeum#2132 AC3: a deadline trip rendered only the phases that
    got a turn. On the 2026-10-25 incident run that meant ``entity``,
    ``auto-memory``, ``retire``, ``reresolve`` and ``audit-nightly-drain``
    were simply ABSENT from ``run_summary.jsonl`` — indistinguishable from
    "disabled" or "this schema predates them", so nothing recorded that a
    night's raw intake never happened.
    """

    def _reasons(self, ctx: RunContext) -> dict[str, str]:
        return {phase: fields.get("reason") for phase, _secs, fields in ctx.run_profile}

    def test_trip_at_the_wiki_dedup_boundary_names_every_starved_phase(
        self, tmp_path: Path
    ) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        ctx = _make_ctx(
            tmp_path, wiki_root=wiki_root, knowledge_root=knowledge_root, dry_run=True
        )
        ctx.run_deadline = 0.0  # already elapsed
        ctx.max_runtime = 60
        with patch("athenaeum.wiki_dedupe.propose_wiki_page_merges"):
            result = _run_wiki_dedup_phase(ctx)

        assert result == EXIT_GRACEFUL_PARTIAL
        reasons = self._reasons(ctx)
        assert reasons["wiki-dedup"] == "completed"  # it DID run
        for starved in ("entity", "auto-memory", "retire", "reresolve",
                        "audit-nightly-drain"):
            assert reasons[starved] == REASON_SKIPPED_DEADLINE, starved

    def test_a_phase_that_already_ran_is_not_re_reported_as_starved(
        self, tmp_path: Path
    ) -> None:
        """A later trip (post-compile, after the entity/auto-memory phases
        have their own entries) must report only its own starved tail — the
        run profile is an ordered log, not a set, so a duplicate ``entity``
        row would double-count its seconds in ``total_secs``."""
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        ctx = _make_ctx(tmp_path, knowledge_root=knowledge_root, dry_run=True)
        ctx.max_runtime = 60
        ctx.run_profile.append(("entity", 4.2, {"reason": "deadline"}))
        ctx.run_profile.append(("auto-memory", 7.8, {"reason": "completed"}))

        assert ctx.stop_on_deadline("post-compile") == EXIT_GRACEFUL_PARTIAL

        phases = [phase for phase, _secs, _fields in ctx.run_profile]
        assert phases.count("entity") == 1
        assert phases.count("auto-memory") == 1
        reasons = self._reasons(ctx)
        assert reasons["entity"] == "deadline"  # its OWN reason, preserved
        assert reasons["auto-memory"] == "completed"
        for starved in ("retire", "reresolve", "audit-nightly-drain"):
            assert reasons[starved] == REASON_SKIPPED_DEADLINE, starved

    def test_starved_entries_are_zero_seconds(self, tmp_path: Path) -> None:
        """They consumed no wall clock, so ``total_secs`` (a plain sum over
        the profile) must be unchanged by naming them."""
        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        ctx = _make_ctx(tmp_path, knowledge_root=knowledge_root, dry_run=True)
        ctx.max_runtime = 60
        ctx.run_profile.append(("wiki-dedup", 16386.371, {"reason": "deadline"}))

        ctx.stop_on_deadline("post-compile (after athenaeum#290 wiki-dedup)")

        total = sum(secs for _phase, secs, _fields in ctx.run_profile)
        assert total == pytest.approx(16386.371)

    def test_the_starved_night_is_visible_in_the_rendered_line_and_the_ledger(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2132 AC2/AC3 at the surfaces the issue actually names
        — the ``librarian-run-summary`` line and the ``run_summary.jsonl``
        record — rather than only on the in-memory profile."""
        from athenaeum.librarian import _render_run_summary
        from athenaeum.run_summary_log import build_run_summary_ledger_record

        knowledge_root = tmp_path / "knowledge"
        knowledge_root.mkdir()
        ctx = _make_ctx(tmp_path, knowledge_root=knowledge_root, dry_run=True)
        ctx.max_runtime = 3600
        ctx.run_profile.append(
            (
                "wiki-dedup",
                16386.371,
                {"reason": "deadline", "pairs_examined": 3193, "pairs_remaining": 18847},
            )
        )

        ctx.stop_on_deadline("post-compile (after athenaeum#290 wiki-dedup)")

        line = _render_run_summary(ctx.run_profile)
        assert (
            "wiki-dedup secs=16386.371 reason=deadline pairs_examined=3193 "
            "pairs_remaining=18847" in line
        )
        for starved in ("entity", "auto-memory", "retire", "reresolve",
                        "audit-nightly-drain"):
            assert f"{starved} secs=0.000 reason=skipped-deadline" in line, starved

        record = build_run_summary_ledger_record(ctx.run_profile)
        assert record["phases"]["wiki-dedup"] == {
            "secs": 16386.371,
            "reason": "deadline",
            "pairs_examined": 3193,
            "pairs_remaining": 18847,
        }
        assert record["phases"]["entity"] == {
            "secs": 0.0,
            "reason": REASON_SKIPPED_DEADLINE,
        }


# ---------------------------------------------------------------------------
# athenaeum#3919: which root a phase hands a callee (store or directory)
# ---------------------------------------------------------------------------


def _other_store(root: Path):
    """A second files-backed store, over *root* (the ``store`` fixture's recipe)."""
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        return storage.open_facade({"storage": {"history": "none"}}, root, create=True)


def _roots_ctx(tmp_path: Path, knowledge_res, wiki_res, raw_res):
    from types import SimpleNamespace

    return SimpleNamespace(
        knowledge_root=tmp_path,
        wiki_root=tmp_path / "surface-wiki",
        raw_root=tmp_path / "surface-raw",
        knowledge_res=knowledge_res,
        wiki_res=wiki_res,
        raw_res=raw_res,
    )


class TestRootRouting:
    """The trap-1 guard: a wiki or raw root that is not the knowledge store's own
    default location reaches a callee as its directory, never as the store (whose
    ``<root>/wiki`` it would otherwise stand for)."""

    def test_a_store_and_a_surface_location_reach_the_surface_wiki(self, store) -> None:
        """A helper given a store and a surface's ``location=`` reads and writes that
        surface's wiki, never the store's default one (athenaeum#3919)."""
        from athenaeum.librarian import (
            _load_quarantine_candidates,
            _root_arg,
            _write_quarantine_candidates,
        )

        surface = store.directory("wiki", location="excluded")
        assert surface != store.directory("wiki")
        assert _root_arg(store, "wiki_root", location="excluded") == surface
        ledger = {"raw/a.md": {"violations": 2}}
        _write_quarantine_candidates(store, ledger, location="excluded")
        assert _load_quarantine_candidates(store, location="excluded") == ledger
        assert _load_quarantine_candidates(store) == {}

    def test_the_knowledge_stores_default_wiki_and_raw_pass_the_store(
        self, tmp_path: Path, store
    ) -> None:
        from athenaeum import storage
        from athenaeum.librarian import _knowledge_arg, _one_store, _wiki_arg

        default = storage.DEFAULT_ADAPTER_NAME
        ctx = _roots_ctx(
            tmp_path,
            storage.Resolved(store, None),
            storage.Resolved(store, default),
            storage.Resolved(store, default),
        )
        assert _knowledge_arg(ctx) is store
        assert _wiki_arg(ctx) is store
        assert _one_store(ctx) is store

    def test_a_surface_wiki_or_raw_falls_back_to_the_directory(
        self, tmp_path: Path, store
    ) -> None:
        from athenaeum import storage
        from athenaeum.librarian import _one_store, _wiki_arg

        ctx = _roots_ctx(
            tmp_path,
            storage.Resolved(store, None),
            storage.Resolved(store, "a-surface"),
            storage.Resolved(store, "a-surface"),
        )
        assert _wiki_arg(ctx) == tmp_path / "surface-wiki"
        assert _one_store(ctx) is None
        assert _one_store(ctx, raw=False) is None

    def test_a_wiki_or_raw_of_another_store_falls_back_to_the_directory(
        self, tmp_path: Path, store
    ) -> None:
        from athenaeum import storage
        from athenaeum.librarian import _one_store, _wiki_arg

        other = _other_store(tmp_path / "elsewhere")
        default = storage.DEFAULT_ADAPTER_NAME
        ctx = _roots_ctx(
            tmp_path,
            storage.Resolved(store, None),
            storage.Resolved(other, default),
            storage.Resolved(other, default),
        )
        assert _wiki_arg(ctx) == tmp_path / "surface-wiki"
        assert _one_store(ctx) is None

    def test_a_context_without_resolved_roots_passes_the_directories(
        self, tmp_path: Path
    ) -> None:
        from types import SimpleNamespace

        from athenaeum.librarian import _knowledge_arg, _one_store, _wiki_arg

        ctx = SimpleNamespace(
            knowledge_root=tmp_path, wiki_root=tmp_path / "wiki", raw_root=tmp_path / "raw"
        )
        assert _knowledge_arg(ctx) == tmp_path
        assert _wiki_arg(ctx) == tmp_path / "wiki"
        assert _one_store(ctx) is None

    def test_only_a_root_given_as_a_store_is_kept(self, tmp_path: Path, store) -> None:
        from athenaeum import storage
        from athenaeum.librarian import _given_store_res

        assert _given_store_res(tmp_path / "wiki", "wiki_root") is None
        assert _given_store_res(tmp_path, "knowledge_root") is None
        assert _given_store_res(None, "raw_root") is None
        res = _given_store_res(store, "wiki_root")
        assert res == storage.Resolved(store, storage.DEFAULT_ADAPTER_NAME)
        assert _given_store_res(store, "knowledge_root") == storage.Resolved(store, None)


# ---------------------------------------------------------------------------
# _run_wiki_dedup_phase: its own time limit (athenaeum#4135)
# ---------------------------------------------------------------------------


class TestWikiDedupPhaseLimit:
    """The pass gets ``share * max_runtime`` from its own start, never more than
    the run deadline, and the summary says which of the two stopped it."""

    @staticmethod
    def _ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **overrides) -> RunContext:
        monkeypatch.delenv("ATHENAEUM_WIKI_DEDUP_RUNTIME_SHARE", raising=False)
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki_root, **overrides)
        ctx.max_runtime = 1000
        ctx.run_deadline = time.monotonic() + 1000
        return ctx

    @staticmethod
    def _fake_pass(seen: dict, *, reason: str = "deadline"):
        def _fake(*_a, deadline=None, out_stop=None, **_k):
            seen["deadline"] = deadline
            out_stop.update(reason=reason, pairs_examined=7, pairs_remaining=19000)
            return []

        return _fake

    def test_pass_gets_a_deadline_below_the_run_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = self._ctx(tmp_path, monkeypatch)
        seen: dict = {}
        monkeypatch.setattr(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", self._fake_pass(seen)
        )
        before = time.monotonic()
        assert _run_wiki_dedup_phase(ctx) is None
        after = time.monotonic()
        assert seen["deadline"] < ctx.run_deadline
        # Default share 0.25 of max_runtime 1000, counted from the phase start.
        assert before + 250 <= seen["deadline"] <= after + 250

    def test_backlog_over_the_limit_lets_the_run_continue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = self._ctx(tmp_path, monkeypatch)
        monkeypatch.setattr(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", self._fake_pass({})
        )
        assert _run_wiki_dedup_phase(ctx) is None
        assert ctx.summary_emitted is False

    def test_phase_limit_reason_when_the_phase_limit_bound(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = self._ctx(tmp_path, monkeypatch)
        monkeypatch.setattr(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", self._fake_pass({})
        )
        _run_wiki_dedup_phase(ctx)
        name, _secs, fields = ctx.run_profile[0]
        assert name == "wiki-dedup"
        assert fields == {
            "reason": "phase-limit",
            "pairs_examined": 7,
            "pairs_remaining": 19000,
        }
        assert "reason=phase-limit" in _render_run_summary(ctx.run_profile)

    def test_deadline_reason_when_the_run_deadline_bound(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = self._ctx(tmp_path, monkeypatch)
        # Run deadline is nearer than the 250s phase limit.
        ctx.run_deadline = time.monotonic() + 10
        seen: dict = {}
        monkeypatch.setattr(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", self._fake_pass(seen)
        )
        _run_wiki_dedup_phase(ctx)
        assert seen["deadline"] == ctx.run_deadline
        assert ctx.run_profile[0][2]["reason"] == "deadline"
        assert "reason=deadline" in _render_run_summary(ctx.run_profile)

    def test_disabled_share_keeps_the_run_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = self._ctx(tmp_path, monkeypatch)
        ctx.config = {"librarian": {"wiki_dedup_runtime_share": 0}}
        seen: dict = {}
        monkeypatch.setattr(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges", self._fake_pass(seen)
        )
        _run_wiki_dedup_phase(ctx)
        assert seen["deadline"] == ctx.run_deadline
        assert ctx.run_profile[0][2]["reason"] == "deadline"

    def test_other_reasons_are_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = self._ctx(tmp_path, monkeypatch)
        monkeypatch.setattr(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges",
            self._fake_pass({}, reason="budget"),
        )
        _run_wiki_dedup_phase(ctx)
        assert ctx.run_profile[0][2]["reason"] == "budget"


def test_a_wiki_dedup_spend_ceiling_stop_is_marked_degraded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """athenaeum#4228: the same marker other spend-ceiling refusals log."""
    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    ctx = _make_ctx(tmp_path, wiki_root=wiki_root)

    def _stopped(*_a: object, out_stop: dict, **_kw: object) -> list:
        out_stop.update(reason="spend-ceiling", pairs_examined=1, pairs_remaining=5)
        return []

    with (
        patch("athenaeum.wiki_dedupe.propose_wiki_page_merges", side_effect=_stopped),
        caplog.at_level(logging.ERROR),
    ):
        _run_wiki_dedup_phase(ctx)

    assert "librarian-run-degraded reason=spend-ceiling phase=wiki-dedup" in caplog.text
    assert ctx.run_profile[0][2]["reason"] == "spend-ceiling"


@pytest.mark.parametrize("waiting", [3, 0])
def test_a_wiki_dedup_pass_with_waiting_pairs_records_no_fingerprint(
    tmp_path: Path, waiting: int
) -> None:
    """athenaeum#4226: an unchanged wiki must not skip the pairs still waiting."""
    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    ctx = _make_ctx(tmp_path, wiki_root=wiki_root)

    def _passed(*_a: object, out_stop: dict, **_kw: object) -> list:
        out_stop.update(reason="completed", pairs_examined=5, pairs_remaining=0)
        if waiting:
            out_stop["pairs_waiting"] = waiting
        return []

    with (
        patch("athenaeum.wiki_dedupe.propose_wiki_page_merges", side_effect=_passed),
        patch("athenaeum.librarian._scan_inputs", return_value={SCAN_INPUTS_FIELD: "f"}),
    ):
        _run_wiki_dedup_phase(ctx)

    fields = ctx.run_profile[0][2]
    assert fields.get("pairs_waiting", 0) == waiting
    assert (SCAN_INPUTS_FIELD in fields) is (waiting == 0)


def test_the_wiki_dedup_pass_is_told_the_provider_its_client_talks_to(tmp_path: Path) -> None:
    """athenaeum#4228: the provider picks the unit of the spend ceiling."""
    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    ctx = _make_ctx(tmp_path, wiki_root=wiki_root)

    with (
        patch("athenaeum.librarian.resolve_provider", return_value="claude-cli"),
        patch("athenaeum.librarian.build_llm_client"),
        patch("athenaeum.wiki_dedupe.propose_wiki_page_merges", return_value=[]) as pass_,
    ):
        _run_wiki_dedup_phase(ctx)

    assert pass_.call_args.kwargs["provider"] == "claude-cli"
