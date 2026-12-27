# SPDX-License-Identifier: Apache-2.0
"""Tests for the quarterly convergence report (issue athenaeum#2020 AC1/AC2)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.convergence import (
    READINGS,
    classify,
    compute_convergence_report,
)
from athenaeum.dimension_proposals import (
    APPROVE_KIND,
    DIMENSION_PROPOSALS_LEDGER_VERSION,
    default_dimension_proposals_ledger_path,
)
from athenaeum.storage.filestore import append_line_durable
from athenaeum.storage.runlock import RunLock
from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry

_NOW = datetime(2026, 10, 7, 12, 0, 0, tzinfo=timezone.utc)


def _basis() -> Basis:
    return Basis(
        content_hashes=["a", "b"],
        coords=[None, None],
        coord_origins={},
        registry_epoch=1,
        tree_epoch=1,
        authority_basis=None,
        predicate_instrument=[None, None],
        comparator_version="v1.gate2",
    )


def _seed_underdetermined(store: Any, *, id_a: str, id_b: str, missing: list[str], at: str) -> None:
    entry = build_verdict_entry(
        id_a,
        id_b,
        "underdetermined",
        basis=_basis(),
        missing=missing,
        at=at,
        decided_by="comparator",
    )
    with RunLock(store.directory()) as lock:
        append_verdict(store, entry, lock=lock)


def _seed_approve(
    store: Any, *, item_id: str, answered_at: str, name: str = "jurisdiction"
) -> None:
    record = {
        "v": DIMENSION_PROPOSALS_LEDGER_VERSION,
        "kind": APPROVE_KIND,
        "id": item_id,
        "created_at": answered_at,
        "answered_at": answered_at,
        "name": name,
        "note": "",
    }
    target = default_dimension_proposals_ledger_path(store)
    append_line_durable(target, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))


class TestQuarterBucketing:
    def test_dense_fill_zero_quarters(self, store: Any) -> None:
        _seed_approve(store, item_id="p1", answered_at="2026-01-15T00:00:00+00:00")
        _seed_approve(store, item_id="p2", answered_at="2026-07-15T00:00:00+00:00")
        report = compute_convergence_report(store, now=_NOW)
        # Q1 and Q3 of 2026 were seeded; Q2 must appear as a dense zero.
        assert report.quarters == ["2026-Q1", "2026-Q2", "2026-Q3"]
        assert report.supply == {"2026-Q1": 1, "2026-Q2": 0, "2026-Q3": 1}

    def test_current_in_progress_quarter_is_excluded(self, store: Any) -> None:
        _seed_approve(store, item_id="p1", answered_at="2026-01-15T00:00:00+00:00")
        # _NOW is in 2026-Q4; this approval lands in the SAME (in-progress)
        # quarter and must never appear in the series.
        _seed_approve(store, item_id="p2", answered_at="2026-10-05T00:00:00+00:00")
        report = compute_convergence_report(store, now=_NOW)
        assert "2026-Q4" not in report.quarters
        assert report.supply == {"2026-Q1": 1}

    def test_rename_outcome_counts_toward_supply(self, store: Any) -> None:
        # decision_answers._apply_dimension_proposal_answer writes the SAME
        # APPROVE_KIND record for a 'rename' verdict as a plain 'approve' —
        # this module must count both identically.
        _seed_approve(
            store, item_id="p1", answered_at="2026-01-15T00:00:00+00:00", name="renamed-axis"
        )
        _seed_approve(store, item_id="p2", answered_at="2026-04-15T00:00:00+00:00")
        report = compute_convergence_report(store, now=_NOW)
        assert sum(report.supply.values()) == 2


class TestDemandSeries:
    def test_unregistered_missing_dimension_counts(self, store: Any) -> None:
        _seed_underdetermined(store, id_a="a", id_b="b", missing=["jurisdiction"], at="2026-01-10")
        report = compute_convergence_report(store, now=_NOW)
        assert report.demand.get("2026-Q1", 0) == 1

    def test_registered_missing_dimension_is_excluded(self, store: Any) -> None:
        _seed_underdetermined(store, id_a="a", id_b="b", missing=["scope"], at="2026-01-10")
        report = compute_convergence_report(store, now=_NOW)
        # "scope" is a kernel dimension -- always registered -- so this
        # verdict never contributes to demand.
        assert report.demand == {}

    def test_unwindowed_history_is_not_filtered(self, store: Any) -> None:
        # Deliberately NOT athenaeum.signal_mining's windowed clustering:
        # an entry far outside any 30-day window must still count toward
        # its own quarter.
        _seed_underdetermined(store, id_a="a", id_b="b", missing=["jurisdiction"], at="2024-02-01")
        report = compute_convergence_report(store, now=_NOW)
        assert report.demand.get("2024-Q1", 0) == 1

    def test_resolved_pair_is_not_unresolved(self, store: Any) -> None:
        # Re-verdicting the SAME pair to something other than
        # 'underdetermined' removes it from list_by_verdict's live view --
        # this report must not count the stale underdetermined history.
        _seed_underdetermined(store, id_a="a", id_b="b", missing=["jurisdiction"], at="2026-01-10")
        entry = build_verdict_entry(
            "a", "b", "distinct", basis=_basis(), at="2026-02-10", decided_by="comparator"
        )
        with RunLock(store.directory()) as lock:
            append_verdict(store, entry, lock=lock)
        report = compute_convergence_report(store, now=_NOW)
        assert report.demand == {}


class TestClassifier:
    def test_insufficient_data_with_fewer_than_two_quarters(self, store: Any) -> None:
        _seed_approve(store, item_id="p1", answered_at="2026-01-15T00:00:00+00:00")
        report = compute_convergence_report(store, now=_NOW)
        assert report.reading == "insufficient_data"

    def test_both_falling_is_convergence(self, store: Any) -> None:
        for i in range(3):
            _seed_approve(store, item_id=f"p{i}", answered_at="2026-01-15T00:00:00+00:00")
        _seed_approve(store, item_id="p-last", answered_at="2026-04-15T00:00:00+00:00")
        _seed_underdetermined(
            store, id_a="a1", id_b="b1", missing=["jurisdiction"], at="2026-01-10"
        )
        _seed_underdetermined(
            store, id_a="a2", id_b="b2", missing=["jurisdiction"], at="2026-01-11"
        )
        report = compute_convergence_report(store, now=_NOW)
        assert report.reading == "convergence"
        assert report.supply_trend == "falling"
        assert report.demand_trend == "falling"

    def test_supply_falling_demand_rising_is_abandonment(self, store: Any) -> None:
        for i in range(3):
            _seed_approve(store, item_id=f"p{i}", answered_at="2026-01-15T00:00:00+00:00")
        _seed_underdetermined(
            store, id_a="a1", id_b="b1", missing=["jurisdiction"], at="2026-01-10"
        )
        for i in range(3):
            _seed_underdetermined(
                store,
                id_a=f"a{i}-later",
                id_b=f"b{i}-later",
                missing=["jurisdiction"],
                at="2026-04-10",
            )
        report = compute_convergence_report(store, now=_NOW)
        assert report.reading == "abandonment"

    def test_rising_supply_is_cyc_failure_mode(self, store: Any) -> None:
        _seed_approve(store, item_id="p1", answered_at="2026-01-15T00:00:00+00:00")
        for i in range(3):
            _seed_approve(store, item_id=f"p-later-{i}", answered_at="2026-04-15T00:00:00+00:00")
        report = compute_convergence_report(store, now=_NOW)
        assert report.reading == "cyc_failure_mode"

    def test_classify_is_exhaustive_over_the_trend_table(self) -> None:
        for supply_trend in ("falling", "rising", "flat"):
            for demand_trend in ("falling", "rising", "flat"):
                reading = classify(supply_trend, demand_trend, enough_history=True)
                assert reading in READINGS
                assert reading != "insufficient_data"
        assert classify("falling", "falling", enough_history=False) == "insufficient_data"

    def test_empty_history_is_insufficient_data_not_cyc(self, store: Any) -> None:
        report = compute_convergence_report(store, now=_NOW)
        assert report.reading == "insufficient_data"
        assert report.quarters == []


class TestReportShape:
    def test_to_dict_round_trips_every_field(self, store: Any) -> None:
        _seed_approve(store, item_id="p1", answered_at="2026-01-15T00:00:00+00:00")
        report = compute_convergence_report(store, now=_NOW)
        d = report.to_dict()
        assert set(d) == {
            "quarters",
            "supply",
            "demand",
            "supply_trend",
            "demand_trend",
            "reading",
            "explanation",
        }
        assert isinstance(d["explanation"], str) and d["explanation"]


# ---------------------------------------------------------------------------
# athenaeum#4109: read-only commands open their store through ``facade_for`` like every
# other entry point, so a storage configuration that does not open stops them with
# ``StorageConfigError``, as it stops their writing form. (Until athenaeum#4109 they fell
# back to a detached store and exited 0.) They still write nothing on the way out, and
# with the configuration removed the same command reads the same pages.
# ---------------------------------------------------------------------------

#: variant -> athenaeum.yaml text. ``malformed`` is not YAML; the other two parse and
#: load but name a storage that cannot be opened.
_INVALID_CONFIGS = {
    "malformed": "storage:\n  adapters: [this, is, not, a, mapping\n",
    "shadows-a-builtin": (
        "storage:\n  adapters:\n    excluded:\n      backing_store: markdown\n"
        "      surface_root: {surface}\n      corpus_policy: {{embedded: true, recallable: true}}\n"
        "      visibility: 1\n"
    ),
    "unknown-backing-store": (
        "storage:\n  adapters:\n    recipes:\n      backing_store: nonsense\n"
        "      surface_root: {surface}\n"
    ),
}


def _cfg_root(tmp_path: Path, variant: str) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "wiki" / "alpha.md").write_text(
        "---\nuid: alpha001\ntype: concept\nname: Alpha\n---\n"
        "Alpha is a page with a long enough opening paragraph to describe it.\n",
        encoding="utf-8",
    )
    (root / "raw" / "stray.md").write_text(
        "---\nuid: stray001\ntype: person\nname: Stray\n---\nNot a wiki page.\n", encoding="utf-8"
    )
    (root / "athenaeum.yaml").write_text(
        _INVALID_CONFIGS[variant].format(surface=tmp_path / "surface"), encoding="utf-8"
    )
    return root


def _cfg_tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def _cfg_argv(command: str, root: Path, tmp_path: Path) -> list[str]:
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]", encoding="utf-8")
    return {
        "description": ["description", "backfill", "--mechanical", "--json", "--path", str(root)],
        "recover-parked": [
            "recover-parked",
            "restore",
            "--manifest",
            str(manifest),
            "--path",
            str(root),
        ],
        "convergence": ["convergence", "--json", "--path", str(root)],
        "coordinate-coverage": ["measure", "coordinate-coverage", "--json", "--path", str(root)],
        "viewer": ["viewer", "--json", "--path", str(root)],
        "axiom-list": ["axiom", "list", "--json", "--path", str(root)],
        "verdicts-count": ["verdicts", "count", "--json", "--path", str(root)],
    }[command]


_READ_ONLY_COMMANDS = [
    "description",
    "recover-parked",
    "convergence",
    "coordinate-coverage",
    "viewer",
    "axiom-list",
    "verdicts-count",
]


@pytest.mark.parametrize("command", _READ_ONLY_COMMANDS)
def test_read_only_command_reads_a_malformed_config_as_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, command: str
) -> None:
    """An ``athenaeum.yaml`` that is not YAML loads as no configuration: exit 0, the same
    output as with no file, nothing written. Only a storage config that parses and cannot
    be opened stops the command."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _cfg_root(tmp_path, "malformed")
    argv = _cfg_argv(command, root, tmp_path)
    before = _cfg_tree(root)
    capsys.readouterr()
    assert main(argv) == 0
    malformed_out = capsys.readouterr().out
    assert _cfg_tree(root) == before
    (root / "athenaeum.yaml").unlink()
    assert main(argv) == 0
    assert malformed_out == capsys.readouterr().out


