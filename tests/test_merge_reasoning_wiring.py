# SPDX-License-Identifier: Apache-2.0
"""The T1 reasoning-tier screen wired into the merge path (issue athenaeum#518).

Before this, `reasoning_tiers.run_reasoning_pipeline` had no production caller
(`DEFAULT_TIER_CHAIN = ()`). `reasoning_screens.t1_screen_rejects_merge_proposal`
is the wiring: at the merge-proposal seam, a confident T1 reject drops the proposal
before it reaches the human queue, gated behind the opt-in
`reasoning_tier_auditing_enabled` flag (default OFF), with the spend ceiling
(athenaeum#568) respected and the reject surfaced for the calibration audit loop (athenaeum#438).

Re-pointed by issue athenaeum#1257: the screen moved from ``athenaeum.merge`` to
``athenaeum.reasoning_screens`` (so retiring merge.py's C4 lane cannot orphan
it). Every assertion below is unchanged — this file proves the MOVE preserved
the behaviour verbatim, including the ``spend.ceiling_tripped`` degrade path
that used to be asserted through ``merge.spend``.

``TestT1ScreenGuards`` additionally pins issue athenaeum#1620 AC1's reproduction:
each of the four pre-tier gates now records ITS OWN named reason in the
process-global T1 census (``athenaeum.t1_census``) rather than collapsing
into one silent ``return False`` — in particular
``test_disabled_is_a_noop`` is the concrete repro athenaeum#1620 AC1 asks for
("enabled=False produces the T1_SKIP_DISABLED reason and no client call").
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum import reasoning_screens as screens_mod
from athenaeum.calibration import (
    AUDIT_KIND,
    calibration_summary,
    read_calibration_ledger,
)
from athenaeum.models import TokenUsage
from athenaeum.reasoning_screens import t1_screen_rejects_merge_proposal
from athenaeum.t1_census import (
    T1_SKIP_CEILING,
    T1_SKIP_DISABLED,
    T1_SKIP_DRY_RUN,
    T1_SKIP_NO_CLIENT,
    T1_SKIP_NO_MEMBERS,
    get_t1_census,
)

# High sample rates so a T1 reject is always surfaced to the audit ledger.
_SAMPLE_CFG = {
    "librarian": {
        "audit_sample_rate_t1_rejects": 1.0,
        "audit_sample_rate_t2_approvals": 1.0,
    }
}


def _write_source(
    path: Path, *, name: str, memory_class: str | None, body: str = "A short body."
) -> str:
    lines = ["---", f"name: {name}"]
    if memory_class is not None:
        lines.append(f"memory_class: {memory_class}")
    lines.append("---")
    path.write_text("\n".join(lines) + "\n" + body + "\n", encoding="utf-8")
    return str(path)


def _mock_client(response_text: str) -> MagicMock:
    client = MagicMock()
    resp = MagicMock()
    resp.content = [MagicMock(text=response_text)]
    client.messages.create.return_value = resp
    return client


_OPENER = None


@pytest.fixture(autouse=True)
def _store_opener(open_test_store):
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _wiki(tmp_path: Path) -> Path:
    w = tmp_path / "wiki"
    w.mkdir(exist_ok=True)
    return w


def _cross_class_paths(tmp_path: Path) -> list[str]:
    """Two sources with distinct memory_class → a DETERMINISTIC T1 reject
    (no model call needed)."""
    return [
        _write_source(tmp_path / "a.md", name="Alpha", memory_class="fact"),
        _write_source(tmp_path / "b.md", name="Beta", memory_class="guideline"),
    ]


def _screen(tmp_path: Path, *, member_paths: list[str] | None = None, **overrides):
    if member_paths is None:
        member_paths = _cross_class_paths(tmp_path)
    kwargs = dict(
        member_paths=member_paths,
        merge_target_name="Alpha",
        cluster_id="c1",
        client=MagicMock(),
        usage=TokenUsage(),
        store=_OPENER.for_directory(_wiki(tmp_path)).store,
        config=_SAMPLE_CFG,
        provider="claude-cli",
        authority_manifest=None,
        enabled=True,
        dry_run=False,
    )
    kwargs.update(overrides)
    return t1_screen_rejects_merge_proposal(**kwargs), kwargs


class TestT1ScreenGuards:
    def test_disabled_is_a_noop(self, tmp_path: Path) -> None:
        """Issue athenaeum#1620 AC1 reproduction: ``enabled=False`` produces the
        ``T1_SKIP_DISABLED`` census reason and makes no client call — the
        surviving reason athenaeum#1620's own elimination analysis names for why
        the cluster path's measured proposals produced no T1 call."""
        client = MagicMock()
        dropped, _ = _screen(tmp_path, enabled=False, client=client)
        assert dropped is False
        client.messages.create.assert_not_called()
        census = get_t1_census()
        assert census.screened == 0
        assert census.unscreened_by_reason == {T1_SKIP_DISABLED: 1}

    def test_no_client_is_a_noop(self, tmp_path: Path) -> None:
        dropped, _ = _screen(tmp_path, client=None)
        assert dropped is False
        assert get_t1_census().unscreened_by_reason == {T1_SKIP_NO_CLIENT: 1}

    def test_dry_run_is_a_noop(self, tmp_path: Path) -> None:
        client = MagicMock()
        dropped, _ = _screen(tmp_path, dry_run=True, client=client)
        assert dropped is False
        client.messages.create.assert_not_called()
        assert get_t1_census().unscreened_by_reason == {T1_SKIP_DRY_RUN: 1}

    def test_empty_members_is_a_noop(self, tmp_path: Path) -> None:
        dropped, _ = _screen(tmp_path, member_paths=[])
        assert dropped is False
        assert get_t1_census().unscreened_by_reason == {T1_SKIP_NO_MEMBERS: 1}

    def test_pretier_reason_priority_matches_original_short_circuit_order(
        self, tmp_path: Path
    ) -> None:
        """``enabled`` beats ``client`` beats ``dry_run`` beats ``member_paths``
        — the same left-to-right order the original collapsed
        ``if not (enabled and client is not None and not dry_run and
        member_paths)`` boolean short-circuited in, so the athenaeum#1620 refactor
        changed only what is observable, never which combinations return
        early."""
        dropped, _ = _screen(
            tmp_path, enabled=False, client=None, dry_run=True, member_paths=[]
        )
        assert dropped is False
        assert get_t1_census().unscreened_by_reason == {T1_SKIP_DISABLED: 1}


