# SPDX-License-Identifier: Apache-2.0
"""Tests for the offline push-floor sweep (athenaeum#3738).

Inputs: the invented example gold set
(``tests/evals/data/recall_metrics/gold-set-example.yaml``, which carries no
session ids, so four tasks are bound to invented sessions here) and the
invented ledger in ``tests/fixtures/push_floor_sweep/``.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import push_floor_sweep as pfs
from athenaeum import recall_metrics
from athenaeum.search import meets_relevance_floor

REPO = Path(__file__).resolve().parents[1]
GOLD = REPO / "tests/evals/data/recall_metrics/gold-set-example.yaml"
FIXTURES = REPO / "tests/fixtures/push_floor_sweep"
LEDGER = FIXTURES / "push-ledger.jsonl"
CAUSES = FIXTURES / "causes.yaml"

SESSIONS = {
    "relay-make-sync": "s-relay",
    "drop-nightly-reconciliation": "s-nightly",
    "rename-invoice-ref": "s-invoice",
    "move-portal-hosting": "s-portal",
}
POPULATIONS = {
    "s-relay": "interactive",
    "s-nightly": "headless",
    "s-invoice": "interactive",
    "s-portal": "headless",
}


def _gold() -> recall_metrics.GoldSet:
    gold = recall_metrics.load_gold_set(GOLD)
    return dataclasses.replace(
        gold,
        tasks=tuple(
            dataclasses.replace(t, session_id=SESSIONS.get(t.task_id)) for t in gold.tasks
        ),
    )


def _sweep(**kw: Any) -> dict[str, Any]:
    kw.setdefault("populations", POPULATIONS)
    kw.setdefault("resamples", 200)
    return pfs.sweep_push_floors(_gold(), pfs.read_ledger_file(LEDGER), **kw).to_dict()


def _backend(report: dict[str, Any], name: str) -> dict[str, Any]:
    return next(b for b in report["backends"] if b["backend"] == name)


def _cell(backend: dict[str, Any], floor: float | None, population: str = "all") -> dict[str, Any]:
    return next(
        r for r in backend["rows"] if r["floor"] == floor and r["population"] == population
    )


class TestCounterExample:
    """A required page exactly at the floor is kept; one just past it is lost."""

    def test_at_floor_kept_just_past_dropped_and_counted(self) -> None:
        fts5 = _backend(_sweep(grids={"fts5": [-5.0]}), "fts5")
        unfloored = _cell(fts5, None)
        at = _cell(fts5, -5.0)
        assert unfloored["required_coverage"]["numerator"] == 4
        assert unfloored["required_coverage"]["denominator"] == 6
        # -5.0 (exactly at the floor) is kept; -4.9 (just past it) is dropped.
        assert at["required_coverage"]["numerator"] == 3
        assert at["required_lost"] == 1
        assert unfloored["required_lost"] == 0

    def test_matches_the_live_floor_comparison(self) -> None:
        assert meets_relevance_floor("fts5", -5.0, -5.0)
        assert not meets_relevance_floor("fts5", -4.9, -5.0)
        assert meets_relevance_floor("keyword", 12.0, 12.0)

    def test_keyword_floor_at_the_score_keeps_the_page(self) -> None:
        kw = _backend(_sweep(grids={"keyword": [12.0, 12.5]}), "keyword")
        assert _cell(kw, 12.0)["required_lost"] == 0
        assert _cell(kw, 12.5)["required_lost"] == 1
        assert kw["strictest_lossless_floor"] == 12.0
        assert kw["higher_is_stricter"] is True


class TestStrictestLosslessFloor:
    def test_names_the_exact_weakest_required_score(self) -> None:
        fts5 = _backend(_sweep(grids={"fts5": [-9.0, -5.0, -1.0]}), "fts5")
        assert fts5["lossless_status"] == pfs.LOSSLESS_FOUND
        assert fts5["strictest_lossless_floor"] == -4.9
        assert fts5["required_delivered_unfloored"] == 4
        assert fts5["higher_is_stricter"] is False
        # Floors run strictest first.
        assert fts5["floors"] == [-9.0, -5.0, -4.9, -1.0]

    def test_no_useful_floor_when_lossless_floor_drops_nothing(self) -> None:
        # The required page is the weakest item, so keeping it keeps everything.
        rows = [
            {
                "session_id": "s-relay",
                "ts": "2026-11-02T10:00:00Z",
                "backend": "fts5",
                "items": [
                    {"id": "decoy-safe-note", "token_cost": 1, "score": -9.0},
                    {"id": "system-fulfillment-relay", "token_cost": 1, "score": -2.0},
                ],
            }
        ]
        report = pfs.sweep_push_floors(_gold(), rows, resamples=0).to_dict()
        fts5 = _backend(report, "fts5")
        assert fts5["lossless_status"] == pfs.LOSSLESS_INERT
        assert fts5["strictest_lossless_floor"] == -2.0
        assert "keeps everything" in pfs.render_markdown(report)

    def test_found_status_on_fixture(self) -> None:
        assert _backend(_sweep(), "fts5")["lossless_status"] == pfs.LOSSLESS_FOUND

    def test_no_evidence_when_no_required_page_delivered(self) -> None:
        rows = [
            {
                "session_id": "s-relay",
                "ts": "2026-11-02T10:00:00Z",
                "backend": "fts5",
                "items": [{"id": "decoy-safe-note", "token_cost": 1, "score": -2.0}],
            }
        ]
        report = pfs.sweep_push_floors(_gold(), rows, resamples=0).to_dict()
        fts5 = _backend(report, "fts5")
        assert fts5["lossless_status"] == pfs.LOSSLESS_NO_EVIDENCE
        assert fts5["strictest_lossless_floor"] is None
        assert "no required page" in pfs.render_markdown(report)


class TestMeasures:
    def test_irrelevant_share_one_bucket_without_causes(self) -> None:
        fts5 = _backend(_sweep(), "fts5")
        share = _cell(fts5, None)["pushed_irrelevant"]
        assert list(share) == [pfs.CAUSE_ALL]
        # 9 kept items; 4 not labelled relevant (a "helpful" page is relevant).
        assert (share["all"]["numerator"], share["all"]["denominator"]) == (4, 9)

    def test_irrelevant_share_by_cause(self) -> None:
        causes = pfs.load_cause_labels(CAUSES)
        fts5 = _backend(_sweep(causes=causes), "fts5")
        share = _cell(fts5, None)["pushed_irrelevant"]
        assert list(share) == ["e", "f", pfs.CAUSE_UNLABELLED]
        assert {k: v["numerator"] for k, v in share.items()} == {"e": 1, "f": 1, "unlabelled": 2}

    def test_pushed_tokens_per_push(self) -> None:
        fts5 = _backend(_sweep(grids={"fts5": [-5.0]}), "fts5")
        tokens = _cell(fts5, None)["pushed_tokens_per_push"]
        assert (tokens["numerator"], tokens["denominator"]) == (620, 4)
        assert tokens["rate"] == 155.0
        # At -5.0 only -9.0, -5.0 and -8.0 survive.
        assert _cell(fts5, -5.0)["pushed_tokens_per_push"]["numerator"] == 270

    def test_populations_split(self) -> None:
        fts5 = _backend(_sweep(), "fts5")
        assert _cell(fts5, None, "interactive")["n_sessions"] == 1
        assert _cell(fts5, None, "headless")["n_sessions"] == 2
        assert _cell(fts5, None, "all")["n_sessions"] == 3
        assert {r["population"] for r in fts5["rows"]} == {"all", "interactive", "headless"}

    def test_unknown_population_when_not_mapped(self) -> None:
        fts5 = _backend(_sweep(populations={}), "fts5")
        assert _cell(fts5, None, "unknown")["n_sessions"] == 3

    def test_session_cluster_intervals(self) -> None:
        fts5 = _backend(_sweep(), "fts5")
        cov = _cell(fts5, None)["required_coverage"]
        assert cov["n_tasks"] == 3  # one cluster per session
        assert cov["bootstrap"] is not None and cov["wilson"] is not None
        tokens = _cell(fts5, None)["pushed_tokens_per_push"]
        assert tokens["bootstrap"] is not None and tokens["wilson"] is None
        # A single-session population has no bootstrap interval.
        assert _cell(fts5, None, "interactive")["required_coverage"]["bootstrap"] is None


class TestRowAccounting:
    def test_rows_without_scores_are_counted_and_excluded(self) -> None:
        report = _sweep()
        assert report["rows_matched"] == 7
        assert report["rows_excluded_unscored"] == 1
        assert _backend(report, "fts5")["rows_excluded_unscored"] == 1
        assert report["rows_excluded_unsupported_backend"] == 1
        assert report["rows_with_live_floor"] == 1

    def test_unscored_item_is_never_read_as_zero(self) -> None:
        rows = [
            {
                "session_id": "s-relay",
                "ts": "2026-11-02T10:00:00Z",
                "backend": "keyword",
                "items": [
                    {"id": "system-fulfillment-relay", "token_cost": 1, "score": 3.0},
                    {"id": "decision-console-latency-requirement", "token_cost": 1},
                ],
            }
        ]
        report = pfs.sweep_push_floors(_gold(), rows, resamples=0).to_dict()
        assert report["rows_excluded_unscored"] == 1
        kw = _backend(report, "keyword")
        assert kw["rows"] == [] and kw["floors"] == []

    def test_unobserved_tasks_counted(self) -> None:
        report = _sweep()
        assert report["tasks_total"] == 14
        assert report["tasks_unobserved"] == 10

    def test_skip_rows_and_other_sessions_ignored(self) -> None:
        fts5 = _backend(_sweep(), "fts5")
        assert _cell(fts5, None)["pushed_items"] == 9

    def test_printed_count_in_markdown(self) -> None:
        text = pfs.render_markdown(_sweep())
        assert "Rows excluded, no per-item score: 1." in text


class TestContentFree:
    @pytest.mark.parametrize("fmt", ["json", "markdown"])
    def test_no_ids_sessions_or_prompts(self, fmt: str) -> None:
        report = _sweep(causes=pfs.load_cause_labels(CAUSES))
        text = json.dumps(report) if fmt == "json" else pfs.render_markdown(report)
        gold = _gold()
        forbidden = {p.uid for t in gold.tasks for p in t.relevant}
        forbidden |= {t.prompt for t in gold.tasks} | {t.task_id for t in gold.tasks}
        forbidden |= set(SESSIONS.values()) | {"s-not-in-gold"}
        for row in pfs.read_ledger_file(LEDGER):
            forbidden.add(row["query_hash"])
            forbidden |= {it["id"] for it in row["items"]}
        leaked = sorted(s for s in forbidden if s in text)
        assert leaked == []


class TestInputs:
    def test_cause_labels_validation(self) -> None:
        with pytest.raises(pfs.CauseLabelsError):
            pfs.parse_cause_labels({"version": 2, "labels": {}})
        with pytest.raises(pfs.CauseLabelsError):
            pfs.parse_cause_labels({"version": 1, "labels": {"x": ""}})
        with pytest.raises(pfs.CauseLabelsError):
            pfs.parse_cause_labels({"version": 1, "labels": {"x": "unlabelled"}})
        assert pfs.parse_cause_labels({"version": 1, "labels": {"x": " e "}}) == {"x": "e"}

    def test_floor_specs(self) -> None:
        assert pfs.parse_floor_specs(["fts5=-9,-5", "keyword=10", "fts5=-1"]) == {
            "fts5": [-9.0, -5.0, -1.0],
            "keyword": [10.0],
        }
        for bad in ["fts5", "bm25=1", "fts5=", "fts5=x", "vector=nan"]:
            with pytest.raises(ValueError):
                pfs.parse_floor_specs([bad])

    def test_default_grid_is_deciles_of_observed_scores(self) -> None:
        assert pfs.default_grid([]) == []
        assert pfs.default_grid([-1.0, -3.0, -2.0]) == [-3.0, -2.8, -2.6, -2.4, -2.2, -2.0,
                                                         -1.8, -1.6, -1.4, -1.2, -1.0]

    def test_populations_from_transcripts(self, tmp_path: Path) -> None:
        scope = tmp_path / "scope"
        scope.mkdir()
        (scope / "s-relay.jsonl").write_text(
            json.dumps({"type": "user", "sessionId": "s-relay", "entrypoint": "cli"}) + "\n"
        )
        (scope / "s-nightly.jsonl").write_text(
            json.dumps({"type": "user", "sessionId": "s-nightly", "entrypoint": "sdk-cli"}) + "\n"
        )
        pops = pfs.populations_from_transcripts(_gold(), projects_root=tmp_path)
        assert pops == {
            "s-relay": "interactive",
            "s-nightly": "headless",
            "s-invoice": "unknown",
            "s-portal": "unknown",
        }


class TestCli:
    def _gold_file(self, tmp_path: Path) -> Path:
        import yaml

        data = yaml.safe_load(GOLD.read_text())
        for task in data["tasks"]:
            if task["id"] in SESSIONS:
                task["session_id"] = SESSIONS[task["id"]]
        path = tmp_path / "gold.yaml"
        path.write_text(yaml.safe_dump(data))
        return path

    def test_json(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        from athenaeum.cli import main

        rc = main(
            [
                "measure",
                "push-floor-sweep",
                "--gold-set",
                str(self._gold_file(tmp_path)),
                "--push-ledger",
                str(LEDGER),
                "--causes",
                str(CAUSES),
                "--projects-root",
                str(tmp_path / "no-transcripts"),
                "--floor",
                "fts5=-5",
                "--resamples",
                "50",
                "--json",
            ]
        )
        assert rc == 0
        report = json.loads(capsys.readouterr().out)
        fts5 = _backend(report, "fts5")
        assert fts5["strictest_lossless_floor"] == -4.9
        assert fts5["floors"] == [-5.0, -4.9]
        assert report["cause_labels"] is True

    def test_markdown(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        from athenaeum.cli import main

        rc = main(
            [
                "measure",
                "push-floor-sweep",
                "--gold-set",
                str(self._gold_file(tmp_path)),
                "--push-ledger",
                str(LEDGER),
                "--projects-root",
                str(tmp_path),
                "--resamples",
                "0",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "## Backend `fts5`" in out
        assert "Strictest floor losing zero delivered required pages: -4.9." in out
        assert "Rows excluded, no per-item score: 1." in out

    def test_bad_input_exits_2(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        from athenaeum.cli import main

        rc = main(
            [
                "measure",
                "push-floor-sweep",
                "--gold-set",
                str(self._gold_file(tmp_path)),
                "--push-ledger",
                str(LEDGER),
                "--floor",
                "bm25=1",
            ]
        )
        assert rc == 2
        assert "--floor" in capsys.readouterr().err

    @pytest.mark.parametrize("which", ["gold", "causes"])
    def test_malformed_yaml_exits_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], which: str
    ) -> None:
        from athenaeum.cli import main

        bad = tmp_path / "bad.yaml"
        bad.write_text("version: 1\nlabels: [unclosed\n")
        gold = bad if which == "gold" else self._gold_file(tmp_path)
        argv = ["measure", "push-floor-sweep", "--gold-set", str(gold)]
        argv += ["--push-ledger", str(LEDGER)]
        if which == "causes":
            argv += ["--causes", str(bad)]
        assert main(argv) == 2
        assert "athenaeum measure push-floor-sweep:" in capsys.readouterr().err