@pytest.mark.parametrize("variant", ["shadows-a-builtin", "unknown-backing-store"])
@pytest.mark.parametrize("command", _READ_ONLY_COMMANDS)
def test_read_only_command_fails_loudly_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, command: str, variant: str
) -> None:
    """``StorageConfigError``, nothing written; without the config it reads the pages."""

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _cfg_root(tmp_path, variant)
    argv = _cfg_argv(command, root, tmp_path)
    before = _cfg_tree(root)
    assert main(argv) == 1
    assert "the storage settings cannot be used" in capsys.readouterr().err
    assert _cfg_tree(root) == before
    # The same root without a storage config: the command runs and reads the wiki.
    (root / "athenaeum.yaml").unlink()
    capsys.readouterr()
    assert main(argv) == 0
    out = capsys.readouterr().out
    # The page under wiki/ is read; the lookalike under raw/ is not (a root scanned as the
    # wiki would count it).
    if command == "description":
        assert '"scanned": 1' in out
    if command == "coordinate-coverage":
        assert "concept" in out and "person" not in out


@pytest.mark.parametrize("variant", ["shadows-a-builtin", "unknown-backing-store"])
def test_writing_form_still_fails_loudly(
    tmp_path: Path, variant: str, capsys: pytest.CaptureFixture[str]
) -> None:

    root = _cfg_root(tmp_path, variant)
    argv = ["description", "backfill", "--mechanical", "--apply", "--path", str(root)]
    assert main(argv) == 1
    assert "the storage settings cannot be used" in capsys.readouterr().err
