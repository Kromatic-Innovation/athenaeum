# SPDX-License-Identifier: Apache-2.0
"""Integration across the athenaeum#715 phase-2 seams.

Each phase-2 module has its own unit suite, and each stubs its neighbours --
``tests/test_verdict_effects.py`` fakes :mod:`athenaeum.supersession`,
``tests/test_supersession.py`` never goes through
:func:`athenaeum.verdict_effects.apply_verdict_effect`. That is the right
shape for unit tests and it leaves exactly one thing unchecked: whether the
two modules actually fit together. These tests use the REAL modules on both
sides of every seam.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum.comparator import (
    VERDICT_CONTRADICTION,
    ComparatorPage,
    CompareOutcome,
    page_from_text,
)
from athenaeum.models import parse_frontmatter
from athenaeum.supersession import (
    SUPERSESSION_APPLIED,
    SUPERSESSION_QUEUE,
    decide_supersession,
    read_supersession_records,
)
from athenaeum.verdict_effects import apply_verdict_effect

ALICE: dict[str, Any] = {
    "type": "person",
    "iss": "https://accounts.example.com",
    "sub": "alice",
}
BOB: dict[str, Any] = {
    "type": "person",
    "iss": "https://accounts.example.com",
    "sub": "bob",
}

_AUTO_ON: dict[str, Any] = {
    "librarian": {"auto_supersession_enabled": True}
}


def _page(
    page_id: str,
    *,
    asserter: dict[str, Any] | None,
    observed_at: date,
    recorded_at: str,
    claim_kind: str = "fact",
    body: str = "the standing state is X",
) -> ComparatorPage:
    lines = ["---", f"name: {page_id}", f"claim_kind: {claim_kind}"]
    lines.append(f'observed_at: "{observed_at.isoformat()}"')
    lines.append(f'recorded_at: "{recorded_at}"')
    if asserter is not None:
        lines.append("asserter:")
        for key, value in asserter.items():
            lines.append(f"  {key}: {value}")
    lines += ["---", "", body, ""]
    return page_from_text(page_id, "\n".join(lines))


def _pair(
    *,
    winner_asserter: dict[str, Any] | None = ALICE,
    loser_asserter: dict[str, Any] | None = ALICE,
) -> tuple[ComparatorPage, ComparatorPage]:
    winner = _page(
        "winner-page",
        asserter=winner_asserter,
        observed_at=date(2026, 6, 1),
        recorded_at="2026-06-01T00:00:00+00:00",
        body="the standing state is Y",
    )
    loser = _page(
        "loser-page",
        asserter=loser_asserter,
        observed_at=date(2026, 1, 1),
        recorded_at="2026-01-01T00:00:00+00:00",
    )
    return winner, loser


def _contradiction(passages: list[str] | None = None) -> CompareOutcome:
    return CompareOutcome(
        verdict=VERDICT_CONTRADICTION,
        conflicting_passages=passages if passages is not None else ["says Y", "says X"],
        comparator_version="v1.gate2",
    )


NOW = datetime(2026, 7, 1, tzinfo=timezone.utc)



def _write_pair(
    wiki: Path, winner: ComparatorPage, loser: ComparatorPage
) -> tuple[Path, Path]:
    """Write both pages where the effect layer's enactment will find them."""
    wiki.mkdir(parents=True, exist_ok=True)
    winner_path, loser_path = wiki / "winner-page.md", wiki / "loser-page.md"
    winner_path.write_text(winner.text, encoding="utf-8")
    loser_path.write_text(loser.text, encoding="utf-8")
    return winner_path, loser_path