class TestT1ScreenDecision:
    def test_deterministic_reject_drops_counts_and_samples(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(screens_mod.spend, "ceiling_tripped", lambda *a, **k: None)
        wiki = _wiki(tmp_path)
        usage = TokenUsage()
        client = MagicMock()
        dropped, _ = _screen(
            tmp_path, client=client, usage=usage
        )
        assert dropped is True
        # A cross-class reject is deterministic — no model call — but the
        # attempt is still counted against the run budget.
        client.messages.create.assert_not_called()
        assert usage.api_calls == 1
        # ...and surfaced for the human-audit calibration loop.
        assert calibration_summary(_OPENER(wiki.parent))["T1"]["sampled"] == 1
        # Issue athenaeum#2520: the audit record names the pages it decided
        # over, so the audit item can show them by title.
        (audit,) = [
            r for r in read_calibration_ledger(_OPENER(wiki.parent)) if r.get("kind") == AUDIT_KIND
        ]
        assert audit["sources"] == _cross_class_paths(tmp_path)
        # Issue athenaeum#1620 AC3: a reject is still the screen RUNNING —
        # counts as screened, not unscreened.
        assert get_t1_census().screened == 1
        assert get_t1_census().unscreened_by_reason == {}

    def test_model_reject_drops(self, tmp_path: Path) -> None:
        wiki = _wiki(tmp_path)
        # Same class → deterministic checks pass → model path; model rejects.
        paths = [
            _write_source(tmp_path / "a.md", name="Alpha", memory_class="fact"),
            _write_source(tmp_path / "b.md", name="Beta", memory_class="fact"),
        ]
        client = _mock_client(
            '{"verdict": "reject", "reason": "different entities", '
            '"reason_code": "different_entities", "same_entity": false}'
        )
        dropped, _ = _screen(
            tmp_path, member_paths=paths, client=client, usage=None
        )
        assert dropped is True
        client.messages.create.assert_called_once()
        assert calibration_summary(_OPENER(wiki.parent))["T1"]["sampled"] == 1

    def test_passup_flows_through_to_human_queue(self, tmp_path: Path) -> None:
        paths = [
            _write_source(tmp_path / "a.md", name="Alpha", memory_class="fact"),
            _write_source(tmp_path / "b.md", name="Alpha II", memory_class="fact"),
        ]
        client = _mock_client('{"verdict": "pass_up", "reason": "not confident"}')
        dropped, _ = _screen(
            tmp_path, member_paths=paths, client=client, usage=None
        )
        assert dropped is False  # a pass-up is written to the human queue as today
        client.messages.create.assert_called_once()
        # Issue athenaeum#1620 AC3: a pass-up is also the screen running.
        assert get_t1_census().screened == 1

    def test_ceiling_trip_degrades_to_unscreened_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            screens_mod.spend, "ceiling_tripped", lambda *a, **k: "budget"
        )
        client = MagicMock()
        usage = TokenUsage()
        dropped, _ = _screen(tmp_path, client=client, usage=usage)
        assert dropped is False  # never blocks the queue — writes unscreened
        client.messages.create.assert_not_called()
        assert usage.api_calls == 0  # screen skipped before any spend
        assert get_t1_census().unscreened_by_reason == {T1_SKIP_CEILING: 1}