class TestVerdictEffectsReachesTheRealSupersession:
    """The seam the two unit suites both stub out."""

    def test_an_auto_supersedable_contradiction_reports_superseded(
        self, tmp_path: Path, open_test_store
    ) -> None:
        winner, loser = _pair()
        winner_path, loser_path = _write_pair(tmp_path, winner, loser)
        result = apply_verdict_effect(
            winner,
            loser,
            _contradiction(),
            store=open_test_store(tmp_path),
            path_a=winner_path,
            path_b=loser_path,
            config=_AUTO_ON,
            now=NOW,
        )
        assert result.action == "superseded"
        assert result.details["enacted"] is True
        # The loser page was really retired, the winner left alone.
        loser_meta, _ = parse_frontmatter(loser_path.read_text(encoding="utf-8"))
        assert loser_meta["superseded_by"] == "winner-page"
        assert winner_path.read_text(encoding="utf-8") == winner.text
        records = read_supersession_records(open_test_store(tmp_path))
        assert [r["action"] for r in records] == ["applied"]
        assert result.details["supersession_available"] is True
        assert result.details["winner_id"] == "winner-page"
        assert result.details["loser_id"] == "loser-page"
        assert result.details["located_passages"] == ["says Y", "says X"]

    def test_the_same_pair_queues_when_auto_supersession_is_off(
        self, tmp_path: Path, open_test_store
    ) -> None:
        # The ONLY difference from the test above is the config switch --
        # which is the whole point of it being a separate switch.
        winner, loser = _pair()
        result = apply_verdict_effect(
            winner,
            loser,
            _contradiction(),
            store=open_test_store(tmp_path),
            config={"librarian": {}},
            now=NOW,
        )
        assert result.action == "queued"
        assert result.details["supersession_available"] is True
        assert "auto_supersession_enabled" in result.details["blocked_by"]

    def test_a_cross_asserter_peer_conflict_queues_rather_than_picking_a_winner(
        self, tmp_path: Path, open_test_store
    ) -> None:
        # Neither side declares grants, so authority is EQUAL and route (a)
        # is unavailable -- athenaeum#715: "Equal-authority, uncorroborated,
        # cross-asserter conflicts always queue. Between peers, recency alone
        # is never truth."
        winner, loser = _pair(winner_asserter=ALICE, loser_asserter=BOB)
        result = apply_verdict_effect(
            winner,
            loser,
            _contradiction(),
            store=open_test_store(tmp_path),
            config=_AUTO_ON,
            now=NOW,
        )
        assert result.action == "queued"
        assert result.details["blocked_by"]

    def test_an_unlocated_contradiction_queues_through_the_real_module(
        self, tmp_path: Path, open_test_store
    ) -> None:
        # The silent-no-op trap, end to end: no located passage means there
        # is no claim to retire, so nothing may be enacted.
        winner, loser = _pair()
        result = apply_verdict_effect(
            winner,
            loser,
            _contradiction([]),
            store=open_test_store(tmp_path),
            config=_AUTO_ON,
            now=NOW,
        )
        assert result.action == "queued"
        assert "located" in result.details["blocked_by"]

    def test_deciding_writes_nothing_to_the_supersession_ledger(
        self, tmp_path: Path, open_test_store
    ) -> None:
        # decide_supersession is read-only; only enact_supersession writes.
        # With no page paths given, apply_verdict_effect cannot enact (it
        # queues), so no "applied" row exists: such a row must always be proof
        # a retirement happened, never a projection of one.
        winner, loser = _pair()
        apply_verdict_effect(
            winner,
            loser,
            _contradiction(),
            store=open_test_store(tmp_path),
            config=_AUTO_ON,
            now=NOW,
        )
        assert read_supersession_records(open_test_store(tmp_path)) == []


class TestDecisionAgreesWithTheEffectLayer:
    @pytest.mark.parametrize(
        ("winner_asserter", "loser_asserter", "expected_action"),
        [
            (ALICE, ALICE, SUPERSESSION_APPLIED),
            (ALICE, BOB, SUPERSESSION_QUEUE),
        ],
    )
    def test_effect_action_tracks_the_decision(
        self,
        tmp_path: Path,
        winner_asserter: dict[str, Any],
        loser_asserter: dict[str, Any],
        expected_action: str,
        open_test_store,
    ) -> None:
        winner, loser = _pair(winner_asserter=winner_asserter, loser_asserter=loser_asserter)
        winner_path, loser_path = _write_pair(tmp_path, winner, loser)
        outcome = _contradiction()
        decision = decide_supersession(
            winner, loser, outcome, store=open_test_store(tmp_path), config=_AUTO_ON, now=NOW
        )
        assert decision.action == expected_action
        result = apply_verdict_effect(
            winner,
            loser,
            outcome,
            store=open_test_store(tmp_path),
            path_a=winner_path,
            path_b=loser_path,
            config=_AUTO_ON,
            now=NOW,
        )
        assert result.action == (
            "superseded" if expected_action == SUPERSESSION_APPLIED else "queued"
        )
        loser_meta, _ = parse_frontmatter(loser_path.read_text(encoding="utf-8"))
        # Applied means the page is really retired; queued means it is not.
        assert ("superseded_by" in loser_meta) == (expected_action == SUPERSESSION_APPLIED)


class TestPhase2StaysDark:
    """The invariant ``tests/test_comparator.py::TestAC1LandedDark`` pins for
    the comparator core, extended to every phase-2 module.

    Issue athenaeum#715's cut-over authorizes exactly ONE new wiring: the
    wiki-page dedup pass (:mod:`athenaeum.wiki_dedupe`), whose own retired
    duplicate-detection algorithm this issue REPLACES outright (not run
    beside it — see that module's docstring). Every module below is still
    reachable ONLY from the comparator subsystem itself, the explicit opt-in
    ``athenaeum decisions recompare`` command, or that one authorized wiring —
    a future edit that wires one into any OTHER pipeline entry point without
    doing the same real replacement must break this test rather than quietly
    double the night's work.
    """

    # Issue athenaeum#1993: ``decision_answers.py`` is DELIBERATELY removed
    # from this tuple -- it is no longer fully dark. See
    # ``TestCoordinateAnswerLoopIsANarrowAuthorizedException`` below for the
    # replacement, NARROWER invariant that now applies to it instead of the
    # blanket one every other entry point here still gets.
    PIPELINE_ENTRY_POINTS = (
        "src/athenaeum/librarian.py",
        "src/athenaeum/compile_file.py",
        "src/athenaeum/run_bookkeeping.py",
        "src/athenaeum/memory_passes.py",
        "src/athenaeum/merge.py",
        "src/athenaeum/contradictions.py",
    )

    DARK_MODULES = (
        "comparator",
        "verdict_effects",
        "supersession",
        "recompare",
        # Issue athenaeum#716: the composition module that executes an
        # authorized duplicate-verdict auto-fold (imports verdict_effects +
        # pending_merges). Reachable only through the same authorized
        # wiki_dedupe.py wiring as verdict_effects itself -- a pipeline
        # entry point importing this directly would bypass that choke
        # point exactly as importing verdict_effects directly would.
        "auto_apply",
    )

    @staticmethod
    def _imported_module_names(source: str) -> set[str]:
        """Every dotted module name *source* actually IMPORTS, at any depth.

        AST-based rather than a substring scan, for the two reasons the
        sibling guard below
        (``TestCoordinateAnswerLoopIsANarrowAuthorizedException.
        test_the_remaining_dark_modules_are_still_dark``) already records for
        itself -- plus one this guard hit first:

        * a substring check cannot tell "mentioned in a docstring" from
          "imported" (issue athenaeum#1993's own reason);
        * ``"athenaeum.auto_apply" in source`` is **also true of
          ``athenaeum.auto_apply_proposals``** -- a different module, in a
          different epic (the athenaeum#719 self-tuning loop), on a
          different layer. The prefix collision made the old check
          structurally unable to allow ANY module whose name merely starts
          with a dark module's name, which is a false positive, not a
          finding. Caught 2026-10-09 wiring
          ``librarian._run_auto_apply_proposals_phase`` (issue
          athenaeum#719).

        ``ast.walk`` (not ``iter_child_nodes``) so a FUNCTION-LOCAL import --
        the shape every late nightly phase in ``librarian.py`` uses -- is
        caught exactly as a module-level one is. Nothing is weakened: a
        dotted reference that is not backed by an import cannot resolve at
        runtime, so "imports it" remains the only way to wire a module in.
        """
        import ast

        names: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module)
            elif isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
        return names

    @pytest.mark.parametrize("entry_point", PIPELINE_ENTRY_POINTS)
    def test_no_pipeline_entry_point_imports_a_phase_2_module(self, entry_point: str) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        source = (repo_root / entry_point).read_text(encoding="utf-8")
        imported = self._imported_module_names(source)
        for module in self.DARK_MODULES:
            assert f"athenaeum.{module}" not in imported, (
                f"{entry_point} imports athenaeum.{module} -- athenaeum#715's "
                "cut-over must REPLACE the old split paths, not run beside them"
            )

    def test_the_import_probe_can_actually_fail(self) -> None:
        """Positive control for the AST probe above, in both directions.

        A real import of a dark module IS detected, and the
        ``auto_apply`` / ``auto_apply_proposals`` prefix pair is NOT
        conflated -- so the fix that made this guard AST-based cannot have
        turned it into a check that passes no matter what.
        """
        repo_root = Path(__file__).resolve().parents[1]
        effects = (repo_root / "src/athenaeum/verdict_effects.py").read_text(encoding="utf-8")
        assert "athenaeum.supersession" in self._imported_module_names(effects)

        planted = self._imported_module_names(
            "from athenaeum.auto_apply import enact_verdict_effect\n"
        )
        assert "athenaeum.auto_apply" in planted

        sibling_only = self._imported_module_names(
            "from athenaeum.auto_apply_proposals import run_auto_apply_proposal_detection\n"
        )
        assert "athenaeum.auto_apply_proposals" in sibling_only
        assert "athenaeum.auto_apply" not in sibling_only


class TestCoordinateAnswerLoopIsANarrowAuthorizedException:
    """Issue athenaeum#1993 authorizes a SECOND, much narrower wiring than
    ``wiki_dedupe.py``'s (``TestPhase2StaysDark.test_wiki_dedupe_is_the_one_
    authorized_cut_over_wiring`` above): ``decision_answers.py`` may reach
    ``athenaeum.comparator`` (to mechanically re-compare a pair a human just
    answered a coordinate request for) and ``athenaeum.verdict_effects``
    (only :func:`~athenaeum.verdict_effects.parse_coordinate_batch_members`,
    to recover a queued batch's members) -- and ONLY those two, ONLY via a
    function-local (deferred) import inside the coordinate applier, never a
    module-level one. Every OTHER phase-2 module
    (``TestPhase2StaysDark.DARK_MODULES`` minus these two) stays exactly as
    dark for ``decision_answers.py`` as it is for every other entry point.
    """

    _STILL_DARK = (
        "supersession",
        "recompare",
        "auto_apply",
    )

    def test_the_remaining_dark_modules_are_still_dark(self) -> None:
        """AST-based, not a substring check (issue athenaeum#1993's own
        docstrings in ``decision_answers.py`` legitimately NAME
        ``athenaeum.recompare`` in prose -- explaining why it is NOT the
        re-compare seam used here -- without importing it; a substring
        check cannot tell "mentioned" from "imported")."""
        import ast

        repo_root = Path(__file__).resolve().parents[1]
        source = (repo_root / "src/athenaeum/decision_answers.py").read_text(
            encoding="utf-8"
        )
        dark_names = {f"athenaeum.{module}" for module in self._STILL_DARK}
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in dark_names:
                pytest.fail(f"decision_answers.py imports {node.module}")
            if isinstance(node, ast.Import):
                hit = dark_names & {alias.name for alias in node.names}
                assert not hit, f"decision_answers.py imports {hit}"

    def test_comparator_and_verdict_effects_are_imported_only_function_locally(
        self,
    ) -> None:
        import ast

        repo_root = Path(__file__).resolve().parents[1]
        source = (repo_root / "src/athenaeum/decision_answers.py").read_text(
            encoding="utf-8"
        )
        assert "athenaeum.comparator" in source
        assert "athenaeum.verdict_effects" in source
        tree = ast.parse(source)
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, ast.ImportFrom) and node.module in (
                "athenaeum.comparator",
                "athenaeum.verdict_effects",
            ):
                pytest.fail(
                    f"module-level import of {node.module} in decision_answers.py "
                    "-- athenaeum#1993 authorizes a function-local import only"
                )
            if isinstance(node, ast.Import):
                assert not any(
                    alias.name in ("athenaeum.comparator", "athenaeum.verdict_effects")
                    for alias in node.names
                )

    def test_wiki_dedupe_is_the_one_authorized_cut_over_wiring(self) -> None:
        """Issue athenaeum#715's cut-over: ``wiki_dedupe.py`` now imports the
        comparator core directly, replacing its own old algorithm — stated
        here as a positive assertion (not merely an omission from
        ``PIPELINE_ENTRY_POINTS`` above) so this authorized wiring is
        visible to a reader of this test file, not just absent from the
        forbidden list.

        Issue athenaeum#716: the verdict-ENACTMENT half of this wiring now goes
        through :mod:`athenaeum.auto_apply` (``enact_verdict_effect``)
        instead of calling ``athenaeum.verdict_effects.apply_verdict_effect``
        directly — that composition module is what executes an authorized
        duplicate-verdict auto-fold, and it imports ``verdict_effects``
        itself (see its own module docstring), so this is still the same
        one authorized choke point, not a second one."""
        repo_root = Path(__file__).resolve().parents[1]
        source = (repo_root / "src/athenaeum/wiki_dedupe.py").read_text(encoding="utf-8")
        assert "from athenaeum.comparator import" in source
        assert "from athenaeum.auto_apply import" in source

    def test_no_source_file_reads_the_removed_comparator_switch(self) -> None:
        """athenaeum#3367: page de-duplication is always on. No module under
        ``src/`` may reference ``resolve_comparator_enabled``, the
        ``comparator_enabled`` key or ``ATHENAEUM_COMPARATOR_ENABLED``, except
        the removed-keys / removed-env-vars tables in ``config.py`` that exist
        to print a notice. Checked with ``ast`` over every string constant,
        name and attribute, so a docstring cannot hide a live read."""
        import ast

        src_root = Path(__file__).resolve().parents[1] / "src" / "athenaeum"
        needles = ("comparator_enabled", "COMPARATOR_ENABLED")
        offenders: list[str] = []
        for path in sorted(src_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                text = None
                if isinstance(node, ast.Name):
                    text = node.id
                elif isinstance(node, ast.Attribute):
                    text = node.attr
                elif isinstance(node, ast.FunctionDef | ast.ImportFrom):
                    text = getattr(node, "name", None) or " ".join(
                        a.name for a in getattr(node, "names", [])
                    )
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    text = node.value
                if text and any(n in text for n in needles):
                    if path.name in ("config.py", "config_core.py") and text in (
                        "librarian.comparator_enabled",
                        "ATHENAEUM_COMPARATOR_ENABLED",
                    ):
                        continue
                    offenders.append(f"{path.name}:{getattr(node, 'lineno', '?')}")
        assert offenders == []
